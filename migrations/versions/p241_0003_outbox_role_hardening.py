"""Fence audit-outbox claims and restrict delivery mutations to database functions."""

from __future__ import annotations

import os
import re

from alembic import context, op
import sqlalchemy as sa

revision = "p241_0003"
down_revision = "p23_0002"
branch_labels = None
depends_on = None

ROLE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def _runtime_role() -> str:
    role = context.config.attributes.get("runtime_role") or os.environ.get(
        "AGENTSENTINEL_POSTGRES_RUNTIME_ROLE"
    )
    if not isinstance(role, str) or not ROLE_PATTERN.fullmatch(role):
        raise RuntimeError(
            "Set AGENTSENTINEL_POSTGRES_RUNTIME_ROLE to the dedicated no-login runtime group role."
        )
    return role


def upgrade() -> None:
    connection = op.get_bind()
    schema = connection.scalar(sa.text("SELECT current_schema()"))
    if not isinstance(schema, str) or not schema:
        raise RuntimeError("Could not determine the PostgreSQL migration schema.")

    preparer = connection.dialect.identifier_preparer
    quoted_schema = preparer.quote(schema)
    runtime_role = _runtime_role()
    quoted_runtime_role = preparer.quote(runtime_role)

    op.execute(
        f"""
        CREATE FUNCTION {quoted_schema}.claim_payment_audit_outbox(
            p_lease_owner text,
            p_lease_seconds integer,
            p_batch_size integer
        )
        RETURNS TABLE (
            event_id text,
            dedupe_key character varying,
            aggregate_type text,
            aggregate_id text,
            transition_version bigint,
            event_ordinal integer,
            event_type character varying,
            canonical_event text,
            created_at timestamp with time zone,
            lease_owner character varying,
            lease_expires_at timestamp with time zone,
            lease_generation bigint,
            attempt_count integer,
            last_error_code character varying
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $function$
        BEGIN
            IF p_lease_owner IS NULL
               OR pg_catalog.length(p_lease_owner) NOT BETWEEN 1 AND 128
               OR p_lease_seconds IS NULL
               OR p_lease_seconds NOT BETWEEN 1 AND 900
               OR p_batch_size IS NULL
               OR p_batch_size NOT BETWEEN 1 AND 100 THEN
                RAISE EXCEPTION 'invalid payment audit outbox claim parameters';
            END IF;

            RETURN QUERY
            WITH candidates AS MATERIALIZED (
                SELECT outbox.event_id AS candidate_event_id
                FROM {quoted_schema}.payment_audit_outbox AS outbox
                WHERE outbox.published_at IS NULL
                  AND (
                      outbox.lease_owner IS NULL
                      OR outbox.lease_expires_at <= pg_catalog.clock_timestamp()
                  )
                ORDER BY outbox.created_at, outbox.event_id
                LIMIT p_batch_size
                FOR UPDATE OF outbox SKIP LOCKED
            ),
            claimed AS (
                UPDATE {quoted_schema}.payment_audit_outbox AS outbox
                SET lease_owner = p_lease_owner,
                    lease_expires_at = pg_catalog.clock_timestamp()
                        + pg_catalog.make_interval(secs => p_lease_seconds),
                    lease_generation = outbox.lease_generation + 1,
                    attempt_count = outbox.attempt_count + 1
                FROM candidates
                WHERE outbox.event_id = candidates.candidate_event_id
                RETURNING outbox.event_id AS claimed_event_id,
                          outbox.dedupe_key AS claimed_dedupe_key,
                          outbox.aggregate_type AS claimed_aggregate_type,
                          outbox.aggregate_id AS claimed_aggregate_id,
                          outbox.transition_version AS claimed_transition_version,
                          outbox.event_ordinal AS claimed_event_ordinal,
                          outbox.event_type AS claimed_event_type,
                          outbox.canonical_event AS claimed_canonical_event,
                          outbox.created_at AS claimed_created_at,
                          outbox.lease_owner AS claimed_lease_owner,
                          outbox.lease_expires_at AS claimed_lease_expires_at,
                          outbox.lease_generation AS claimed_lease_generation,
                          outbox.attempt_count AS claimed_attempt_count,
                          outbox.last_error_code AS claimed_last_error_code
            )
            SELECT claimed.claimed_event_id,
                   claimed.claimed_dedupe_key,
                   claimed.claimed_aggregate_type,
                   claimed.claimed_aggregate_id,
                   claimed.claimed_transition_version,
                   claimed.claimed_event_ordinal,
                   claimed.claimed_event_type,
                   claimed.claimed_canonical_event,
                   claimed.claimed_created_at,
                   claimed.claimed_lease_owner,
                   claimed.claimed_lease_expires_at,
                   claimed.claimed_lease_generation,
                   claimed.claimed_attempt_count,
                   claimed.claimed_last_error_code
            FROM claimed
            ORDER BY claimed.claimed_created_at, claimed.claimed_event_id;
        END;
        $function$
        """
    )
    op.execute(
        f"""
        CREATE FUNCTION {quoted_schema}.acknowledge_payment_audit_outbox(
            p_event_id text,
            p_lease_owner text,
            p_lease_generation bigint
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $function$
        DECLARE
            acknowledged boolean;
        BEGIN
            IF p_event_id IS NULL
               OR p_lease_owner IS NULL
               OR p_lease_generation IS NULL THEN
                RETURN FALSE;
            END IF;

            UPDATE {quoted_schema}.payment_audit_outbox AS outbox
            SET published_at = pg_catalog.clock_timestamp()
            WHERE outbox.event_id = p_event_id
              AND outbox.lease_owner = p_lease_owner
              AND outbox.lease_generation = p_lease_generation
              AND outbox.published_at IS NULL
              AND outbox.lease_expires_at > pg_catalog.clock_timestamp()
            RETURNING TRUE INTO acknowledged;

            RETURN COALESCE(acknowledged, FALSE);
        END;
        $function$
        """
    )
    op.execute(
        f"""
        REVOKE ALL ON FUNCTION {quoted_schema}.claim_payment_audit_outbox(
            text, integer, integer
        ) FROM PUBLIC, {quoted_runtime_role}
        """
    )
    op.execute(
        f"""
        REVOKE ALL ON FUNCTION {quoted_schema}.acknowledge_payment_audit_outbox(
            text, text, bigint
        ) FROM PUBLIC, {quoted_runtime_role}
        """
    )
    op.execute(
        f"""
        GRANT EXECUTE ON FUNCTION {quoted_schema}.claim_payment_audit_outbox(
            text, integer, integer
        ) TO {quoted_runtime_role}
        """
    )
    op.execute(
        f"""
        GRANT EXECUTE ON FUNCTION {quoted_schema}.acknowledge_payment_audit_outbox(
            text, text, bigint
        ) TO {quoted_runtime_role}
        """
    )
    op.execute(
        f"""
        DO $contract$
        BEGIN
            UPDATE {quoted_schema}.agentsentinel_schema_contract
               SET revision = '{revision}',
                   fingerprint = repeat('0', 64),
                   initialized = FALSE
             WHERE contract_key = 'catalog'
               AND revision = 'p23_0002'
               AND (
                   (initialized = TRUE AND fingerprint ~ '^[0-9a-f]{{64}}$')
                   OR (initialized = FALSE AND fingerprint = repeat('0', 64))
               );
            IF NOT FOUND THEN
                RAISE EXCEPTION 'expected initialized p23_0002 schema contract';
            END IF;
        END;
        $contract$
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "Destructive downgrade is unsupported; take a reviewed backup and forward-repair instead."
    )
