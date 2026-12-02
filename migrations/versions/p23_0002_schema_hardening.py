"""Harden PostgreSQL schema invariants without rewriting the initial revision."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "p23_0002"
down_revision = "p21_0001"
branch_labels = None
depends_on = None

PROTECTED_TRUNCATE_TABLES = (
    "payment_kill_switch",
    "payment_audit_head",
    "payment_events",
    "payment_audit_chain",
    "payment_audit_outbox",
    "payment_operation_events",
    "approval_events",
)


def upgrade() -> None:
    op.drop_constraint(
        "fk_payment_operations_authorization",
        "payment_operations",
        type_="foreignkey",
    )
    op.create_unique_constraint(
        "uq_authorizations_id_operation",
        "payment_authorizations",
        ["authorization_id", "operation_id"],
    )
    op.create_foreign_key(
        "fk_payment_operations_authorization_operation",
        "payment_operations",
        "payment_authorizations",
        ["authorization_id", "operation_id"],
        ["authorization_id", "operation_id"],
        ondelete="RESTRICT",
    )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_guard_payment_audit_outbox_insert()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.published_at IS NOT NULL
               OR NEW.lease_owner IS NOT NULL
               OR NEW.lease_expires_at IS NOT NULL
               OR NEW.lease_generation <> 0
               OR NEW.attempt_count <> 0
               OR NEW.last_error_code IS NOT NULL THEN
                RAISE EXCEPTION 'new payment audit outbox rows must start pending';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_payment_audit_outbox_initial_pending
        BEFORE INSERT ON payment_audit_outbox
        FOR EACH ROW EXECUTE FUNCTION agentsentinel_guard_payment_audit_outbox_insert()
        """
    )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_guard_payment_audit_head()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            chain_previous_hash TEXT;
            chain_current_hash TEXT;
            chain_event_id TEXT;
            chain_payload TEXT;
            event_payload TEXT;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'payment audit head singleton cannot be deleted';
            END IF;
            IF NEW.head_key IS DISTINCT FROM OLD.head_key
               OR NEW.current_sequence <> OLD.current_sequence + 1 THEN
                RAISE EXCEPTION 'payment audit head must advance by exactly one sequence';
            END IF;
            SELECT previous_record_hash, current_record_hash, event_id, canonical_event
              INTO chain_previous_hash, chain_current_hash, chain_event_id, chain_payload
              FROM payment_audit_chain
             WHERE sequence_number = NEW.current_sequence;
            IF NOT FOUND
               OR chain_previous_hash IS DISTINCT FROM OLD.current_hash
               OR chain_current_hash IS DISTINCT FROM NEW.current_hash THEN
                RAISE EXCEPTION 'payment audit head must match the next chain row';
            END IF;
            SELECT canonical_event INTO event_payload
              FROM payment_events
             WHERE event_id = chain_event_id;
            IF NOT FOUND OR event_payload IS DISTINCT FROM chain_payload THEN
                RAISE EXCEPTION 'payment audit head event and chain rows disagree';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_payment_audit_head_advance
        BEFORE UPDATE OR DELETE ON payment_audit_head
        FOR EACH ROW EXECUTE FUNCTION agentsentinel_guard_payment_audit_head()
        """
    )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_guard_payment_audit_chain_insert()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            head_sequence BIGINT;
            head_hash TEXT;
            chain_count BIGINT;
            chain_tail BIGINT;
            chain_tail_hash TEXT;
            event_payload TEXT;
        BEGIN
            SELECT current_sequence, current_hash
              INTO head_sequence, head_hash
              FROM payment_audit_head
             WHERE head_key = 'payment_audit'
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'payment audit head singleton is missing';
            END IF;
            SELECT count(*), COALESCE(max(sequence_number), 0)
              INTO chain_count, chain_tail
              FROM payment_audit_chain;
            IF chain_count <> head_sequence OR chain_tail <> head_sequence THEN
                RAISE EXCEPTION 'payment audit head and chain are inconsistent';
            END IF;
            IF head_sequence > 0 THEN
                SELECT current_record_hash INTO chain_tail_hash
                  FROM payment_audit_chain
                 WHERE sequence_number = head_sequence;
                IF chain_tail_hash IS DISTINCT FROM head_hash THEN
                    RAISE EXCEPTION 'payment audit head hash does not match the chain tail';
                END IF;
            ELSIF head_hash <> repeat('0', 64) THEN
                RAISE EXCEPTION 'empty payment audit chain has a nonzero head';
            END IF;
            IF NEW.sequence_number <> head_sequence + 1
               OR NEW.previous_record_hash IS DISTINCT FROM head_hash THEN
                RAISE EXCEPTION 'payment audit chain insert must extend the locked head';
            END IF;
            SELECT canonical_event INTO event_payload
              FROM payment_events
             WHERE event_id = NEW.event_id;
            IF NOT FOUND OR event_payload IS DISTINCT FROM NEW.canonical_event THEN
                RAISE EXCEPTION 'payment audit event and chain payloads disagree';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_payment_audit_chain_next_row
        BEFORE INSERT ON payment_audit_chain
        FOR EACH ROW EXECUTE FUNCTION agentsentinel_guard_payment_audit_chain_insert()
        """
    )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_check_payment_audit_pair()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            head_sequence BIGINT;
            head_hash TEXT;
            chain_count BIGINT;
            chain_tail BIGINT;
            chain_tail_hash TEXT;
            event_count BIGINT;
        BEGIN
            SELECT current_sequence, current_hash
              INTO head_sequence, head_hash
              FROM payment_audit_head
             WHERE head_key = 'payment_audit';
            IF NOT FOUND THEN
                RAISE EXCEPTION 'payment audit head singleton is missing';
            END IF;
            SELECT count(*), COALESCE(max(sequence_number), 0),
                   COALESCE(max(current_record_hash) FILTER (
                       WHERE sequence_number = head_sequence
                   ), repeat('0', 64))
              INTO chain_count, chain_tail, chain_tail_hash
              FROM payment_audit_chain;
            SELECT count(*) INTO event_count FROM payment_events;
            IF chain_count <> head_sequence
               OR chain_tail <> head_sequence
               OR chain_tail_hash IS DISTINCT FROM head_hash
               OR event_count <> chain_count THEN
                RAISE EXCEPTION 'payment audit head, events, and chain are inconsistent';
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_payment_events_audit_pair
        AFTER INSERT ON payment_events
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION agentsentinel_check_payment_audit_pair()
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_payment_audit_chain_head_pair
        AFTER INSERT ON payment_audit_chain
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION agentsentinel_check_payment_audit_pair()
        """
    )

    op.execute(
        """
        CREATE FUNCTION agentsentinel_reject_protected_truncate()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'TRUNCATE is prohibited for protected AgentSentinel tables';
        END;
        $$
        """
    )
    for table_name in PROTECTED_TRUNCATE_TABLES:
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_no_truncate
            BEFORE TRUNCATE ON {table_name}
            FOR EACH STATEMENT
            EXECUTE FUNCTION agentsentinel_reject_protected_truncate()
            """
        )

    for table_name in ("payment_operation_events", "approval_events"):
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_append_only
            BEFORE UPDATE OR DELETE ON {table_name}
            FOR EACH ROW EXECUTE FUNCTION agentsentinel_reject_audit_mutation()
            """
        )

    op.create_table(
        "agentsentinel_schema_contract",
        sa.Column("contract_key", sa.Text(), primary_key=True),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("initialized", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint(
            "contract_key = 'catalog'",
            name="ck_agentsentinel_schema_contract_singleton",
        ),
        sa.CheckConstraint(
            "(initialized AND fingerprint ~ '^[0-9a-f]{64}$') OR "
            "(NOT initialized AND fingerprint = repeat('0', 64))",
            name="ck_agentsentinel_schema_contract_fingerprint",
        ),
    )
    op.bulk_insert(
        sa.table(
            "agentsentinel_schema_contract",
            sa.column("contract_key", sa.Text()),
            sa.column("revision", sa.Text()),
            sa.column("fingerprint", sa.String(64)),
            sa.column("initialized", sa.Boolean()),
        ),
        [
            {
                "contract_key": "catalog",
                "revision": revision,
                "fingerprint": "0" * 64,
                "initialized": False,
            }
        ],
    )


def downgrade() -> None:
    raise RuntimeError(
        "Destructive downgrade is unsupported; take a reviewed backup and forward-repair instead."
    )
