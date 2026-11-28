"""Integration tests for the POST /v1/payments/propose REST adapter."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from agentsentinel.approval_service import ApprovalStore, create_app
from agentsentinel.observability.collector import TraceCollector
from agentsentinel.observability.payment_audit import PaymentAuditChain
from agentsentinel.observability.payment_events import PaymentTelemetryPublisher
from agentsentinel.payment_gateway import AdapterOutcome, PaymentGateway, TestOnlyAdapter, TrustedGatewayEntryPoint
from agentsentinel.payment_policy import AuthenticatedScope, PaymentPolicy
from agentsentinel.payment_sqlite import SQLitePaymentStore

API_SECRET = "api-integration-secret-value-at-least-32"
APPROVER_SECRET = "approver-integration-secret-value-at-least-32"
CONTEXT = AuthenticatedScope(principal_id="api_principal", scope_id="api_scope")


class FakeAdapter(TestOnlyAdapter):
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, intent):
        self.calls += 1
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


def build_real_system(tmp_path: Path):
    database = tmp_path / "payment-api.sqlite"
    collected = tmp_path / "collected"
    approvals = ApprovalStore(database, trusted_issuer_id="trusted_approval_service")
    payments = SQLitePaymentStore(database, trusted_issuer_id="trusted_approval_service")
    adapter = FakeAdapter()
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
