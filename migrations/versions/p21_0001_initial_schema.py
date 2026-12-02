"""Create the initial AgentSentinel PostgreSQL persistence schema."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "p21_0001"
down_revision = None
branch_labels = None
depends_on = None

ZERO_HASH = "0" * 64
PROVIDER_MODES = "'MOCK','SANDBOX','LIVE'"
OPERATION_STATES = "'RESERVED','CLAIMED','COMPLETED','REJECTED','REVIEW_REQUIRED','UNCERTAIN'"
DISPATCH_STATES = "'NOT_DISPATCHED','MAY_HAVE_DISPATCHED'"


def _money_constraints(prefix: str) -> tuple[sa.CheckConstraint, sa.CheckConstraint]:
    return (
        sa.CheckConstraint(
            "currency IN ('USD','EUR','JPY')",
            name=f"ck_{prefix}_currency",
        ),
        sa.CheckConstraint(
            "amount_minor > 0 AND "
            "((currency IN ('USD','EUR') AND amount_minor <= 99999999900) OR "
            "(currency = 'JPY' AND amount_minor <= 999999999))",
            name=f"ck_{prefix}_amount_minor",
        ),
    )


def _json_money_check_sql(
    document: str,
    *,
    required: bool = False,
    row_amount: str | None = None,
    row_currency: str | None = None,
) -> str:
    amount = f"({document} ->> 'amount_minor')::numeric"
    currency = f"({document} ->> 'currency')"
    valid_money = (
        f"jsonb_typeof({document}) = 'object' "
        f"AND ({document} -> 'amount_minor') IS NOT NULL "
        f"AND ({document} -> 'amount_minor') <> 'null'::jsonb "
        f"AND jsonb_typeof({document} -> 'amount_minor') = 'number' "
        f"AND ({document} ->> 'amount_minor') ~ '^[1-9][0-9]*$' "
        f"AND {currency} IN ('USD','EUR','JPY') "
        f"AND (({currency} IN ('USD','EUR') AND {amount} <= 99999999900) "
        f"OR ({currency} = 'JPY' AND {amount} <= 999999999)) "
        f"AND (({document} -> 'amount') IS NULL OR "
        f"({document} -> 'amount') = 'null'::jsonb) "
        f"AND (({document} -> 'amount_text') IS NULL OR "
        f"({document} -> 'amount_text') = 'null'::jsonb)"
    )
    if row_amount is not None:
        valid_money += f" AND {amount} = {row_amount}"
    if row_currency is not None:
        valid_money += f" AND {currency} = {row_currency}"

    if required:
        return f"COALESCE(({valid_money}), FALSE)"

    no_money = " AND ".join(
        f"(({document} -> '{key}') IS NULL OR "
        f"({document} -> '{key}') = 'null'::jsonb)"
        for key in ("amount_minor", "currency", "amount", "amount_text")
    )
    return f"(({no_money}) OR COALESCE(({valid_money}), FALSE))"


def _safe_code_check(column: str, name: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"{column} IS NULL OR (length({column}) BETWEEN 1 AND 64 "
        f"AND {column} ~ '^[A-Z][A-Z0-9_]*$')",
        name=name,
    )


def _canonical_event_check(name: str, column: str = "canonical_event") -> sa.CheckConstraint:
    document = f"{column}::jsonb"
    return sa.CheckConstraint(
        f"jsonb_typeof({document}) = 'object' "
        f"AND {document} ->> 'event_id' = event_id "
        f"AND {_json_money_check_sql(document)}",
        name=name,
    )


def upgrade() -> None:
    op.create_table(
        "payment_approvals",
        sa.Column("approval_id", sa.Text(), primary_key=True),
        sa.Column("operation_id", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=False),
        sa.Column("intent_id", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("provider_mode", sa.Text(), nullable=False),
        sa.Column("merchant_id", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("target_order_id", sa.Text()),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("intent_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "reason_codes",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("decision_reason", sa.Text()),
        sa.UniqueConstraint("operation_id", name="uq_payment_approvals_operation_id"),
        sa.CheckConstraint(
            "provider_mode IN ('MOCK','SANDBOX','LIVE')",
            name="ck_payment_approvals_provider_mode",
        ),
        sa.CheckConstraint(
            "action IN ('create_order','capture_order') AND "
            "((action = 'create_order' AND target_order_id IS NULL) OR "
            "(action = 'capture_order' AND target_order_id IS NOT NULL))",
            name="ck_payment_approvals_action_target",
        ),
        sa.CheckConstraint(
            "request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_payment_approvals_fingerprint",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(intent_snapshot) = 'object'",
            name="ck_payment_approvals_intent_snapshot",
        ),
        sa.CheckConstraint(
            _json_money_check_sql(
                "intent_snapshot -> 'money'",
                required=True,
                row_amount="amount_minor",
                row_currency="currency",
            ),
            name="ck_payment_approvals_snapshot_money",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','EXPIRED')",
            name="ck_payment_approvals_status",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(reason_codes) = 'array'",
            name="ck_payment_approvals_reason_codes",
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name="ck_payment_approvals_expiry",
        ),
        *_money_constraints("payment_approvals"),
    )

    op.create_table(
        "payment_authorizations",
        sa.Column("authorization_id", sa.Text(), primary_key=True),
        sa.Column("issuer_id", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.Column("intent_id", sa.Text(), nullable=False),
        sa.Column("operation_id", sa.Text(), nullable=False),
        sa.Column("merchant_id", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("provider_mode", sa.Text(), nullable=False),
        sa.Column("target_order_id", sa.Text()),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("record_origin", sa.Text(), nullable=False),
        sa.Column("approval_id", sa.Text()),
        sa.Column(
            "approval_reason_codes",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"],
            ["payment_approvals.approval_id"],
            name="fk_authorizations_approval",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "principal_id",
            "scope_id",
            "intent_id",
            "operation_id",
            name="uq_authorizations_logical_identity",
        ),
        sa.UniqueConstraint("operation_id", name="uq_authorizations_operation_id"),
        sa.CheckConstraint(
            "provider_mode IN ('MOCK','SANDBOX','LIVE')",
            name="ck_authorizations_provider_mode",
        ),
        sa.CheckConstraint(
            "action IN ('create_order','capture_order') AND "
            "((action = 'create_order' AND target_order_id IS NULL) OR "
            "(action = 'capture_order' AND target_order_id IS NOT NULL))",
            name="ck_authorizations_action_target",
        ),
        sa.CheckConstraint(
            "record_origin = 'application_issued'",
            name="ck_authorizations_record_origin",
        ),
        sa.CheckConstraint(
            "expires_at > issued_at",
            name="ck_authorizations_expiry",
        ),
        sa.CheckConstraint(
            "(status = 'issued' AND closed_at IS NULL) OR "
            "(status IN ('revoked','consumed','expired') AND closed_at IS NOT NULL)",
            name="ck_authorizations_status_closed_at",
        ),
        sa.CheckConstraint(
            "closed_at IS NULL OR closed_at >= issued_at",
            name="ck_authorizations_closed_at_order",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(approval_reason_codes) = 'array'",
            name="ck_authorizations_approval_reasons",
        ),
        *_money_constraints("authorizations"),
    )

    op.create_table(
        "payment_operations",
        sa.Column("operation_id", sa.Text(), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("provider_mode", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.Column("intent_id", sa.Text(), nullable=False),
        sa.Column("merchant_id", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target_order_id", sa.Text()),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "dispatch_state",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'NOT_DISPATCHED'"),
        ),
        sa.Column("result_json", postgresql.JSONB()),
        sa.Column("authorization_id", sa.Text()),
        sa.Column("attempt_id", sa.Text()),
        sa.Column("attempt_provider_mode", sa.Text()),
        sa.Column("idempotency_key", sa.Text()),
        sa.Column("provider_order_id", sa.Text()),
        sa.Column("provider_capture_id", sa.Text()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["authorization_id"],
            ["payment_authorizations.authorization_id"],
            name="fk_payment_operations_authorization",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "authorization_id",
            name="uq_payment_operations_authorization_id",
        ),
        sa.CheckConstraint(
            "fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_payment_operations_fingerprint",
        ),
        sa.CheckConstraint(
            "provider_mode IN ('MOCK','SANDBOX','LIVE')",
            name="ck_payment_operations_provider_mode",
        ),
        sa.CheckConstraint(
            "attempt_provider_mode IS NULL OR attempt_provider_mode IN ('MOCK','SANDBOX','LIVE')",
            name="ck_payment_operations_attempt_provider_mode",
        ),
        sa.CheckConstraint(
            f"state IN ({OPERATION_STATES})",
            name="ck_payment_operations_state",
        ),
        sa.CheckConstraint(
            f"dispatch_state IN ({DISPATCH_STATES})",
            name="ck_payment_operations_dispatch_state",
        ),
        sa.CheckConstraint(
            "state <> 'RESERVED' OR dispatch_state = 'NOT_DISPATCHED'",
            name="ck_payment_operations_reserved_dispatch",
        ),
        sa.CheckConstraint(
            "state <> 'REVIEW_REQUIRED' OR dispatch_state = 'NOT_DISPATCHED'",
            name="ck_payment_operations_review_dispatch",
        ),
        sa.CheckConstraint(
            "state NOT IN ('COMPLETED','UNCERTAIN') OR dispatch_state = 'MAY_HAVE_DISPATCHED'",
            name="ck_payment_operations_terminal_dispatch",
        ),
        sa.CheckConstraint(
            "action IN ('create_order','capture_order') AND "
            "((action = 'create_order' AND target_order_id IS NULL) OR "
            "(action = 'capture_order' AND target_order_id IS NOT NULL))",
            name="ck_payment_operations_action_target",
        ),
        sa.CheckConstraint(
            "result_json IS NULL OR jsonb_typeof(result_json) = 'object'",
            name="ck_payment_operations_result_json",
        ),
        sa.CheckConstraint(
            "state <> 'CLAIMED' OR "
            "(authorization_id IS NOT NULL AND attempt_id IS NOT NULL "
            "AND attempt_provider_mode = provider_mode AND idempotency_key IS NOT NULL)",
            name="ck_payment_operations_claimed_identity",
        ),
        sa.CheckConstraint(
            "dispatch_state <> 'MAY_HAVE_DISPATCHED' OR "
            "(authorization_id IS NOT NULL AND attempt_id IS NOT NULL "
            "AND attempt_provider_mode = provider_mode AND idempotency_key IS NOT NULL)",
            name="ck_payment_operations_dispatch_identity",
        ),
        *_money_constraints("payment_operations"),
    )

    op.create_table(
        "payment_operation_events",
        sa.Column("event_id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("operation_id", sa.Text(), nullable=False),
        sa.Column("from_state", sa.Text()),
        sa.Column("to_state", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider_mode", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=False, server_default=sa.text("'application'")),
        sa.Column("reason_code", sa.Text()),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["payment_operations.operation_id"],
            name="fk_payment_operation_events_operation",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            f"from_state IS NULL OR from_state IN ({OPERATION_STATES})",
            name="ck_payment_operation_events_from_state",
        ),
        sa.CheckConstraint(
            f"to_state IN ({OPERATION_STATES})",
            name="ck_payment_operation_events_to_state",
        ),
        sa.CheckConstraint(
            "event_type IN ('reserve','claim','dispatch_intent','finish','recovery','verified_reconciliation')",
            name="ck_payment_operation_events_type",
        ),
        sa.CheckConstraint(
            "provider_mode IN ('MOCK','SANDBOX','LIVE')",
            name="ck_payment_operation_events_provider_mode",
        ),
        _safe_code_check("reason_code", "ck_payment_operation_events_reason_code"),
    )

    op.create_table(
        "payment_operation_attempts",
        sa.Column("operation_id", sa.Text(), primary_key=True),
        sa.Column("trace_id", sa.Text(), primary_key=True),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.CheckConstraint("count > 0", name="ck_payment_operation_attempts_count"),
    )

    op.create_table(
        "payment_api_idempotency",
        sa.Column("key_digest", sa.String(64), primary_key=True),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("operation_id", sa.Text(), nullable=False),
        sa.Column("intent_id", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=False),
        sa.Column("canonical_request_json", postgresql.JSONB(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True)),
        sa.Column("gateway_fingerprint", sa.String(64)),
        sa.Column("provider_mode", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("response_json", postgresql.JSONB()),
        sa.Column("lease_owner", sa.Text()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("operation_id", name="uq_payment_api_idempotency_operation"),
        sa.UniqueConstraint("intent_id", name="uq_payment_api_idempotency_intent"),
        sa.CheckConstraint(
            "key_digest ~ '^[0-9a-f]{64}$' AND request_fingerprint ~ '^[0-9a-f]{64}$' "
            "AND (gateway_fingerprint IS NULL OR gateway_fingerprint ~ '^[0-9a-f]{64}$')",
            name="ck_payment_api_idempotency_fingerprints",
        ),
        sa.CheckConstraint(
            "provider_mode IN ('MOCK','SANDBOX','LIVE')",
            name="ck_payment_api_idempotency_provider_mode",
        ),
        sa.CheckConstraint(
            "state IN ('IN_PROGRESS','COMPLETED','REJECTED','REVIEW_REQUIRED','UNCERTAIN','SERVICE_FAILURE')",
            name="ck_payment_api_idempotency_state",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(canonical_request_json) = 'object' AND "
            "(response_json IS NULL OR jsonb_typeof(response_json) = 'object')",
            name="ck_payment_api_idempotency_json",
        ),
        sa.CheckConstraint(
            _json_money_check_sql("canonical_request_json", required=True),
            name="ck_payment_api_idempotency_canonical_money",
        ),
        sa.CheckConstraint(
            "(lease_owner IS NULL) = (lease_expires_at IS NULL)",
            name="ck_payment_api_idempotency_lease_pair",
        ),
        sa.CheckConstraint(
            "(state = 'IN_PROGRESS' AND completed_at IS NULL AND response_json IS NULL "
            "AND lease_owner IS NOT NULL) OR "
            "(state <> 'IN_PROGRESS' AND completed_at IS NOT NULL AND response_json IS NOT NULL "
            "AND lease_owner IS NULL)",
            name="ck_payment_api_idempotency_lifecycle",
        ),
    )

    op.create_table(
        "payment_kill_switch",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "transition_version",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("reason_code", sa.Text(), nullable=False),
        sa.CheckConstraint("key = 'payment_kill_switch'", name="ck_payment_kill_switch_singleton"),
        sa.CheckConstraint("transition_version >= 0", name="ck_payment_kill_switch_version"),
        _safe_code_check("reason_code", "ck_payment_kill_switch_reason_code"),
    )
    op.bulk_insert(
        sa.table(
            "payment_kill_switch",
            sa.column("key", sa.Text()),
            sa.column("enabled", sa.Boolean()),
            sa.column("transition_version", sa.BigInteger()),
            sa.column("reason_code", sa.Text()),
        ),
        [
            {
                "key": "payment_kill_switch",
                "enabled": False,
                "transition_version": 0,
                "reason_code": "KILL_SWITCH_DISABLED",
            }
        ],
    )
    op.execute(
        """
        CREATE FUNCTION agentsentinel_guard_payment_kill_switch()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'payment kill-switch singleton cannot be deleted';
            END IF;
            IF (
                NEW.enabled IS DISTINCT FROM OLD.enabled
                AND NEW.transition_version <> OLD.transition_version + 1
            ) OR (
                NEW.enabled IS NOT DISTINCT FROM OLD.enabled
                AND NEW.transition_version <> OLD.transition_version
            ) THEN
                RAISE EXCEPTION 'payment kill-switch version must advance exactly once per state change';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER trg_payment_kill_switch_guard "
        "BEFORE UPDATE OR DELETE ON payment_kill_switch "
        "FOR EACH ROW EXECUTE FUNCTION agentsentinel_guard_payment_kill_switch()"
    )

    op.create_table(
        "sandbox_reconciliation_evidence",
        sa.Column("operation_id", sa.Text(), primary_key=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("provider_mode", sa.Text(), nullable=False),
        sa.Column("merchant_id", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("provider_order_id", sa.Text(), nullable=False),
        sa.Column("order_status", sa.Text()),
        sa.Column("provider_capture_id", sa.Text()),
        sa.Column("capture_status", sa.Text()),
        sa.Column("reconciliation_status", sa.Text(), nullable=False),
        sa.Column("error_code", sa.Text()),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "source = 'manual_sandbox_spike'",
            name="ck_sandbox_evidence_source",
        ),
        sa.CheckConstraint(
            "provider_mode = 'SANDBOX'",
            name="ck_sandbox_evidence_provider_mode",
        ),
        sa.CheckConstraint(
            "currency = 'USD' AND amount_minor BETWEEN 1 AND 1000",
            name="ck_sandbox_evidence_money",
        ),
        sa.CheckConstraint(
            "order_status IS NULL OR order_status IN "
            "('CREATED','SAVED','APPROVED','VOIDED','COMPLETED','PAYER_ACTION_REQUIRED')",
            name="ck_sandbox_evidence_order_status",
        ),
        sa.CheckConstraint(
            "capture_status IS NULL OR capture_status IN "
            "('COMPLETED','PENDING','DECLINED','PARTIALLY_REFUNDED','REFUNDED')",
            name="ck_sandbox_evidence_capture_status",
        ),
        sa.CheckConstraint(
            "reconciliation_status IN ('PENDING','COMPLETED','FAILED','RECONCILIATION_ERROR')",
            name="ck_sandbox_evidence_status",
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN "
            "('PROVIDER_UNAVAILABLE','PROVIDER_RESPONSE_INVALID','BINDING_MISMATCH')",
            name="ck_sandbox_evidence_error_code",
        ),
    )

    op.create_table(
        "payment_events",
        sa.Column("event_id", sa.Text(), primary_key=True),
        sa.Column("canonical_event", sa.Text(), nullable=False),
        sa.Column(
            "inserted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        _canonical_event_check("ck_payment_events_canonical_event"),
    )

    op.create_table(
        "payment_audit_chain",
        sa.Column("sequence_number", sa.BigInteger(), primary_key=True),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("previous_record_hash", sa.String(64), nullable=False),
        sa.Column("canonical_event", sa.Text(), nullable=False),
        sa.Column("event_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=False),
        sa.Column("record_id", sa.Text(), nullable=False),
        sa.Column("current_record_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("event_id", name="uq_payment_audit_chain_event_id"),
        sa.UniqueConstraint("current_record_hash", name="uq_payment_audit_chain_current_hash"),
        sa.CheckConstraint("sequence_number > 0", name="ck_payment_audit_chain_sequence"),
        sa.CheckConstraint(
            "previous_record_hash ~ '^[0-9a-f]{64}$' AND current_record_hash ~ '^[0-9a-f]{64}$'",
            name="ck_payment_audit_chain_hashes",
        ),
        _canonical_event_check("ck_payment_audit_chain_canonical_event"),
    )

    op.create_table(
        "payment_audit_head",
        sa.Column("head_key", sa.Text(), primary_key=True),
        sa.Column("current_sequence", sa.BigInteger(), nullable=False),
        sa.Column("current_hash", sa.String(64), nullable=False),
        sa.CheckConstraint("head_key = 'payment_audit'", name="ck_payment_audit_head_singleton"),
        sa.CheckConstraint("current_sequence >= 0", name="ck_payment_audit_head_sequence"),
        sa.CheckConstraint(
            "current_hash ~ '^[0-9a-f]{64}$'",
            name="ck_payment_audit_head_hash",
        ),
    )
    op.bulk_insert(
        sa.table(
            "payment_audit_head",
            sa.column("head_key", sa.Text()),
            sa.column("current_sequence", sa.BigInteger()),
            sa.column("current_hash", sa.String(64)),
        ),
        [{"head_key": "payment_audit", "current_sequence": 0, "current_hash": ZERO_HASH}],
    )
    op.execute(
        """
        CREATE FUNCTION agentsentinel_reject_audit_head_delete()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'payment audit head singleton cannot be deleted';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER trg_payment_audit_head_no_delete "
        "BEFORE DELETE ON payment_audit_head "
        "FOR EACH ROW EXECUTE FUNCTION agentsentinel_reject_audit_head_delete()"
    )

    op.create_table(
        "payment_audit_outbox",
        sa.Column("event_id", sa.Text(), primary_key=True),
        sa.Column("dedupe_key", sa.String(256), nullable=False),
        sa.Column("aggregate_type", sa.Text(), nullable=False),
        sa.Column("aggregate_id", sa.Text(), nullable=False),
        sa.Column("transition_version", sa.BigInteger(), nullable=False),
        sa.Column("event_ordinal", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(96), nullable=False),
        sa.Column("canonical_event", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("lease_owner", sa.String(128)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column(
            "lease_generation",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error_code", sa.String(64)),
        sa.UniqueConstraint("dedupe_key", name="uq_payment_audit_outbox_dedupe_key"),
        sa.CheckConstraint(
            "length(dedupe_key) BETWEEN 1 AND 256",
            name="ck_payment_audit_outbox_dedupe_key",
        ),
        sa.CheckConstraint(
            "aggregate_type IN ('payment_operation','approval','authorization','kill_switch','reconciliation')",
            name="ck_payment_audit_outbox_aggregate_type",
        ),
        sa.CheckConstraint(
            "transition_version >= 0 AND event_ordinal >= 0",
            name="ck_payment_audit_outbox_transition_identity",
        ),
        sa.CheckConstraint(
            "(lease_owner IS NULL) = (lease_expires_at IS NULL)",
            name="ck_payment_audit_outbox_lease_pair",
        ),
        sa.CheckConstraint(
            "lease_generation >= 0 AND attempt_count >= 0",
            name="ck_payment_audit_outbox_counters",
        ),
        _safe_code_check("last_error_code", "ck_payment_audit_outbox_last_error"),
        _canonical_event_check("ck_payment_audit_outbox_canonical_event"),
    )

    op.create_table(
        "approval_events",
        sa.Column("event_id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("approval_id", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.Text()),
        sa.Column("event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("details", sa.Text()),
        sa.CheckConstraint(
            "action IN ('approval_created','approval_approved','approval_rejected','approval_expired',"
            "'kill_switch_enabled','kill_switch_disabled')",
            name="ck_approval_events_action",
        ),
        _safe_code_check("reason_code", "ck_approval_events_reason_code"),
    )

    op.create_table(
        "evaluator_executions",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("scenario", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("evidence_json", postgresql.JSONB()),
        sa.CheckConstraint(
            "evidence_json IS NULL OR jsonb_typeof(evidence_json) = 'object'",
            name="ck_evaluator_executions_evidence_json",
        ),
    )

    op.create_table(
        "evaluator_audit_events",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Text(), nullable=False, unique=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("detail_json", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["evaluator_executions.request_id"],
            name="fk_evaluator_audit_events_execution",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("ordinal >= 0", name="ck_evaluator_audit_events_ordinal"),
        sa.CheckConstraint(
            "jsonb_typeof(detail_json) = 'object'",
            name="ck_evaluator_audit_events_detail_json",
        ),
    )

    op.create_index(
        "ix_payment_operations_recovery",
        "payment_operations",
        ["state", "dispatch_state", "updated_at"],
    )
    op.create_index(
        "ix_payment_operations_intent_lookup",
        "payment_operations",
        ["principal_id", "scope_id", "intent_id"],
    )
    op.create_index(
        "ix_payment_operations_provider_state",
        "payment_operations",
        ["provider_mode", "state"],
    )
    op.create_index(
        "ix_payment_authorizations_status_expiry",
        "payment_authorizations",
        ["status", "expires_at"],
    )
    op.create_index(
        "ix_payment_approvals_status_expiry",
        "payment_approvals",
        ["status", "expires_at"],
    )
    op.create_index(
        "ix_payment_approvals_intent",
        "payment_approvals",
        ["intent_id"],
    )
    op.create_index(
        "ix_payment_operation_events_operation_event",
        "payment_operation_events",
        ["operation_id", "event_id"],
    )
    op.create_index(
        "ix_payment_operation_events_occurred_operation",
        "payment_operation_events",
        ["occurred_at", "operation_id"],
    )
    op.create_index(
        "ix_payment_operation_attempts_trace",
        "payment_operation_attempts",
        ["trace_id"],
    )
    op.create_index(
        "ix_payment_api_idempotency_state_lease",
        "payment_api_idempotency",
        ["state", "lease_expires_at"],
    )
    op.create_index(
        "ix_approval_events_approval_event",
        "approval_events",
        ["approval_id", "event_id"],
    )
    op.create_index(
        "ix_sandbox_evidence_status_attempted",
        "sandbox_reconciliation_evidence",
        ["reconciliation_status", "attempted_at"],
    )
    op.create_index(
        "ix_payment_audit_outbox_pending",
        "payment_audit_outbox",
        ["created_at", "event_id"],
        postgresql_where=sa.text("published_at IS NULL AND lease_owner IS NULL"),
    )
    op.create_index(
        "ix_payment_audit_outbox_expired_lease",
        "payment_audit_outbox",
        ["lease_expires_at", "created_at", "event_id"],
        postgresql_where=sa.text("published_at IS NULL AND lease_owner IS NOT NULL"),
    )
    op.create_index(
        "ix_evaluator_audit_events_occurred",
        "evaluator_audit_events",
        ["occurred_at"],
    )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_reject_audit_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'payment audit records are append-only';
        END;
        $$
        """
    )
    for table_name in ("payment_events", "payment_audit_chain"):
        op.execute(
            f"CREATE TRIGGER trg_{table_name}_append_only "
            f"BEFORE UPDATE OR DELETE ON {table_name} "
            "FOR EACH ROW EXECUTE FUNCTION agentsentinel_reject_audit_mutation()"
        )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_guard_payment_audit_outbox()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'payment audit outbox rows cannot be deleted';
            END IF;
            IF ROW(
                NEW.event_id, NEW.dedupe_key, NEW.aggregate_type, NEW.aggregate_id,
                NEW.transition_version, NEW.event_ordinal, NEW.event_type,
                NEW.canonical_event, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.event_id, OLD.dedupe_key, OLD.aggregate_type, OLD.aggregate_id,
                OLD.transition_version, OLD.event_ordinal, OLD.event_type,
                OLD.canonical_event, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'payment audit outbox intent is immutable';
            END IF;
            IF NEW.published_at IS DISTINCT FROM OLD.published_at
               AND NEW.published_at IS NOT NULL THEN
                IF OLD.published_at IS NOT NULL
                   OR OLD.lease_owner IS NULL
                   OR OLD.lease_expires_at IS NULL
                   OR OLD.lease_expires_at <= statement_timestamp()
                   OR NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
                   OR NEW.lease_generation <> OLD.lease_generation THEN
                    RAISE EXCEPTION 'payment audit outbox acknowledgement requires the live claim';
                END IF;
            ELSIF OLD.published_at IS NOT NULL
                  AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
                RAISE EXCEPTION 'published payment audit outbox rows cannot be unpublished';
            END IF;

            IF NEW.lease_generation = OLD.lease_generation + 1 THEN
                IF OLD.published_at IS NOT NULL
                   OR NEW.lease_owner IS NULL
                   OR NEW.lease_expires_at IS NULL
                   OR NEW.lease_expires_at <= statement_timestamp()
                   OR NEW.attempt_count <> OLD.attempt_count + 1
                   OR (OLD.lease_owner IS NOT NULL
                       AND OLD.lease_expires_at > statement_timestamp()) THEN
                    RAISE EXCEPTION 'payment audit outbox claim is invalid or overlaps a live lease';
                END IF;
            ELSIF NEW.lease_generation = OLD.lease_generation THEN
                IF NEW.attempt_count <> OLD.attempt_count THEN
                    RAISE EXCEPTION 'payment audit outbox attempts advance with a new lease generation';
                END IF;
                IF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
                   OR NEW.lease_expires_at IS DISTINCT FROM OLD.lease_expires_at THEN
                    IF NOT (
                        NEW.lease_owner IS NULL
                        AND NEW.lease_expires_at IS NULL
                        AND OLD.lease_expires_at IS NOT NULL
                        AND OLD.lease_expires_at <= statement_timestamp()
                    ) THEN
                        RAISE EXCEPTION 'payment audit outbox lease changes require a new generation';
                    END IF;
                END IF;
            ELSE
                RAISE EXCEPTION 'payment audit outbox lease generation must advance by one';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_payment_audit_outbox_immutable
        BEFORE UPDATE OR DELETE ON payment_audit_outbox
        FOR EACH ROW EXECUTE FUNCTION agentsentinel_guard_payment_audit_outbox()
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "Destructive downgrade is unsupported; take a reviewed backup and forward-repair instead."
    )