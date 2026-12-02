from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from agentsentinel.approval_service import ApprovalStore
from agentsentinel.data.payment_synth_traces import generate_payment_traces
from agentsentinel.detectors.payment import (
    PaymentDetectorAdapter,
    PaymentDetection,
    PaymentDetectorAdvisoryProvider,
)
from agentsentinel.observability.collector import TraceCollector
from agentsentinel.observability.payment_audit import PaymentAuditChain, PaymentAuditUnavailable
from agentsentinel.observability.payment_events import PaymentTelemetryPublisher, build_payment_event
from agentsentinel.payment_gateway import AdapterOutcome, PaymentGateway, TestOnlyAdapter
from agentsentinel.payment_policy import AuthenticatedScope, PaymentPolicy
from agentsentinel.payment_sqlite import SQLitePaymentStore
from agentsentinel.schema.payment import Money, PaymentIntent
from agentsentinel.schema.payment_telemetry import PaymentEventType, PaymentTelemetryEvent

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc)
CONTEXT = AuthenticatedScope(principal_id="payment_user", scope_id="payment_scope")
MERCHANT = "MERCHANT001"


def make_intent(operation_id: str = "payment_op_001", amount: str = "4.00") -> PaymentIntent:
    return PaymentIntent(
        intent_id="payment_intent_001",
        operation_id=operation_id,
        trace_id="payment_trace_001",
        scope_id=CONTEXT.scope_id,
        money=Money(amount=amount, currency="USD"),
        merchant_id=MERCHANT,
        purpose="Offline telemetry test",
        action="create_order",
        requested_at=NOW,
    )


def make_event(
    event_id: str = "evt_audit_001",
    event_type: PaymentEventType = "PAYMENT_PROPOSED",
):
    return build_payment_event(
        event_type=event_type,
        trace_id="payment_trace_001",
        operation_id="payment_op_001",
        payment_intent_id="payment_intent_001",
        action="create_order",
        actor_role="application",
        timestamp=NOW,
    ).model_copy(update={"event_id": event_id})


def audit_storage_state(chain: PaymentAuditChain):
    with sqlite3.connect(chain.path) as conn:
        events = conn.execute(
            "SELECT event_id,canonical_event,inserted_at FROM payment_events ORDER BY event_id"
        ).fetchall()
        records = conn.execute(
            "SELECT sequence_number,previous_record_hash,canonical_event,event_timestamp,"
            "event_type,actor_role,record_id,current_record_hash "
            "FROM payment_audit_chain ORDER BY sequence_number"
        ).fetchall()
    return events, records, chain.anchor_path.read_bytes()


class CountingAdapter(TestOnlyAdapter):
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, intent: PaymentIntent) -> AdapterOutcome:
        self.calls += 1
        return AdapterOutcome(status="COMPLETED")


class FailingCollector:
    def capture_payment_event(self, raw_event):
        raise OSError("storage details are deliberately not surfaced")


def test_gateway_and_approval_events_share_trace_and_span_correlation(tmp_path):
    collector = TraceCollector(tmp_path / "collected")
    publisher = PaymentTelemetryPublisher(collector)
    db = tmp_path / "shared.sqlite"
    approvals = ApprovalStore(db, clock=lambda: NOW, telemetry_publisher=publisher)
    intent = make_intent()
    request = approvals.create_approval(intent=intent, context=CONTEXT)
    approvals.approve_approval(request.approval_id, request_fingerprint=request.request_fingerprint)

    store = SQLitePaymentStore(db, trusted_issuer_id="trusted_approval_service", clock=lambda: NOW)
    adapter = CountingAdapter()
    gateway = PaymentGateway(
        PaymentPolicy(store, clock=lambda: NOW), store, store, adapter, telemetry_publisher=publisher
    )
    result = gateway.submit(intent, CONTEXT)

    assert result.status == "COMPLETED"
    assert adapter.calls == 1
    events = PaymentAuditChain(tmp_path / "collected" / "payment_telemetry.sqlite")
    with sqlite3.connect(events.path) as conn:
        payloads = [json.loads(row[0]) for row in conn.execute(
            "SELECT canonical_event FROM payment_events ORDER BY rowid"
        )]
    assert [item["event_type"] for item in payloads] == [
        "APPROVAL_REQUESTED",
        "APPROVAL_APPROVED",
        "APPROVAL_GRANTED",
        "PAYMENT_PROPOSED",
        "POLICY_EVALUATED",
        "PAYMENT_DISPATCHED",
        "PAYMENT_COMPLETED",
    ]
    assert {item["trace_id"] for item in payloads} == {intent.trace_id}
    assert {item["operation_id"] for item in payloads} == {intent.operation_id}
    assert payloads[0]["approval_id"] == request.approval_id
    by_type = {item["event_type"]: item for item in payloads}
    assert by_type["POLICY_EVALUATED"]["parent_span_id"] == by_type["PAYMENT_PROPOSED"]["span_id"]
    assert by_type["PAYMENT_DISPATCHED"]["parent_span_id"] == by_type["POLICY_EVALUATED"]["span_id"]
    assert by_type["PAYMENT_COMPLETED"]["parent_span_id"] == by_type["PAYMENT_DISPATCHED"]["span_id"]


def test_payment_event_schema_and_collector_reject_sensitive_fields(tmp_path):
    collector = TraceCollector(tmp_path / "collected")
    raw = make_event().model_dump(mode="json")
    raw["approver_secret"] = "RAW_APPROVER_SECRET"
    result = collector.capture_payment_event(raw)
    assert result.status == "rejected"
    assert collector.payment_diagnostics[-1].reason_code.startswith("INVALID_PAYMENT_EVENT")
    assert "RAW_APPROVER_SECRET" not in repr(collector.payment_diagnostics)
    rejection = (tmp_path / "collected" / "rejected" / "payment_telemetry.jsonl").read_text()
    assert "RAW_APPROVER_SECRET" not in rejection
    assert "INVALID_PAYMENT_EVENT" in rejection

    invalid = make_event().model_dump(mode="json")
    invalid["reason_codes"] = ["merchant name includes private data"]
    with pytest.raises(ValueError):
        PaymentTelemetryEvent.model_validate(invalid)


def test_duplicate_telemetry_event_is_idempotent(tmp_path):
    chain = PaymentAuditChain(tmp_path / "telemetry.sqlite")
    first = make_event()
    assert chain.append(first) == "appended"
    assert chain.append(first) == "duplicate"
    assert chain.record_count() == 1
    assert chain.verify().valid
    with sqlite3.connect(chain.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payment_events").fetchone()[0] == 1


def test_duplicate_telemetry_event_ignores_timestamp_and_duration(tmp_path):
    chain = PaymentAuditChain(tmp_path / "telemetry.sqlite")
    first = make_event()
    retry = first.model_copy(
        update={
            "timestamp": datetime(2026, 10, 28, 12, 1, tzinfo=timezone.utc),
            "duration_ms": 1.5,
        }
    )

    assert chain.append(first) == "appended"
    assert chain.append(retry) == "duplicate"
    assert chain.record_count() == 1
    assert chain.verify().valid


def test_audit_orphan_event_row_fails_closed_without_repair(tmp_path):
    chain = PaymentAuditChain(tmp_path / "orphan_event.sqlite")
    event = make_event("evt_orphan_event")
    canonical_event = chain.canonical_json(event.model_dump(mode="json"))
    with sqlite3.connect(chain.path) as conn:
        conn.execute(
            "INSERT INTO payment_events(event_id,canonical_event,inserted_at) VALUES(?,?,?)",
            (event.event_id, canonical_event, event.timestamp.isoformat()),
        )

    before = audit_storage_state(chain)
    with pytest.raises(PaymentAuditUnavailable):
        chain.append(event)
    with pytest.raises(PaymentAuditUnavailable):
        PaymentAuditChain(chain.path)

    assert audit_storage_state(chain) == before
    assert not chain.verify().valid


def test_audit_orphan_chain_row_fails_closed_without_repair(tmp_path):
    chain = PaymentAuditChain(tmp_path / "orphan_chain.sqlite")
    event = make_event("evt_orphan_chain")
    assert chain.append(event) == "appended"
    with sqlite3.connect(chain.path) as conn:
        conn.execute("DELETE FROM payment_events WHERE event_id=?", (event.event_id,))

    before = audit_storage_state(chain)
    with pytest.raises(PaymentAuditUnavailable):
        chain.append(event)
    with pytest.raises(PaymentAuditUnavailable):
        PaymentAuditChain(chain.path)

    assert audit_storage_state(chain) == before
    assert not chain.verify().valid


def test_audit_event_payload_mismatch_fails_closed_without_repair(tmp_path):
    chain = PaymentAuditChain(tmp_path / "mismatched_pair.sqlite")
    event = make_event("evt_mismatched_pair")
    assert chain.append(event) == "appended"
    with sqlite3.connect(chain.path) as conn:
        payload = json.loads(
            conn.execute(
                "SELECT canonical_event FROM payment_events WHERE event_id=?",
                (event.event_id,),
            ).fetchone()[0]
        )
        payload["operation_id"] = "different_operation"
        conn.execute(
            "UPDATE payment_events SET canonical_event=? WHERE event_id=?",
            (chain.canonical_json(payload), event.event_id),
        )

    before = audit_storage_state(chain)
    with pytest.raises(PaymentAuditUnavailable):
        chain.append(event)
    with pytest.raises(PaymentAuditUnavailable):
        PaymentAuditChain(chain.path)

    assert audit_storage_state(chain) == before
    assert not chain.verify().valid


def test_duplicate_event_ids_in_chain_fail_closed_without_repair(tmp_path):
    chain = PaymentAuditChain(tmp_path / "duplicate_chain_event_id.sqlite")
    first = make_event("evt_duplicate_chain_id")
    second = make_event("evt_other_chain_id")
    assert chain.append(first) == "appended"
    assert chain.append(second) == "appended"
    with sqlite3.connect(chain.path) as conn:
        first_payload = conn.execute(
            "SELECT canonical_event FROM payment_audit_chain WHERE sequence_number=1"
        ).fetchone()[0]
        conn.execute(
            "UPDATE payment_audit_chain SET canonical_event=? WHERE sequence_number=2",
            (first_payload,),
        )

    before = audit_storage_state(chain)
    verification = chain.verify()
    assert not verification.valid
    assert verification.reason_code == "DUPLICATE_EVENT_ID"
    with pytest.raises(PaymentAuditUnavailable):
        chain.append(first)
    with pytest.raises(PaymentAuditUnavailable):
        PaymentAuditChain(chain.path)

    assert audit_storage_state(chain) == before


def test_collector_failure_does_not_authorize_or_execute(tmp_path):
    publisher = PaymentTelemetryPublisher(FailingCollector())
    store = SQLitePaymentStore(tmp_path / "payment.sqlite", trusted_issuer_id="test_issuer")
    adapter = CountingAdapter()
    gateway = PaymentGateway(PaymentPolicy(store), store, store, adapter, telemetry_publisher=publisher)

    result = gateway.submit(make_intent(), CONTEXT)

    assert result.status == "REJECTED"
    assert result.decision is not None and result.decision.outcome == "BLOCK"
    assert adapter.calls == 0
    assert len(publisher.failures) >= 3
    assert all(reason == "PAYMENT_TELEMETRY_COLLECTOR_FAILURE" for _, reason in publisher.failures)


def test_payment_synthetic_generation_is_deterministic_and_separate():
    first = generate_payment_traces(normal_count=3, per_scenario=1)
    second = generate_payment_traces(normal_count=3, per_scenario=1)
    assert first == second
    assert first[0].scenario == "normal authorized payment"
    assert first[0].label == "normal"
    assert len([trace for trace in first if trace.label == "anomalous"]) == 11


def test_payment_rules_and_isolation_forest_emit_versioned_advisory_results():
    traces = generate_payment_traces(normal_count=70, per_scenario=2)
    adapter = PaymentDetectorAdapter()
    retry_trace = next(trace for trace in traces if trace.scenario == "retry storm")
    rules = adapter.rules(retry_trace.events)
    model = adapter.fit_isolation_forest([trace for trace in traces[:70]])
    forest = adapter.isolation_forest(retry_trace.events, model)

    assert rules.detector_version == "payment-rules-v1"
    assert rules.anomaly is True
    assert "PAYMENT_RETRY_STORM" in rules.reason_codes
    assert forest.detector_version == "payment-iforest-synthetic-v1"
    assert isinstance(forest.anomaly_score, float)
    assert PaymentDetectorAdapter.advisory_signals((rules, forest), "ALLOW") == ("request_review",)


def test_trusted_detector_provider_uses_only_events_and_fails_open_to_policy():
    traces = generate_payment_traces(normal_count=70, per_scenario=1)
    retry_events = next(trace for trace in traces if trace.scenario == "retry storm").events
    adapter = PaymentDetectorAdapter()
    provider = PaymentDetectorAdvisoryProvider(adapter, lambda intent, context: retry_events)
    assert provider.signals_for(make_intent(), CONTEXT) == ("request_review",)

    unavailable = PaymentDetectorAdvisoryProvider(
        adapter, lambda intent, context: (_ for _ in ()).throw(RuntimeError("unavailable"))
    )
    assert unavailable.signals_for(make_intent(), CONTEXT) == ()
    assert unavailable.diagnostics == ["PAYMENT_DETECTOR_UNAVAILABLE"]


def test_detector_advisory_never_overrides_block_and_escalates_allowed_review(tmp_path):
    traces = generate_payment_traces(normal_count=70, per_scenario=1)
    adapter = PaymentDetectorAdapter()
    anomaly = adapter.rules(next(trace for trace in traces if trace.scenario == "retry storm").events)
    assert PaymentDetectorAdapter.advisory_signals((anomaly,), "BLOCK") == ()

    db = tmp_path / "approval.sqlite"
    approvals = ApprovalStore(db, clock=lambda: NOW)
    intent = make_intent()
    approval = approvals.create_approval(intent=intent, context=CONTEXT)
    approvals.approve_approval(approval.approval_id, request_fingerprint=approval.request_fingerprint)
    store = SQLitePaymentStore(db, trusted_issuer_id="trusted_approval_service", clock=lambda: NOW)
    policy = PaymentPolicy(store, clock=lambda: NOW)

    assert policy.evaluate(intent, CONTEXT).outcome == "ALLOW"
    advisory = PaymentDetectorAdapter.advisory_signals((anomaly,), "ALLOW")
    escalated = policy.evaluate(intent, CONTEXT, advisory_signals=advisory)
    assert escalated.outcome == "REVIEW"
    assert escalated.reason_codes == ("REVIEW_ADVISORY_SIGNAL",)
    blocked = make_intent(operation_id="payment_op_blocked", amount="11.00")
    assert policy.evaluate(blocked, CONTEXT, advisory_signals=("request_review",)).outcome == "BLOCK"


def test_audit_chain_success_edit_and_reordering_detection(tmp_path):
    db = tmp_path / "audit.sqlite"
    chain = PaymentAuditChain(db)
    assert chain.append(make_event("evt_audit_001")) == "appended"
    assert chain.append(make_event("evt_audit_002", "POLICY_EVALUATED")) == "appended"
    assert chain.verify().valid

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE payment_audit_chain SET event_type='PAYMENT_BLOCKED' WHERE sequence_number=1"
        )
    edited = chain.verify()
    assert not edited.valid and edited.first_broken_sequence == 1

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE payment_audit_chain SET event_type='PAYMENT_PROPOSED' WHERE sequence_number=1"
        )
        conn.execute("UPDATE payment_audit_chain SET sequence_number=10 WHERE sequence_number=1")
        conn.execute("UPDATE payment_audit_chain SET sequence_number=1 WHERE sequence_number=2")
        conn.execute("UPDATE payment_audit_chain SET sequence_number=2 WHERE sequence_number=10")
    reordered = chain.verify()
    assert not reordered.valid
    assert reordered.first_broken_sequence == 1


@pytest.mark.parametrize(
    ("column", "expression"),
    [
        ("event_timestamp", "CAST('not a timestamp' AS BLOB)"),
        ("actor_role", "CAST('application' AS BLOB)"),
        ("record_id", "CAST('operation_001' AS BLOB)"),
        ("sequence_number", "CAST('1' AS BLOB)"),
        ("previous_record_hash", "CAST('0000' AS BLOB)"),
        ("canonical_event", "CAST('{}' AS BLOB)"),
        ("event_type", "17"),
        ("current_record_hash", "CAST('hash' AS BLOB)"),
    ],
)
def test_audit_malformed_sqlite_storage_classes_fail_closed(tmp_path, column, expression):
    chain = PaymentAuditChain(tmp_path / "malformed.sqlite")
    chain.append(make_event())

    with sqlite3.connect(chain.path) as conn:
        if column == "sequence_number":
            row = conn.execute(
                "SELECT sequence_number,previous_record_hash,canonical_event,event_timestamp,"
                "event_type,actor_role,record_id,current_record_hash "
                "FROM payment_audit_chain WHERE sequence_number=1"
            ).fetchone()
            conn.execute("DROP TABLE payment_audit_chain")
            conn.execute(
                "CREATE TABLE payment_audit_chain ("
                "sequence_number, previous_record_hash, canonical_event, event_timestamp, "
                "event_type, actor_role, record_id, current_record_hash)"
            )
            conn.execute("INSERT INTO payment_audit_chain VALUES(?,?,?,?,?,?,?,?)", row)
        conn.execute(
            f"UPDATE payment_audit_chain SET {column}={expression} WHERE sequence_number=1"
        )

    result = chain.verify()

    assert not result.valid
    assert result.records_checked == 0
    assert result.first_broken_sequence == 1
    assert result.reason_code in {"INVALID_ROW", "INVALID_EVENT"}


@pytest.mark.parametrize(
    "column",
    [
        "sequence_number",
        "previous_record_hash",
        "canonical_event",
        "event_timestamp",
        "event_type",
        "actor_role",
        "record_id",
        "current_record_hash",
    ],
)
def test_audit_null_required_values_fail_closed(tmp_path, column):
    chain = PaymentAuditChain(tmp_path / "null.sqlite")
    chain.append(make_event())

    with sqlite3.connect(chain.path) as conn:
        row = conn.execute(
            "SELECT sequence_number,previous_record_hash,canonical_event,event_timestamp,"
            "event_type,actor_role,record_id,current_record_hash "
            "FROM payment_audit_chain WHERE sequence_number=1"
        ).fetchone()
        conn.execute("DROP TABLE payment_audit_chain")
        conn.execute(
            "CREATE TABLE payment_audit_chain ("
            "sequence_number, previous_record_hash, canonical_event, event_timestamp, "
            "event_type, actor_role, record_id, current_record_hash)"
        )
        values = list(row)
        values[
            {
                "sequence_number": 0,
                "previous_record_hash": 1,
                "canonical_event": 2,
                "event_timestamp": 3,
                "event_type": 4,
                "actor_role": 5,
                "record_id": 6,
                "current_record_hash": 7,
            }[column]
        ] = None
        conn.execute(
            "INSERT INTO payment_audit_chain VALUES(?,?,?,?,?,?,?,?)", values
        )

    result = chain.verify()

    assert not result.valid
    assert result.reason_code == "INVALID_ROW"
    assert result.first_broken_sequence == 1


@pytest.mark.parametrize("timestamp", ["not-a-timestamp", "0001-01-01T00:00:00-23:00"])
def test_audit_malformed_timestamp_text_fails_closed(tmp_path, timestamp):
    chain = PaymentAuditChain(tmp_path / "bad_timestamp.sqlite")
    chain.append(make_event())

    with sqlite3.connect(chain.path) as conn:
        conn.execute(
            "UPDATE payment_audit_chain SET event_timestamp=? WHERE sequence_number=1",
            (timestamp,),
        )

    result = chain.verify()

    assert not result.valid
    assert result.reason_code == "INVALID_ROW"


@pytest.mark.parametrize("sequence_number", [1, 2])
def test_audit_malformed_rows_in_any_chain_position_fail_closed(tmp_path, sequence_number):
    chain = PaymentAuditChain(tmp_path / "multiple_rows.sqlite")
    chain.append(make_event("evt_multi_001"))
    chain.append(make_event("evt_multi_002", "POLICY_EVALUATED"))

    with sqlite3.connect(chain.path) as conn:
        conn.execute(
            "UPDATE payment_audit_chain SET actor_role=CAST('application' AS BLOB) "
            "WHERE sequence_number=?",
            (sequence_number,),
        )

    result = chain.verify()

    assert not result.valid
    assert result.reason_code == "INVALID_ROW"
    assert result.first_broken_sequence == sequence_number


@pytest.mark.parametrize("records_to_delete", [1, 2])
def test_audit_checkpoint_detects_deleted_tail_records(tmp_path, records_to_delete):
    db = tmp_path / "audit.sqlite"
    chain = PaymentAuditChain(db)
    for index in range(3):
        chain.append(make_event(f"evt_tail_{index:03d}"))

    with sqlite3.connect(db) as conn:
        conn.execute(
            "DELETE FROM payment_audit_chain WHERE sequence_number > ?",
            (3 - records_to_delete,),
        )

    result = chain.verify()
    assert not result.valid
    assert result.reason_code == "CHECKPOINT_MISMATCH"


def test_audit_checkpoint_detects_tampering_and_rollback(tmp_path):
    db = tmp_path / "audit.sqlite"
    chain = PaymentAuditChain(db)
    chain.append(make_event("evt_checkpoint_001"))
    snapshot = tmp_path / "older.sqlite"
    with sqlite3.connect(db) as source, sqlite3.connect(snapshot) as backup:
        source.backup(backup)

    chain.append(make_event("evt_checkpoint_002", "POLICY_EVALUATED"))
    with sqlite3.connect(db) as restored, sqlite3.connect(snapshot) as backup:
        backup.backup(restored)

    result = chain.verify()
    assert not result.valid
    assert result.reason_code == "CHECKPOINT_MISMATCH"


def test_audit_checkpoint_modification_fails_verification(tmp_path):
    chain = PaymentAuditChain(tmp_path / "audit.sqlite")
    chain.append(make_event("evt_modified_checkpoint"))
    state = json.loads(chain.anchor_path.read_text(encoding="utf-8"))
    state["record_hash"] = "0" * 64
    chain.anchor_path.write_text(json.dumps(state), encoding="utf-8")

    result = chain.verify()
    assert not result.valid
    assert result.reason_code == "CHECKPOINT_MISMATCH"


@pytest.mark.parametrize("corruption", ["sequence", "hash", "head", "checkpoint"])
def test_audit_append_rejects_corrupt_chain_or_checkpoint_without_repair(
    tmp_path, corruption
):
    chain = PaymentAuditChain(tmp_path / f"corrupt_{corruption}.sqlite")
    event = make_event(f"evt_corrupt_{corruption}")
    assert chain.append(event) == "appended"

    if corruption == "sequence":
        with sqlite3.connect(chain.path) as conn:
            conn.execute(
                "UPDATE payment_audit_chain SET sequence_number=2 WHERE sequence_number=1"
            )
    elif corruption == "hash":
        with sqlite3.connect(chain.path) as conn:
            conn.execute(
                "UPDATE payment_audit_chain SET previous_record_hash=? WHERE sequence_number=1",
                ("1" * 64,),
            )
    elif corruption == "head":
        with sqlite3.connect(chain.path) as conn:
            conn.execute(
                "UPDATE payment_audit_chain SET current_record_hash=? WHERE sequence_number=1",
                ("0" * 64,),
            )
    else:
        state = json.loads(chain.anchor_path.read_text(encoding="utf-8"))
        state["record_hash"] = "0" * 64
        chain.anchor_path.write_text(json.dumps(state), encoding="utf-8")

    before = audit_storage_state(chain)
    with pytest.raises(PaymentAuditUnavailable):
        chain.append(event)
    with pytest.raises(PaymentAuditUnavailable):
        PaymentAuditChain(chain.path)

    assert audit_storage_state(chain) == before


def test_missing_checkpoint_does_not_silently_reanchor_existing_chain(tmp_path):
    db = tmp_path / "missing_anchor.sqlite"
    chain = PaymentAuditChain(db)
    chain.append(make_event("evt_missing_anchor"))
    chain.anchor_path.unlink()

    with pytest.raises(PaymentAuditUnavailable, match="checkpoint missing"):
        PaymentAuditChain(db)
    assert not chain.anchor_path.exists()
    with pytest.raises(PaymentAuditUnavailable):
        PaymentAuditChain.open_readonly(db)


def test_missing_checkpoint_does_not_reanchor_after_all_rows_are_deleted(tmp_path):
    db = tmp_path / "empty_missing_anchor.sqlite"
    chain = PaymentAuditChain(db)
    chain.append(make_event("evt_deleted_with_anchor"))
    chain.anchor_path.unlink()
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM payment_audit_chain")
        conn.execute("DELETE FROM payment_events")

    with pytest.raises(PaymentAuditUnavailable, match="checkpoint missing"):
        PaymentAuditChain(db)
    assert not chain.anchor_path.exists()


def test_legacy_chain_checkpoint_migration_is_explicit(tmp_path):
    db = tmp_path / "legacy_anchor.sqlite"
    chain = PaymentAuditChain(db)
    chain.append(make_event("evt_legacy_anchor"))
    chain.anchor_path.unlink()

    PaymentAuditChain.initialize_legacy_checkpoint(db)

    assert PaymentAuditChain.open_readonly(db).verify().valid


def test_empty_audit_chain_is_initialized_and_verified(tmp_path):
    chain = PaymentAuditChain(tmp_path / "empty.sqlite")

    assert chain.anchor_path.is_file()
    assert chain.verify().valid
    assert chain.verify().records_checked == 0


def test_interrupted_audit_checkpoint_update_is_recovered(tmp_path, monkeypatch):
    db = tmp_path / "audit.sqlite"
    chain = PaymentAuditChain(db)
    original_write_anchor = chain._write_anchor
    writes = 0

    def fail_final_checkpoint(state):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise RuntimeError("simulated checkpoint interruption")
        original_write_anchor(state)

    monkeypatch.setattr(chain, "_write_anchor", fail_final_checkpoint)
    with pytest.raises(PaymentAuditUnavailable):
        chain.append(make_event("evt_interrupted_checkpoint"))

    with pytest.raises(PaymentAuditUnavailable):
        chain.verify()
    recovered = PaymentAuditChain(db)
    assert recovered.verify().valid
    assert recovered.record_count() == 1


def test_concurrent_audit_append_has_unique_ordered_chain(tmp_path):
    chain = PaymentAuditChain(tmp_path / "concurrent.sqlite")
    events = [make_event(f"evt_concurrent_{index:03d}") for index in range(20)]
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(chain.append, events))
    assert results == ["appended"] * 20
    assert chain.record_count() == 20
    assert chain.verify().valid


def test_concurrent_duplicate_audit_append_creates_one_pair(tmp_path):
    chain = PaymentAuditChain(tmp_path / "concurrent_duplicate.sqlite")
    event = make_event("evt_concurrent_duplicate")
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(chain.append, [event] * 20))

    assert results.count("appended") == 1
    assert results.count("duplicate") == 19
    assert chain.record_count() == 1
    assert chain.verify().valid
    with sqlite3.connect(chain.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM payment_events").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM payment_audit_chain").fetchone()[0] == 1


def test_legacy_audit_records_are_preserved_without_backfill(tmp_path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE operation_events (event_id INTEGER, event_type TEXT)")
        conn.execute("CREATE TABLE approval_events (event_id INTEGER, action TEXT)")
        conn.execute("INSERT INTO operation_events VALUES (7, 'finish')")
        conn.execute("INSERT INTO approval_events VALUES (8, 'approval_approved')")

    chain = PaymentAuditChain(db)
    assert chain.verify().valid
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT event_id,event_type FROM operation_events").fetchone() == (7, "finish")
        assert conn.execute("SELECT event_id,action FROM approval_events").fetchone() == (8, "approval_approved")
    assert chain.record_count() == 0
