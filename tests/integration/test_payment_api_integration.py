"""Integration tests for the POST /v1/payments/propose REST adapter."""

from __future__ import annotations

import sqlite3
import json
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from agentsentinel.approval_service import ApprovalStore, create_app
from agentsentinel.observability.collector import TraceCollector
from agentsentinel.observability.payment_audit import PaymentAuditChain
from agentsentinel.observability.payment_events import PaymentTelemetryPublisher
from agentsentinel.payment_gateway import AdapterOutcome, ApprovalRequired, PaymentGateway, TestOnlyAdapter, TrustedGatewayEntryPoint
from agentsentinel.payment_policy import AuthenticatedScope, PaymentPolicy
from agentsentinel.payment_sqlite import SQLitePaymentStore
from agentsentinel.purchase_gateway_bridge import ApprovedPaymentExecutor

API_SECRET = "api-integration-secret-value-at-least-32"
APPROVER_SECRET = "approver-integration-secret-value-at-least-32"
CONTEXT = AuthenticatedScope(principal_id="api_principal", scope_id="api_scope")


class FakeAdapter(TestOnlyAdapter):
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error

    def execute(self, intent):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return AdapterOutcome(status="COMPLETED")


class SeedAndSubmit:
    def __init__(self, entrypoint, payment_store, adapter) -> None:
        self.entrypoint = entrypoint
        self.payment_store = payment_store
        self.adapter = adapter

    def submit_or_request_approval(self, intent, approval_store):
        now = datetime.now(timezone.utc)
        with sqlite3.connect(self.payment_store.path) as connection:
            connection.execute(
                """INSERT OR IGNORE INTO authorizations
                (authorization_id,issuer_id,principal_id,scope_id,intent_id,operation_id,
                 merchant_id,amount_text,currency,action,provider_mode,target_order_id,
                 issued_at,expires_at,status,closed_at,record_origin,approval_id,
                 approval_reason_codes)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "authorization_api_allow",
                    "trusted_approval_service",
                    CONTEXT.principal_id,
                    CONTEXT.scope_id,
                    intent.intent_id,
                    intent.operation_id,
                    intent.merchant_id,
                    str(intent.money.amount),
                    intent.money.currency,
                    intent.action,
                    "MOCK",
                    intent.target_order_id,
                    (now - timedelta(minutes=1)).isoformat(),
                    (now + timedelta(minutes=10)).isoformat(),
                    "issued",
                    None,
                    "application_issued",
                    None,
                    "[]",
                ),
            )
        return self.entrypoint.submit_or_request_approval(intent, approval_store)


def build_real_system(tmp_path: Path, *, adapter_error: Exception | None = None):
    database = tmp_path / "payment-api.sqlite"
    collected = tmp_path / "collected"
    approvals = ApprovalStore(database, trusted_issuer_id="trusted_approval_service")
    payments = SQLitePaymentStore(database, trusted_issuer_id="trusted_approval_service")
    adapter = FakeAdapter(error=adapter_error)
    collector = TraceCollector(collected)
    publisher = PaymentTelemetryPublisher(collector)
    gateway = PaymentGateway(
        PaymentPolicy(payments),
        payments,
        payments,
        adapter,
        kill_switch=approvals,
        telemetry_publisher=publisher,
    )
    entrypoint = TrustedGatewayEntryPoint(
        gateway,
        type("FixedContext", (), {"current_context": lambda self: CONTEXT})(),
    )
    return database, approvals, payments, adapter, collector, entrypoint


def request_payload(**changes):
    values = {
        "merchant_id": "merchant_001",
        "amount": "3.00",
        "currency": "USD",
        "purpose": "Purchase one test item",
        "action": "create_order",
        "target_order_id": None,
    }
    values.update(changes)
    return values


def headers(key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {API_SECRET}",
        "Idempotency-Key": key,
    }


def test_real_gateway_block_and_audit_event(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(tmp_path)
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    response = client.post(
        "/v1/payments/propose",
        headers=headers("integration-block-key"),
        json=request_payload(),
    )

    assert response.status_code == 200
    assert response.json()["decision"] == "BLOCK"
    assert response.json()["gateway_status"] == "REJECTED"
    assert adapter.calls == 0

    chain = PaymentAuditChain(tmp_path / "collected" / "payment_telemetry.sqlite")
    verification = chain.verify()
    assert verification.valid


def test_real_gateway_allow_executes_fake_once_and_replays(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(tmp_path)
    wrapper = SeedAndSubmit(entrypoint, payments, adapter)
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=wrapper,
    )
    client = TestClient(app)

    first = client.post(
        "/v1/payments/propose",
        headers=headers("integration-allow-key"),
        json=request_payload(),
    )
    second = client.post(
        "/v1/payments/propose",
        headers=headers("integration-allow-key"),
        json=request_payload(),
    )

    assert first.status_code == 200
    assert first.json()["decision"] == "ALLOW"
    assert first.json()["gateway_status"] == "COMPLETED"
    assert second.json() == first.json()
    assert adapter.calls == 1


def test_review_approval_trusted_execution_and_audit(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(tmp_path)
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    proposed = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-review-key"),
        json=request_payload(amount="6.00", purpose="Exact intent office keyboard"),
    )
    assert proposed.status_code == 202
    approval_id = proposed.json()["approval_id"]
    assert proposed.json()["gateway_status"] == "REVIEW_REQUIRED"

    proposal_operation_id = proposed.json()["operation_id"]
    proposal_intent_id = proposed.json()["intent_id"]
    proposal_trace_id = proposed.json()["trace_id"]
    approval_record = approvals.get_approval(approval_id)
    assert approval_record is not None
    assert approval_record.operation_id == proposal_operation_id
    assert approval_record.intent_id == proposal_intent_id
    assert approval_record.trace_id == proposal_trace_id

    proposal_payload = request_payload(amount="6.00", purpose="Exact intent office keyboard")

    approval_headers = {
        "Authorization": f"Bearer {APPROVER_SECRET}",
        "X-CSRF-Token": "phase12-csrf",
        "Cookie": "csrf_token=phase12-csrf",
    }
    approved_once = client.post(
        f"/approvals/{approval_id}/approve",
        json={"request_fingerprint": approvals.get_approval(approval_id).request_fingerprint},
        headers=approval_headers,
    )
    approved_twice = client.post(
        f"/approvals/{approval_id}/approve",
        json={"request_fingerprint": approvals.get_approval(approval_id).request_fingerprint},
        headers=approval_headers,
    )

    assert approved_once.status_code == 200
    assert approved_twice.status_code == 200
    assert approved_once.json()["status"] == approved_twice.json()["status"] == "APPROVED"

    approved_payment = approvals.approved_payment(approval_id)
    assert approved_payment is not None
    approved_intent, approved_context = approved_payment
    assert approved_intent.operation_id == proposal_operation_id
    assert approved_intent.intent_id == proposal_intent_id
    assert approved_intent.trace_id == proposal_trace_id
    assert approved_intent.merchant_id == proposal_payload["merchant_id"]
    assert str(approved_intent.money.amount) == proposal_payload["amount"]
    assert approved_intent.money.currency == proposal_payload["currency"]
    assert approved_intent.action == proposal_payload["action"]
    assert approved_intent.purpose == proposal_payload["purpose"]

    exact_request_fingerprint = hashlib.sha256(
        (
            approved_intent.model_dump_json()
            + "|"
            + approved_context.model_dump_json()
            + "|MOCK"
        ).encode("utf-8")
    ).hexdigest()

    approval_record = approvals.get_approval(approval_id)
    assert approval_record is not None
    assert approval_record.request_fingerprint == exact_request_fingerprint

    with sqlite3.connect(database) as connection:
        authorization_count = connection.execute(
            "SELECT COUNT(*) FROM authorizations WHERE approval_id=?",
            (approval_id,),
        ).fetchone()[0]
        approval_event_count = connection.execute(
            "SELECT COUNT(*) FROM approval_events WHERE approval_id=? AND action='approval_approved'",
            (approval_id,),
        ).fetchone()[0]
    assert authorization_count == 1
    assert approval_event_count == 1

    with sqlite3.connect(database) as connection:
        authorization_row = connection.execute(
            "SELECT operation_id,intent_id,merchant_id,scope_id,action,status,approval_id "
            "FROM authorizations WHERE approval_id=?",
            (approval_id,),
        ).fetchone()
    assert authorization_row is not None
    assert authorization_row[0] == proposal_operation_id
    assert authorization_row[1] == proposal_intent_id
    assert authorization_row[2] == proposal_payload["merchant_id"]
    assert authorization_row[3] == CONTEXT.scope_id
    assert authorization_row[4] == proposal_payload["action"]
    assert authorization_row[5] == "issued"
    assert authorization_row[6] == approval_id

    executor = ApprovedPaymentExecutor(entrypoint, approvals)
    first = executor.execute(approval_id)
    second = executor.execute(approval_id)

    assert first.status == second.status == "COMPLETED"
    assert first.decision is not None
    assert first.decision.reason_codes == ("HUMAN_APPROVAL_ACCEPTED",)
    assert adapter.calls == 1

    operation = payments.audit_operation(first.operation_id)
    assert operation is not None
    assert operation.state == "COMPLETED"
    authorization_connection = sqlite3.connect(database)
    try:
        row = authorization_connection.execute(
            "SELECT status FROM authorizations WHERE approval_id=?",
            (approval_id,),
        ).fetchone()
        assert row is not None and row[0] == "consumed"
    finally:
        authorization_connection.close()

    approval_events = approvals.list_events(approval_id=approval_id)
    assert any(event.action == "approval_approved" for event in approval_events)

    chain = PaymentAuditChain(tmp_path / "collected" / "payment_telemetry.sqlite")
    assert chain.verify().valid

    with sqlite3.connect(chain.path) as connection:
        payment_events = [
            json.loads(row[0])
            for row in connection.execute("SELECT canonical_event FROM payment_audit_chain")
        ]
    correlated_approval_events = [
        event for event in payment_events
        if event.get("approval_id") == approval_id
    ]
    correlated_operation_events = [
        event for event in payment_events
        if event.get("operation_id") == proposal_operation_id
    ]
    assert correlated_approval_events
    assert correlated_operation_events
    assert {event["trace_id"] for event in correlated_operation_events if event.get("trace_id")} == {proposal_trace_id}
    assert {event["operation_id"] for event in correlated_approval_events if event.get("operation_id")} == {proposal_operation_id}
    assert {event["operation_id"] for event in correlated_operation_events if event.get("operation_id")} == {proposal_operation_id}


def test_same_key_changed_request_returns_conflict(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(tmp_path)
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    first = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-conflict-key"),
        json=request_payload(purpose="Original keyboard purchase"),
    )
    changed = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-conflict-key"),
        json=request_payload(purpose="Changed keyboard purchase"),
    )

    assert first.status_code == 200
    assert changed.status_code == 409
    assert adapter.calls == 0

    original_operation_id = first.json()["operation_id"]
    operation_before = payments.audit_operation(original_operation_id)
    assert operation_before is not None
    operation_state_before = (operation_before.state, operation_before.dispatch_state)

    changed_again = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-conflict-key"),
        json=request_payload(purpose="Changed again"),
    )
    assert changed_again.status_code == 409
    operation_after = payments.audit_operation(original_operation_id)
    assert operation_after is not None
    assert (operation_after.state, operation_after.dispatch_state) == operation_state_before
    assert adapter.calls == 0


def test_uncertain_dispatch_retry_never_redispatches(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(
        tmp_path,
        adapter_error=TimeoutError("sanitized timeout"),
    )
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    proposed = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-uncertain-key"),
        json=request_payload(amount="6.00", purpose="Uncertain office keyboard"),
    )
    approval_id = proposed.json()["approval_id"]

    approved = client.post(
        f"/approvals/{approval_id}/approve",
        json={"request_fingerprint": approvals.get_approval(approval_id).request_fingerprint},
        headers={
            "Authorization": f"Bearer {APPROVER_SECRET}",
            "X-CSRF-Token": "uncertain-csrf",
            "Cookie": "csrf_token=uncertain-csrf",
        },
    )
    assert approved.status_code == 200

    executor = ApprovedPaymentExecutor(entrypoint, approvals)
    first = executor.execute(approval_id)
    replay = executor.execute(approval_id)

    assert first.status == replay.status == "UNCERTAIN"
    assert first.reason_codes == ("PROVIDER_OUTCOME_UNCERTAIN",)
    assert adapter.calls == 1
    operation = payments.audit_operation(first.operation_id)
    assert operation is not None
    assert operation.state == "UNCERTAIN"
    assert operation.dispatch_state == "MAY_HAVE_DISPATCHED"

    # Approved execution is Python-only. The API row remains REVIEW_REQUIRED,
    # so an HTTP retry cannot expose UNCERTAIN through the existing interface.
    http_retry = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-uncertain-key"),
        json=request_payload(amount="6.00", purpose="Uncertain office keyboard"),
    )
    assert http_retry.status_code == 202
    assert http_retry.json()["gateway_status"] == "REVIEW_REQUIRED"
    assert adapter.calls == 1


def test_kill_switch_http_proposal_blocks_execution(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(tmp_path)
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    switch = client.post(
        "/killswitch",
        json={"enabled": True},
        headers={
            "Authorization": f"Bearer {APPROVER_SECRET}",
            "X-CSRF-Token": "kill-csrf",
            "Cookie": "csrf_token=kill-csrf",
        },
    )
    assert switch.status_code == 200

    proposed = client.post(
        "/v1/payments/propose",
        headers=headers("phase12-kill-switch-key"),
        json=request_payload(),
    )

    assert proposed.status_code == 200
    assert proposed.json()["decision"] == "BLOCK"
    assert proposed.json()["gateway_status"] == "REJECTED"
    assert "KILL_SWITCH_ACTIVE" in proposed.json()["reason_codes"]
    assert adapter.calls == 0

    operation_id = proposed.json()["operation_id"]
    operation = payments.audit_operation(operation_id)
    assert operation is not None
    assert operation.state == "REJECTED"
    assert operation.dispatch_state == "NOT_DISPATCHED"

    with sqlite3.connect(database) as connection:
        authorization_count = connection.execute(
            "SELECT COUNT(*) FROM authorizations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()[0]
    assert authorization_count == 0


def test_real_gateway_review_creates_approval_without_execution(tmp_path):
    database, approvals, payments, adapter, collector, entrypoint = build_real_system(tmp_path)
    app = create_app(
        db_path=database,
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        api_principal_id=CONTEXT.principal_id,
        api_scope_id=CONTEXT.scope_id,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    response = client.post(
        "/v1/payments/propose",
        headers=headers("integration-review-key"),
        json=request_payload(amount="6.00"),
    )

    assert response.status_code == 202
    assert response.json()["decision"] == "REVIEW"
    assert response.json()["gateway_status"] == "REVIEW_REQUIRED"
    assert response.json()["approval_id"]
    assert adapter.calls == 0
