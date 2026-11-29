"""Focused repository-contract tests for the SQLite payment safety stores."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentsentinel.approval_service import ApprovalStore
from agentsentinel.persistence import (
    AuthorizationRepositoryAndConsumer,
    KillSwitchRepository,
    PaymentOperationRepository,
    PersistenceIdentity,
)
from agentsentinel.payment_gateway import (
    AdapterOutcome,
    GatewayResult,
    PaymentGateway,
    TestOnlyAdapter,
    _fingerprint,
)
from agentsentinel.payment_policy import AuthenticatedScope, PaymentPolicy
from agentsentinel.payment_sqlite import SQLitePaymentStore, StoreUnavailable
from agentsentinel.schema.payment import Money, PaymentAuthorization, PaymentIntent

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
CONTEXT = AuthenticatedScope(principal_id="contract_principal", scope_id="contract_scope")


class CountingAdapter(TestOnlyAdapter):
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, intent: PaymentIntent) -> AdapterOutcome:
        self.calls += 1
        return AdapterOutcome(status="COMPLETED")


def make_intent(operation_id: str = "contract_operation", **changes) -> PaymentIntent:
    fields = {
        "intent_id": f"intent_{operation_id}",
        "operation_id": operation_id,
        "trace_id": f"trace_{operation_id}",
        "scope_id": CONTEXT.scope_id,
        "money": Money(amount="3.00", currency="USD"),
        "merchant_id": "CONTRACTMERCHANT",
        "purpose": "Persistence contract test",
        "action": "create_order",
        "target_order_id": None,
        "requested_at": NOW,
    }
    fields.update(changes)
    return PaymentIntent.model_validate(fields)


def seed_authorization(db: Path, intent: PaymentIntent, **changes) -> PaymentAuthorization:
    values = {
        "authorization_id": f"auth_{intent.operation_id}",
        "issuer_id": "contract_issuer",
        "scope_id": intent.scope_id,
        "intent_id": intent.intent_id,
        "operation_id": intent.operation_id,
        "merchant_id": intent.merchant_id,
        "money": intent.money,
        "action": intent.action,
        "target_order_id": intent.target_order_id,
        "issued_at": NOW - timedelta(minutes=1),
        "expires_at": NOW + timedelta(minutes=10),
        "status": "issued",
        "record_origin": "application_issued",
    }
    values.update(changes)
    authorization = PaymentAuthorization.model_validate(values)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(
            """INSERT INTO authorizations
            (authorization_id,issuer_id,principal_id,scope_id,intent_id,operation_id,
             merchant_id,amount_text,currency,action,provider_mode,target_order_id,
             issued_at,expires_at,status,closed_at,record_origin,approval_id,
             approval_reason_codes)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                authorization.authorization_id,
                authorization.issuer_id,
                CONTEXT.principal_id,
                authorization.scope_id,
                authorization.intent_id,
                authorization.operation_id,
                authorization.merchant_id,
                str(authorization.money.amount),
                authorization.money.currency,
                authorization.action,
                "MOCK",
                authorization.target_order_id,
                authorization.issued_at.isoformat(),
                authorization.expires_at.isoformat(),
                authorization.status,
                None,
                authorization.record_origin,
                None,
                "[]",
            ),
        )
        connection.commit()
    return authorization


def payment_store(db: Path) -> SQLitePaymentStore:
    return SQLitePaymentStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)


def operation_row(db: Path, operation_id: str) -> tuple:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(
            "SELECT state,dispatch_state,result_json,updated_at FROM operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()


def authorization_row(db: Path, operation_id: str) -> tuple:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(
            "SELECT status,closed_at,merchant_id,scope_id,intent_id,operation_id,action "
            "FROM authorizations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()


def test_sqlite_repository_protocol_conformance_and_identity(tmp_path: Path):
    db = tmp_path / "contract.sqlite"
    payments = payment_store(db)
    approvals = ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)

    assert isinstance(payments, PaymentOperationRepository)
    assert isinstance(payments, AuthorizationRepositoryAndConsumer)
    assert isinstance(payments, PersistenceIdentity)
    assert isinstance(approvals, KillSwitchRepository)
    assert isinstance(approvals, PersistenceIdentity)
    assert payments.persistence_identity == approvals.persistence_identity

    other = payment_store(tmp_path / "other.sqlite")
    assert other.persistence_identity != payments.persistence_identity


def test_valid_reservation_duplicate_and_conflict(tmp_path: Path):
    db = tmp_path / "operation_contract.sqlite"
    payments = payment_store(db)
    intent = make_intent()
    fingerprint = _fingerprint(intent, CONTEXT)

    assert payments.reserve_intent(intent, CONTEXT, fingerprint).state == "NEW"
    duplicate = payments.reserve_intent(intent, CONTEXT, fingerprint)
    assert duplicate.state == "RESERVED"

    changed = make_intent(merchant_id="OTHERCONTRACTMERCHANT")
    conflict_fingerprint = _fingerprint(changed, CONTEXT)
    assert payments.reserve_intent(changed, CONTEXT, conflict_fingerprint).state == "CONFLICT"

    original_row = operation_row(db, intent.operation_id)
    assert original_row[0:2] == ("RESERVED", "NOT_DISPATCHED")


def test_terminal_finish_rejects_invalid_transition_and_preserves_state(tmp_path: Path):
    db = tmp_path / "invalid_finish.sqlite"
    ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    payments = payment_store(db)
    intent = make_intent("invalid_finish_operation")
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)
    assert payments.reserve_intent(intent, CONTEXT, fingerprint).state == "NEW"

    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(intent, CONTEXT)
    assert payments.claim(CONTEXT, intent, decision, require_kill_switch=True)
    assert payments.mark_dispatch_intent(intent.operation_id, fingerprint, require_kill_switch=True)

    completed = GatewayResult(
        operation_id=intent.operation_id,
        provider_mode="MOCK",
        decision=decision,
        status="COMPLETED",
        reason_codes=("EXECUTED_FAKE",),
    )
    payments.finish(intent.operation_id, fingerprint, completed)

    before = operation_row(db, intent.operation_id)
    assert before[0:2] == ("COMPLETED", "MAY_HAVE_DISPATCHED")

    invalid = GatewayResult(
        operation_id=intent.operation_id,
        provider_mode="MOCK",
        decision=decision,
        status="REJECTED",
        reason_codes=("RECOVERY_NOT_DISPATCHED",),
    )
    with pytest.raises(StoreUnavailable):
        payments.finish(intent.operation_id, fingerprint, invalid)

    after = operation_row(db, intent.operation_id)
    assert after == before


def test_authorization_exact_binding_and_one_time_consumption(tmp_path: Path):
    db = tmp_path / "authorization_contract.sqlite"
    payments = payment_store(db)
    intent = make_intent()
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)

    assert payments.reserve_intent(intent, CONTEXT, fingerprint).state == "NEW"
    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(intent, CONTEXT)
    assert decision.outcome == "ALLOW"

    assert payments.claim(CONTEXT, intent, decision)
    assert not payments.claim(CONTEXT, intent, decision)

    row = authorization_row(db, intent.operation_id)
    assert row[0] == "consumed"
    assert row[2:] == ("CONTRACTMERCHANT", CONTEXT.scope_id, intent.intent_id, intent.operation_id, "create_order")


# Revoked authorization runtime behavior is covered by test_inactive_authorization_never_executes
# in tests/unit/test_payment_gateway.py; this module does not duplicate it.
def test_authorization_mismatch_and_expired_are_rejected(tmp_path: Path):
    db = tmp_path / "authorization_failures.sqlite"
    payments = payment_store(db)

    intent = make_intent("authorization_mismatch")
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)
    payments.reserve_intent(intent, CONTEXT, fingerprint)

    wrong_scope = AuthenticatedScope(principal_id=CONTEXT.principal_id, scope_id="wrong_scope")
    policy = PaymentPolicy(payments, clock=lambda: NOW)
    assert policy.evaluate(intent, wrong_scope).outcome == "BLOCK"

    changed_amount = make_intent("authorization_mismatch", **{"money": Money(amount="4.00", currency="USD")})
    changed_fingerprint = _fingerprint(changed_amount, CONTEXT)
    assert payments.reserve_intent(changed_amount, CONTEXT, changed_fingerprint).state == "CONFLICT"

    expired_db = tmp_path / "authorization_expired.sqlite"
    expired_store = payment_store(expired_db)
    expired_intent = make_intent("authorization_expired")
    seed_authorization(expired_db, expired_intent, expires_at=NOW - timedelta(seconds=1))
    expired_fingerprint = _fingerprint(expired_intent, CONTEXT)
    expired_store.reserve_intent(expired_intent, CONTEXT, expired_fingerprint)
    expired_decision = PaymentPolicy(expired_store, clock=lambda: NOW).evaluate(expired_intent, CONTEXT)
    assert expired_decision.outcome == "BLOCK"


def test_failed_operation_claim_does_not_consume_authorization(tmp_path: Path):
    db = tmp_path / "failed_claim.sqlite"
    payments = payment_store(db)
    intent = make_intent("failed_claim")
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)
    payments.reserve_intent(intent, CONTEXT, fingerprint)

    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TRIGGER fail_claim_update BEFORE UPDATE OF state ON operations "
            "WHEN NEW.state='CLAIMED' BEGIN SELECT RAISE(ABORT, 'contract rollback'); END"
        )
        connection.commit()

    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(intent, CONTEXT)
    with pytest.raises(StoreUnavailable):
        payments.claim(CONTEXT, intent, decision)

    assert authorization_row(db, intent.operation_id)[0] == "issued"

    operation_row_after = operation_row(db, intent.operation_id)
    assert operation_row_after[0:3] == ("RESERVED", "NOT_DISPATCHED", None)
    with closing(sqlite3.connect(db)) as connection:
        claim_events = connection.execute(
            "SELECT COUNT(*) FROM operation_events WHERE operation_id=? AND event_type='claim'",
            (intent.operation_id,),
        ).fetchone()[0]
    assert claim_events == 0


def test_kill_switch_persists_and_serializes_with_claim_and_marker(tmp_path: Path):
    db = tmp_path / "kill_switch_contract.sqlite"
    approvals = ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    payments = payment_store(db)

    assert approvals.read_kill_switch().enabled is False
    approvals.set_kill_switch(enabled=True, actor_role="approver", reason_code="KILL_SWITCH_ENABLED")
    reloaded = ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    assert reloaded.read_kill_switch().enabled is True

    intent = make_intent("kill_contract")
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)
    payments.reserve_intent(intent, CONTEXT, fingerprint)
    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(intent, CONTEXT)

    assert not payments.claim(CONTEXT, intent, decision, require_kill_switch=True)
    assert not payments.mark_dispatch_intent(intent.operation_id, fingerprint, require_kill_switch=True)

    row = operation_row(db, intent.operation_id)
    assert row[0:2] == ("RESERVED", "NOT_DISPATCHED")
    assert authorization_row(db, intent.operation_id)[0] == "issued"


def test_already_marked_dispatch_replays_uncertain_without_redispatch(tmp_path: Path):
    db = tmp_path / "dispatch_contract.sqlite"
    approvals = ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    payments = payment_store(db)
    intent = make_intent("dispatch_contract")
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)
    payments.reserve_intent(intent, CONTEXT, fingerprint)
    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(intent, CONTEXT)

    assert payments.claim(CONTEXT, intent, decision, require_kill_switch=True)
    assert payments.mark_dispatch_intent(intent.operation_id, fingerprint, require_kill_switch=True)

    row = operation_row(db, intent.operation_id)
    assert row[0:2] == ("CLAIMED", "MAY_HAVE_DISPATCHED")

    adapter = CountingAdapter()
    gateway = PaymentGateway(policy, payments, payments, adapter, kill_switch=approvals)
    result = gateway.submit(intent, CONTEXT)
    replay = gateway.submit(intent, CONTEXT)

    assert result.status == replay.status == "UNCERTAIN"
    assert adapter.calls == 0


def test_operation_event_history_tracks_reserve_claim_marker_and_finish(tmp_path: Path):
    db = tmp_path / "event_history_contract.sqlite"
    ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    payments = payment_store(db)
    intent = make_intent("event_history_contract")
    seed_authorization(db, intent)
    fingerprint = _fingerprint(intent, CONTEXT)

    assert payments.reserve_intent(intent, CONTEXT, fingerprint).state == "NEW"
    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(intent, CONTEXT)
    assert payments.claim(CONTEXT, intent, decision, require_kill_switch=True)
    assert payments.mark_dispatch_intent(intent.operation_id, fingerprint, require_kill_switch=True)

    completed = GatewayResult(
        operation_id=intent.operation_id,
        provider_mode="MOCK",
        decision=decision,
        status="COMPLETED",
        reason_codes=("EXECUTED_FAKE",),
    )
    payments.finish(intent.operation_id, fingerprint, completed)

    with closing(sqlite3.connect(db)) as connection:
        events = connection.execute(
            "SELECT from_state,to_state,event_type,reason_code FROM operation_events "
            "WHERE operation_id=? ORDER BY event_id",
            (intent.operation_id,),
        ).fetchall()

    assert [(row[0], row[1], row[2]) for row in events] == [
        (None, "RESERVED", "reserve"),
        ("RESERVED", "CLAIMED", "claim"),
        ("CLAIMED", "CLAIMED", "dispatch_intent"),
        ("CLAIMED", "COMPLETED", "finish"),
    ]
    assert len(events) == 4
    assert events[-1][3] is None

    final_row = operation_row(db, intent.operation_id)
    assert final_row[0:2] == ("COMPLETED", "MAY_HAVE_DISPATCHED")
    final_result = GatewayResult.model_validate_json(final_row[2])
    assert final_result.status == completed.status
    assert final_result.reason_codes == completed.reason_codes


def test_kill_switch_deactivation_persists_across_instances(tmp_path: Path):
    db = tmp_path / "kill_switch_deactivate.sqlite"
    approvals = ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    approvals.set_kill_switch(enabled=True, actor_role="approver", reason_code="KILL_SWITCH_ENABLED")
    approvals.set_kill_switch(enabled=False, actor_role="approver", reason_code="KILL_SWITCH_DISABLED")

    reloaded = ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    assert reloaded.read_kill_switch().enabled is False


def test_targeted_recovery_contracts(tmp_path: Path):
    db = tmp_path / "recovery_contract.sqlite"
    ApprovalStore(db, trusted_issuer_id="contract_issuer", clock=lambda: NOW)
    payments = payment_store(db)

    never_dispatched = make_intent("recovery_not_dispatched")
    seed_authorization(db, never_dispatched)
    never_fingerprint = _fingerprint(never_dispatched, CONTEXT)
    payments.reserve_intent(never_dispatched, CONTEXT, never_fingerprint)
    recovered = payments.recover_operation(
        never_dispatched.operation_id,
        never_fingerprint,
        stale_before=NOW + timedelta(seconds=1),
    )
    assert recovered.transitioned
    assert recovered.result is not None
    assert recovered.result.status == "REJECTED"
    assert operation_row(db, never_dispatched.operation_id)[0:2] == ("REJECTED", "NOT_DISPATCHED")

    may_dispatch = make_intent("recovery_may_dispatch")
    seed_authorization(db, may_dispatch)
    may_fingerprint = _fingerprint(may_dispatch, CONTEXT)
    payments.reserve_intent(may_dispatch, CONTEXT, may_fingerprint)
    policy = PaymentPolicy(payments, clock=lambda: NOW)
    decision = policy.evaluate(may_dispatch, CONTEXT)
    assert payments.claim(CONTEXT, may_dispatch, decision, require_kill_switch=True)
    assert payments.mark_dispatch_intent(may_dispatch.operation_id, may_fingerprint, require_kill_switch=True)
    uncertain = payments.recover_operation(
        may_dispatch.operation_id,
        may_fingerprint,
        stale_before=NOW + timedelta(seconds=1),
    )
    assert uncertain.transitioned
    assert uncertain.result is not None
    assert uncertain.result.status == "UNCERTAIN"

    uncertain_row = operation_row(db, may_dispatch.operation_id)
    assert uncertain_row[0:2] == ("UNCERTAIN", "MAY_HAVE_DISPATCHED")

    repeated_uncertain = payments.recover_operation(
        may_dispatch.operation_id,
        may_fingerprint,
        stale_before=NOW + timedelta(seconds=1),
    )
    assert repeated_uncertain.outcome == "TERMINAL"
    assert repeated_uncertain.result is not None
    assert repeated_uncertain.result.status == "UNCERTAIN"

    terminal = payments.recover_operation(
        may_dispatch.operation_id,
        may_fingerprint,
        stale_before=NOW + timedelta(seconds=1),
    )
    assert terminal.outcome == "TERMINAL"

    mismatch = payments.recover_operation(
        may_dispatch.operation_id,
        "0" * 64,
        stale_before=NOW + timedelta(seconds=1),
    )
    assert mismatch.outcome == "FINGERPRINT_MISMATCH"
    mismatch_row = operation_row(db, may_dispatch.operation_id)
    assert mismatch_row == uncertain_row
    mismatch_row = operation_row(db, may_dispatch.operation_id)
    assert mismatch_row[0:2] == ("UNCERTAIN", "MAY_HAVE_DISPATCHED")
