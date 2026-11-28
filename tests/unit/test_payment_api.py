"""Focused unit tests for the versioned payment proposal API adapter."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentsentinel.approval_service import create_app
from agentsentinel.payment_api import (
    SQLitePaymentIdempotencyStore,
    canonical_request_fingerprint,
    key_digest,
    normalize_idempotency_key,
    PaymentProposalRequest,
    validate_api_secret,
)
from agentsentinel.payment_gateway import GatewayResult
from agentsentinel.payment_policy import AuthenticatedScope, PolicyAudit, PolicyDecision

API_SECRET = "api-secret-test-value-at-least-32-chars"
APPROVER_SECRET = "approver-secret-test-value-at-least-32-chars"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


class CountingEntryPoint:
    def __init__(self, result: GatewayResult) -> None:
        self.result = result
        self.calls = 0

    def submit_or_request_approval(self, intent, approval_store):
        self.calls += 1
        return self.result


def block_result(operation_id: str) -> GatewayResult:
    decision = PolicyDecision(
        decision_id="decision_test_001",
        operation_id=operation_id,
        outcome="BLOCK",
        reason_codes=("AUTHORIZATION_MISSING",),
        policy_version="payment-policy-v1",
        provider_mode="MOCK",
        evaluated_at=NOW,
        audit_metadata=PolicyAudit(authorization_lookup="missing"),
    )
    return GatewayResult(
        operation_id=operation_id,
        decision=decision,
        status="REJECTED",
        reason_codes=("POLICY_BLOCK",),
        provider_mode="MOCK",
    )


def proposal(**changes):
    values = {
        "merchant_id": "merchant_001",
        "amount": "25.00",
        "currency": "USD",
        "purpose": "Purchase one office keyboard",
        "action": "create_order",
        "target_order_id": None,
    }
    values.update(changes)
    return values


def auth_headers():
    return {"Authorization": f"Bearer {API_SECRET}"}


def test_api_secret_validation_rejects_missing_placeholder_short_and_weak_values():
    valid = "Aa1!" + ("Z9q8R7t6Y5u4I3o2P1" * 2) + "-x"
    assert validate_api_secret(valid)
    for invalid in (
        None,
        "",
        "short",
        "A" * 32,
        "REPLACE_WITH_A_SECRET_OF_AT_LEAST_32_CHARACTERS",
        "replace-with-a-local-api-secret-at-least-32",
        "changeme" + "x" * 24,
    ):
        assert not validate_api_secret(invalid)


def test_secret_shaped_unexpected_field_is_not_echoed(tmp_path):
    app = create_app(
        db_path=tmp_path / "validation.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret="Aa1!" + "Z9q8R7t6Y5u4I3o2P1" + "-valid",
    )
    client = TestClient(app)
    secret = "sk-live-super-secret-value"

    response = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-validation-key", "Authorization": "Bearer " + "Aa1!" + "Z9q8R7t6Y5u4I3o2P1" + "-valid"},
        json={**proposal(), "api_key": secret},
    )

    assert response.status_code == 422
    assert secret not in response.text


def test_missing_api_secret_fails_closed(tmp_path):
    app = create_app(
        db_path=tmp_path / "missing-secret.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=None,
    )
    client = TestClient(app)

    response = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0001", **auth_headers()},
        json=proposal(),
    )

    assert response.status_code in {401, 503}


def test_invalid_api_credentials_do_not_execute(tmp_path):
    entrypoint = CountingEntryPoint(block_result("unused"))
    app = create_app(
        db_path=tmp_path / "unauthorized.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    response = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0002", "Authorization": "Bearer wrong-secret"},
        json=proposal(),
    )

    assert response.status_code == 401
    assert entrypoint.calls == 0


def test_blocked_proposal_is_persisted_and_replayed(tmp_path):
    entrypoint = CountingEntryPoint(block_result("payop_placeholder"))
    app = create_app(
        db_path=tmp_path / "block.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    first = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0003", **auth_headers()},
        json=proposal(),
    )

    second = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0003", **auth_headers()},
        json=proposal(),
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()
    assert entrypoint.calls == 1


def test_same_key_with_different_purpose_returns_conflict(tmp_path):
    entrypoint = CountingEntryPoint(block_result("payop_placeholder"))
    app = create_app(
        db_path=tmp_path / "conflict.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    first = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0004", **auth_headers()},
        json=proposal(purpose="Keyboard purchase"),
    )
    second = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0004", **auth_headers()},
        json=proposal(purpose="Monitor purchase"),
    )

    assert first.status_code == 200
    assert second.status_code == 409
    assert entrypoint.calls == 1


def test_concurrent_identical_requests_admit_one_submission(tmp_path):
    entrypoint = CountingEntryPoint(block_result("payop_placeholder"))
    app = create_app(
        db_path=tmp_path / "concurrent.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        payment_entrypoint=entrypoint,
    )

    def send(_):
        with TestClient(app) as client:
            return client.post(
                "/v1/payments/propose",
                headers={"Idempotency-Key": "idem-key-0005", **auth_headers()},
                json=proposal(),
            )

    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(send, range(8)))

    assert entrypoint.calls == 1
    assert all(response.status_code in {200, 202} for response in responses), [(response.status_code, response.json()) for response in responses]


def test_recovery_lease_owner_prevents_stale_completion(tmp_path):
    store = SQLitePaymentIdempotencyStore(tmp_path / "lease.sqlite", lease_seconds=1)
    digest = key_digest("single_tenant_scope", "idem-lease-owner")

    reserved = store.reserve(
        key_digest=digest,
        request_fingerprint="b" * 64,
        canonical_request_json='{"action":"create_order"}',
        operation_id="payop_" + "a" * 24,
        intent_id="payintent_" + "b" * 24,
        trace_id="paytrace_" + "c" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="a" * 64,
        now=NOW,
    )
    assert reserved.record is not None
    owner_initial = reserved.record.lease_owner

    with sqlite3.connect(tmp_path / "lease.sqlite") as conn:
        conn.execute(
            "UPDATE payment_api_idempotency SET lease_expires_at=? WHERE key_digest=?",
            ((NOW - timedelta(seconds=1)).isoformat(), digest),
        )

    owner_one = store.claim_recovery(key_digest=digest, now=NOW)
    assert owner_one.state == "ADMITTED"
    assert owner_one.owner_token is not None

    with sqlite3.connect(tmp_path / "lease.sqlite") as conn:
        conn.execute(
            "UPDATE payment_api_idempotency SET lease_expires_at=? WHERE key_digest=?",
            ((NOW - timedelta(seconds=1)).isoformat(), digest),
        )

    owner_two = store.claim_recovery(key_digest=digest, now=NOW)
    assert owner_two.state == "ADMITTED"
    assert owner_two.owner_token is not None

    stale_completed = store.complete(
        key_digest=digest,
        owner_token=owner_initial or "",
        state="COMPLETED",
        response_json='{"operation_id":"stale"}',
        now=NOW,
    )
    assert stale_completed is False

    owner_one_completed = store.complete(
        key_digest=digest,
        owner_token=owner_one.owner_token or "",
        state="COMPLETED",
        response_json='{"operation_id":"owner-one"}',
        now=NOW,
    )
    assert owner_one_completed is False

    owner_two_completed = store.complete(
        key_digest=digest,
        owner_token=owner_two.owner_token or "",
        state="COMPLETED",
        response_json='{"operation_id":"owner-two"}',
        now=NOW,
    )
    assert owner_two_completed is True


def test_legacy_row_without_requested_at_is_not_reconstructed(tmp_path):
    store = SQLitePaymentIdempotencyStore(tmp_path / "legacy.sqlite")
    digest = key_digest("single_tenant_scope", "idem-legacy-row")
    reserved = store.reserve(
        key_digest=digest,
        request_fingerprint="c" * 64,
        canonical_request_json='{"merchant_id":"merchant_001","amount":"3.00","currency":"USD","purpose":"Legacy","action":"create_order","target_order_id":null}',
        operation_id="payop_" + "d" * 24,
        intent_id="payintent_" + "e" * 24,
        trace_id="paytrace_" + "f" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="d" * 64,
        now=NOW,
    )
    assert reserved.state == "ADMITTED"

    with sqlite3.connect(tmp_path / "legacy.sqlite") as conn:
        conn.execute(
            "UPDATE payment_api_idempotency SET requested_at=NULL,gateway_fingerprint=NULL,lease_expires_at=? WHERE key_digest=?",
            ((NOW - timedelta(seconds=1)).isoformat(), digest),
        )

    claimed = store.claim_recovery(key_digest=digest, now=NOW)
    assert claimed.state == "ADMITTED"
    assert claimed.record is not None
    assert claimed.record.requested_at is None
    assert claimed.record.gateway_fingerprint is None


def test_api_completion_database_failure_returns_false(tmp_path):
    store = SQLitePaymentIdempotencyStore(tmp_path / "complete-failure.sqlite")
    digest = key_digest("single_tenant_scope", "idem-complete-failure")
    reserved = store.reserve(
        key_digest=digest,
        request_fingerprint="e" * 64,
        canonical_request_json='{"action":"create_order"}',
        operation_id="payop_" + "f" * 24,
        intent_id="payintent_" + "g" * 24,
        trace_id="paytrace_" + "h" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="e" * 64,
        now=NOW,
    )
    assert reserved.record is not None

    held = sqlite3.connect(tmp_path / "complete-failure.sqlite", isolation_level=None)
    held.execute("BEGIN IMMEDIATE")
    try:
        completed = store.complete(
            key_digest=digest,
            owner_token=reserved.record.lease_owner or "",
            state="COMPLETED",
            response_json='{"operation_id":"completed"}',
            now=NOW,
        )
        assert completed is False
    finally:
        held.execute("ROLLBACK")
        held.close()


def test_legacy_schema_migration_leaves_identity_columns_null(tmp_path):
    path = tmp_path / "legacy-schema.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("""
            CREATE TABLE payment_api_idempotency (
                key_digest TEXT PRIMARY KEY,
                request_fingerprint TEXT NOT NULL,
                operation_id TEXT NOT NULL UNIQUE,
                intent_id TEXT NOT NULL UNIQUE,
                trace_id TEXT NOT NULL,
                canonical_request_json TEXT NOT NULL,
                provider_mode TEXT NOT NULL,
                state TEXT NOT NULL,
                response_json TEXT,
                lease_owner TEXT,
                lease_expires_at TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT
            )
        """)
        conn.execute(
            """INSERT INTO payment_api_idempotency
            (key_digest,request_fingerprint,operation_id,intent_id,trace_id,canonical_request_json,
             provider_mode,state,response_json,lease_owner,lease_expires_at,created_at,completed_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "legacy-digest", "legacy-fingerprint", "payop_" + "x" * 24,
                "payintent_" + "y" * 24, "paytrace_" + "z" * 24,
                '{"action":"create_order"}', "MOCK", "IN_PROGRESS", None,
                None, None, NOW.isoformat(), None,
            ),
        )

    store = SQLitePaymentIdempotencyStore(path)
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(payment_api_idempotency)")}
        legacy = conn.execute(
            "SELECT requested_at,gateway_fingerprint FROM payment_api_idempotency WHERE key_digest=?",
            ("legacy-digest",),
        ).fetchone()

    assert {"requested_at", "gateway_fingerprint"} <= columns
    assert legacy == (None, None)


def test_terminal_response_replays_after_store_restart(tmp_path):
    path = tmp_path / "restart.sqlite"
    store = SQLitePaymentIdempotencyStore(path)
    digest = key_digest("single_tenant_scope", "idem-restart")
    reserved = store.reserve(
        key_digest=digest,
        request_fingerprint="f" * 64,
        canonical_request_json='{"action":"create_order"}',
        operation_id="payop_" + "g" * 24,
        intent_id="payintent_" + "h" * 24,
        trace_id="paytrace_" + "i" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="f" * 64,
        now=NOW,
    )
    assert reserved.record is not None
    assert store.complete(
        key_digest=digest,
        owner_token=reserved.record.lease_owner or "",
        state="COMPLETED",
        response_json='{"operation_id":"restart-complete","gateway_status":"COMPLETED"}',
        now=NOW,
    )

    restarted = SQLitePaymentIdempotencyStore(path)
    replay = restarted.reserve(
        key_digest=digest,
        request_fingerprint="f" * 64,
        canonical_request_json='{"action":"create_order"}',
        operation_id="payop_" + "g" * 24,
        intent_id="payintent_" + "h" * 24,
        trace_id="paytrace_" + "i" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="f" * 64,
        now=NOW,
    )

    assert replay.state == "TERMINAL"
    assert replay.record is not None
    assert replay.record.state == "COMPLETED"
    assert replay.record.response_json is not None


def test_duplicate_in_progress_returns_stable_operation_reference(tmp_path):
    store = SQLitePaymentIdempotencyStore(tmp_path / "api.sqlite")
    request = PaymentProposalRequest.model_validate(proposal())
    fingerprint = canonical_request_fingerprint(request)
    digest = key_digest("single_tenant_scope", "idem-key-0006")

    first = store.reserve(
        key_digest=digest,
        request_fingerprint=fingerprint,
        canonical_request_json='{"action":"create_order"}',
        operation_id="payop_" + "a" * 24,
        intent_id="payintent_" + "b" * 24,
        trace_id="paytrace_" + "c" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="a" * 64,
        now=NOW,
    )
    second = store.reserve(
        key_digest=digest,
        request_fingerprint=fingerprint,
        canonical_request_json='{"action":"create_order"}',
        operation_id="payop_" + "d" * 24,
        intent_id="payintent_" + "e" * 24,
        trace_id="paytrace_" + "f" * 24,
        provider_mode="MOCK",
        requested_at=NOW,
        gateway_fingerprint="a" * 64,
        now=NOW,
    )

    assert first.state == "ADMITTED"
    assert second.state == "IN_PROGRESS"
    assert second.record is not None
    assert second.record.operation_id == first.record.operation_id


def test_uncertain_gateway_result_is_replayed_without_gateway_call(tmp_path):
    uncertain = GatewayResult(
        operation_id="payop_placeholder",
        decision=None,
        status="UNCERTAIN",
        reason_codes=("RECONCILIATION_REQUIRED",),
        provider_mode="MOCK",
    )
    entrypoint = CountingEntryPoint(uncertain)
    app = create_app(
        db_path=tmp_path / "uncertain.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
        payment_entrypoint=entrypoint,
    )
    client = TestClient(app)

    first = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0007", **auth_headers()},
        json=proposal(),
    )
    second = client.post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0007", **auth_headers()},
        json=proposal(),
    )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["gateway_status"] == "UNCERTAIN"
    assert second.json() == first.json()
    assert entrypoint.calls == 1


def test_canonical_fingerprint_includes_all_policy_fields():
    base = PaymentProposalRequest.model_validate(proposal())

    for changed in (
        proposal(amount="26.00"),
        proposal(merchant_id="merchant_002"),
        proposal(purpose="Different purpose"),
        proposal(action="capture_order", target_order_id="order_001"),
    ):
        changed_request = PaymentProposalRequest.model_validate(changed)
        assert canonical_request_fingerprint(changed_request) != canonical_request_fingerprint(base)


def test_idempotency_key_and_request_fingerprint_are_separate():
    request = PaymentProposalRequest.model_validate(proposal())

    fingerprint = canonical_request_fingerprint(request)
    assert normalize_idempotency_key("idem-key-0008") == "idem-key-0008"
    assert key_digest("scope-a", "idem-key-0008") != key_digest("scope-b", "idem-key-0008")
    assert len(fingerprint) == 64


def test_public_demo_mode_denies_payment_api_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTSENTINEL_PUBLIC_DEMO", "true")
    monkeypatch.setenv("AGENTSENTINEL_SECURE_COOKIES", "true")
    app = create_app(
        db_path=tmp_path / "public-demo.sqlite",
        approver_secret=APPROVER_SECRET,
        api_secret=API_SECRET,
    )
    response = TestClient(app).post(
        "/v1/payments/propose",
        headers={"Idempotency-Key": "idem-key-0009", **auth_headers()},
        json=proposal(),
    )

    assert response.status_code == 403
