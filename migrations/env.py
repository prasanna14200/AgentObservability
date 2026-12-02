from __future__ import annotations

import os
import re
import hashlib
import json
from datetime import datetime, timezone
from logging.config import fileConfig

from alembic import context
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, URL, make_url
from sqlalchemy.pool import NullPool

from migrations.schema_contract import schema_fingerprint

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = None
APPLICATION_TABLES = frozenset(
    {
        "payment_approvals",
        "payment_authorizations",
        "approval_events",
        "payment_kill_switch",
        "payment_operations",
        "payment_operation_events",
        "payment_operation_attempts",
        "payment_api_idempotency",
        "sandbox_reconciliation_evidence",
        "payment_events",
        "payment_audit_chain",
        "payment_audit_head",
        "payment_audit_outbox",
        "agentsentinel_schema_contract",
        "evaluator_executions",
        "evaluator_audit_events",
    }
)
REQUIRED_INDEXES = frozenset(
    {
        "ix_payment_operations_recovery",
        "ix_payment_operations_intent_lookup",
        "ix_payment_operations_provider_state",
        "ix_payment_authorizations_status_expiry",
        "ix_payment_approvals_status_expiry",
        "ix_payment_approvals_intent",
        "ix_payment_operation_events_operation_event",
        "ix_payment_operation_events_occurred_operation",
        "ix_payment_operation_attempts_trace",
        "ix_payment_api_idempotency_state_lease",
        "ix_approval_events_approval_event",
        "ix_sandbox_evidence_status_attempted",
        "ix_payment_audit_outbox_pending",
        "ix_payment_audit_outbox_expired_lease",
        "ix_evaluator_audit_events_occurred",
    }
)
REQUIRED_CHECKS = {
    "payment_approvals": {
        "ck_payment_approvals_currency",
        "ck_payment_approvals_amount_minor",
        "ck_payment_approvals_snapshot_money",
        "ck_payment_approvals_status",
    },
    "payment_authorizations": {
        "ck_authorizations_status_closed_at",
        "ck_authorizations_expiry",
    },
    "payment_operations": {
        "ck_payment_operations_amount_minor",
        "ck_payment_operations_state",
        "ck_payment_operations_reserved_dispatch",
        "ck_payment_operations_terminal_dispatch",
        "ck_payment_operations_claimed_identity",
        "ck_payment_operations_dispatch_identity",
    },
    "payment_api_idempotency": {
        "ck_payment_api_idempotency_canonical_money",
        "ck_payment_api_idempotency_lifecycle",
    },
    "payment_kill_switch": {
        "ck_payment_kill_switch_singleton",
        "ck_payment_kill_switch_version",
    },
    "payment_events": {"ck_payment_events_canonical_event"},
    "payment_audit_chain": {
        "ck_payment_audit_chain_sequence",
        "ck_payment_audit_chain_hashes",
        "ck_payment_audit_chain_canonical_event",
    },
    "payment_audit_head": {
        "ck_payment_audit_head_singleton",
        "ck_payment_audit_head_sequence",
        "ck_payment_audit_head_hash",
    },
    "payment_audit_outbox": {
        "ck_payment_audit_outbox_lease_pair",
        "ck_payment_audit_outbox_counters",
        "ck_payment_audit_outbox_canonical_event",
    },
    "agentsentinel_schema_contract": {
        "ck_agentsentinel_schema_contract_singleton",
        "ck_agentsentinel_schema_contract_fingerprint",
    },
}
REQUIRED_UNIQUE_CONSTRAINTS = {
    "payment_approvals": {"uq_payment_approvals_operation_id"},
    "payment_authorizations": {
        "uq_authorizations_logical_identity",
        "uq_authorizations_operation_id",
        "uq_authorizations_id_operation",
    },
    "payment_operations": {"uq_payment_operations_authorization_id"},
    "payment_api_idempotency": {
        "uq_payment_api_idempotency_operation",
        "uq_payment_api_idempotency_intent",
    },
    "payment_audit_chain": {
        "uq_payment_audit_chain_event_id",
        "uq_payment_audit_chain_current_hash",
    },
    "payment_audit_outbox": {"uq_payment_audit_outbox_dedupe_key"},
}
REQUIRED_FOREIGN_KEYS = {
    "payment_authorizations": {"fk_authorizations_approval"},
    "payment_operations": {"fk_payment_operations_authorization_operation"},
    "payment_operation_events": {"fk_payment_operation_events_operation"},
    "evaluator_audit_events": {"fk_evaluator_audit_events_execution"},
}
REQUIRED_TRIGGERS = frozenset(
    {
        "trg_payment_kill_switch_guard",
        "trg_payment_audit_head_no_delete",
        "trg_payment_events_append_only",
        "trg_payment_audit_chain_append_only",
        "trg_payment_audit_outbox_immutable",
        "trg_payment_audit_outbox_initial_pending",
        "trg_payment_audit_head_advance",
        "trg_payment_audit_chain_next_row",
        "trg_payment_events_audit_pair",
        "trg_payment_audit_chain_head_pair",
        "trg_payment_operation_events_append_only",
        "trg_approval_events_append_only",
    }
)
REQUIRED_TRUNCATE_TRIGGERS = frozenset(
    {
        "trg_payment_kill_switch_no_truncate",
        "trg_payment_audit_head_no_truncate",
        "trg_payment_events_no_truncate",
        "trg_payment_audit_chain_no_truncate",
        "trg_payment_audit_outbox_no_truncate",
        "trg_payment_operation_events_no_truncate",
        "trg_approval_events_no_truncate",
    }
)
ALLOWED_RUNTIME_FUNCTIONS = frozenset(
    {
        ("claim_payment_audit_outbox", "text, integer, integer"),
        ("acknowledge_payment_audit_outbox", "text, text, bigint"),
    }
)
ALLOWED_DATABASE_PRIVILEGES = frozenset({"CONNECT"})
ZERO_HASH = "0" * 64
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
ROLE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
P21_SCHEMA_FINGERPRINT = "5f9cee5e22b304fb5e32e239d708e98fedb5d5fae59ebfbf9e5a3c2d2791a9a3"


def _database_url() -> URL:
    raw_url = os.environ.get("AGENTSENTINEL_POSTGRES_DSN")
    if not raw_url:
        raise RuntimeError(
            "Set AGENTSENTINEL_POSTGRES_DSN to run PostgreSQL migrations."
        )
    url = make_url(raw_url)
    if url.drivername in {"postgres", "postgresql"}:
        url = url.set(drivername="postgresql+psycopg")
    if url.drivername != "postgresql+psycopg":
        raise RuntimeError("AGENTSENTINEL_POSTGRES_DSN must use PostgreSQL with psycopg.")
    return url


def _migration_owner_role() -> str:
    role = config.attributes.get("migration_owner_role") or os.environ.get(
        "AGENTSENTINEL_POSTGRES_OWNER_ROLE"
    )
    if not isinstance(role, str) or not ROLE_PATTERN.fullmatch(role):
        raise RuntimeError(
            "Set AGENTSENTINEL_POSTGRES_OWNER_ROLE to a dedicated no-login schema-owner role."
        )
    return role


def _runtime_role() -> str:
    role = config.attributes.get("runtime_role") or os.environ.get(
        "AGENTSENTINEL_POSTGRES_RUNTIME_ROLE"
    )
    if not isinstance(role, str) or not ROLE_PATTERN.fullmatch(role):
        raise RuntimeError(
            "Set AGENTSENTINEL_POSTGRES_RUNTIME_ROLE to the dedicated no-login runtime group role."
        )
    return role


def _assume_migration_owner(connection: Connection) -> str:
    role = _migration_owner_role()
    role_state = connection.execute(
        text(
            "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
            "rolreplication, rolbypassrls FROM pg_roles WHERE rolname = :role"
        ),
        {"role": role},
    ).one_or_none()
    if role_state is None or any(role_state):
        raise RuntimeError(
            "Migration owner must exist, be NOLOGIN, and have no superuser or cluster-wide privileges."
        )

    current_role = connection.scalar(text("SELECT current_user"))
    if current_role != role:
        quoted_role = connection.dialect.identifier_preparer.quote(role)
        connection.exec_driver_sql(f"SET ROLE {quoted_role}")
    if connection.scalar(text("SELECT current_user")) != role:
        raise RuntimeError("Could not assume the configured migration owner role.")
    return role


def _migration_state(connection: Connection, schema: str) -> tuple[tuple[str, ...], set[str]]:
    table_names = set(inspect(connection).get_table_names(schema=schema))
    migration_context = MigrationContext.configure(
        connection,
        opts={"version_table_schema": schema},
    )
    return tuple(migration_context.get_current_heads()), table_names


def _validate_owner(connection: Connection, schema: str, owner_role: str) -> None:
    actual_owner = connection.execute(
        text(
            "SELECT r.rolname FROM pg_catalog.pg_namespace AS n "
            "JOIN pg_catalog.pg_roles AS r ON r.oid = n.nspowner "
            "WHERE n.nspname = :schema"
        ),
        {"schema": schema},
    ).scalar_one_or_none()
    if actual_owner != owner_role:
        raise RuntimeError(
            f"PostgreSQL schema {schema!r} has owner role {actual_owner!r} "
            "(privilege=OWNERSHIP); "
            f"expected migration-owner role {owner_role!r}."
        )

    object_owners = connection.execute(
        text(
            """
            SELECT c.relname, r.rolname
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_roles AS r ON r.oid = c.relowner
            WHERE n.nspname = :schema
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
              AND r.rolname <> :owner
            ORDER BY c.relname
            """
        ),
        {"schema": schema, "owner": owner_role},
    ).all()
    if object_owners:
        raise RuntimeError(
            "PostgreSQL schema objects have unexpected ownership "
            f"(schema={schema!r}, objects="
            f"{[(name, role, 'OWNERSHIP') for name, role in object_owners]!r}; "
            f"expected owner role {owner_role!r})."
        )
    function_owners = connection.execute(
        text(
            """
            SELECT p.proname,
                   pg_catalog.oidvectortypes(p.proargtypes),
                   r.rolname
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
            JOIN pg_catalog.pg_roles AS r ON r.oid = p.proowner
            WHERE n.nspname = :schema AND r.rolname <> :owner
            ORDER BY p.proname, pg_catalog.oidvectortypes(p.proargtypes)
            """
        ),
        {"schema": schema, "owner": owner_role},
    ).all()
    if function_owners:
        raise RuntimeError(
            "PostgreSQL schema functions have unexpected ownership "
            f"(schema={schema!r}, functions="
            f"{[(name, arguments, role, 'OWNERSHIP') for name, arguments, role in function_owners]!r}; "
            f"expected owner role {owner_role!r})."
        )


def _validate_runtime_permissions(
    connection: Connection,
    schema: str,
    owner_role: str,
    current_revision: str,
) -> None:
    runtime_role = _runtime_role()
    allowed_runtime_functions = (
        ALLOWED_RUNTIME_FUNCTIONS
        if current_revision == "p241_0003"
        else frozenset()
    )
    if runtime_role == owner_role:
        raise RuntimeError("Migration owner and runtime application roles must be distinct.")
    runtime_state = connection.execute(
        text(
            "SELECT oid, rolcanlogin, rolinherit, rolsuper, rolcreatedb, "
            "rolcreaterole, rolreplication, rolbypassrls "
            "FROM pg_catalog.pg_roles WHERE rolname = :role"
        ),
        {"role": runtime_role},
    ).one_or_none()
    if runtime_state is None or runtime_state[1]:
        raise RuntimeError(
            f"Runtime group role {runtime_role!r} must exist and be NOLOGIN."
        )
    if any(runtime_state[3:]):
        raise RuntimeError(
            f"Runtime group role {runtime_role!r} has a prohibited privileged role attribute."
        )

    principals = connection.execute(
        text(
            """
            WITH RECURSIVE membership_path(member_oid, role_oid) AS (
                SELECT membership.member, membership.roleid
                FROM pg_catalog.pg_auth_members AS membership
                UNION
                SELECT parent.member_oid, membership.roleid
                FROM membership_path AS parent
                JOIN pg_catalog.pg_auth_members AS membership
                  ON membership.member = parent.role_oid
            )
            SELECT r.oid, r.rolname, r.rolcanlogin, r.rolinherit,
                   r.rolsuper, r.rolcreatedb, r.rolcreaterole,
                   r.rolreplication, r.rolbypassrls
            FROM pg_catalog.pg_roles AS r
            WHERE r.oid = :runtime_oid
               OR (
                   r.rolcanlogin
                   AND EXISTS (
                       SELECT 1
                       FROM membership_path
                       WHERE membership_path.member_oid = r.oid
                         AND membership_path.role_oid = :runtime_oid
                   )
               )
            ORDER BY r.rolname
            """
        ),
        {"runtime_oid": runtime_state[0]},
    ).mappings().all()
    principal_names = {row["rolname"] for row in principals}
    for principal in principals:
        if not principal["rolinherit"]:
            raise RuntimeError(
                f"Runtime principal {principal['rolname']!r} must inherit its configured roles."
            )
        prohibited_attributes = [
            name
            for name in (
                "rolsuper",
                "rolcreatedb",
                "rolcreaterole",
                "rolreplication",
                "rolbypassrls",
            )
            if principal[name]
        ]
        if prohibited_attributes:
            raise RuntimeError(
                f"Runtime principal {principal['rolname']!r} has prohibited role "
                f"attribute(s) {prohibited_attributes!r}."
            )
        if principal["oid"] != runtime_state[0] and not principal["rolcanlogin"]:
            raise RuntimeError(
                f"Runtime principal {principal['rolname']!r} is not a login role."
            )

        memberships = connection.execute(
            text(
                """
                SELECT granted.rolname
                FROM pg_catalog.pg_roles AS granted
                WHERE granted.oid <> :principal_oid
                  AND pg_catalog.pg_has_role(
                      :principal_oid, granted.oid, 'MEMBER'
                  )
                ORDER BY granted.rolname
                """
            ),
            {"principal_oid": principal["oid"]},
        ).scalars().all()
        allowed_memberships = (
            {runtime_role} if principal["oid"] != runtime_state[0] else set()
        )
        unexpected_memberships = set(memberships) - allowed_memberships
        if unexpected_memberships:
            membership = sorted(unexpected_memberships)[0]
            raise RuntimeError(
                f"Runtime principal {principal['rolname']!r} has unauthorized "
                f"membership in role {membership!r} (privilege=MEMBERSHIP)."
            )
        if principal["oid"] != runtime_state[0] and runtime_role not in memberships:
            raise RuntimeError(
                f"Runtime login {principal['rolname']!r} is not a member of "
                f"runtime group role {runtime_role!r}."
            )

    database = connection.execute(
        text(
            """
            SELECT d.datname, owner.rolname AS owner_name
            FROM pg_catalog.pg_database AS d
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = d.datdba
            WHERE d.datname = pg_catalog.current_database()
            """
        )
    ).mappings().one()
    if database["owner_name"] in principal_names:
        raise RuntimeError(
            f"Runtime principal {database['owner_name']!r} owns database "
            f"{database['datname']!r} (privilege=OWNERSHIP)."
        )
    unexpected_database_privilege = connection.execute(
        text(
            """
            SELECT principal.rolname, requested.privilege
            FROM pg_catalog.pg_roles AS principal
            CROSS JOIN (
                VALUES ('CONNECT'), ('CREATE'), ('TEMPORARY')
            ) AS requested(privilege)
            WHERE principal.rolname = ANY(CAST(:principals AS text[]))
              AND pg_catalog.has_database_privilege(
                  principal.rolname, pg_catalog.current_database(),
                  requested.privilege
              )
              AND requested.privilege <> ALL(
                  CAST(:database_allowlist AS text[])
              )
            ORDER BY principal.rolname, requested.privilege
            LIMIT 1
            """
        ),
        {
            "principals": sorted(principal_names),
            "database_allowlist": sorted(ALLOWED_DATABASE_PRIVILEGES),
        },
    ).one_or_none()
    if unexpected_database_privilege is not None:
        principal_name, privilege = unexpected_database_privilege
        raise RuntimeError(
            f"Runtime principal {principal_name!r} has unexpected effective "
            f"privilege {privilege} on database {database['datname']!r}."
        )

    schemas = connection.execute(
        text(
            """
            SELECT n.oid, n.nspname, owner.rolname AS owner_name
            FROM pg_catalog.pg_namespace AS n
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = n.nspowner
            WHERE n.nspname <> 'information_schema'
              AND left(n.nspname, 3) <> 'pg_'
            ORDER BY n.nspname
            """
        )
    ).mappings().all()
    if schema not in {row["nspname"] for row in schemas}:
        raise RuntimeError(f"Configured application schema {schema!r} does not exist.")
    for schema_row in schemas:
        if schema_row["owner_name"] in principal_names:
            raise RuntimeError(
                f"Runtime principal {schema_row['owner_name']!r} owns schema "
                f"{schema_row['nspname']!r} (privilege=OWNERSHIP)."
            )
    schema_privileges = connection.execute(
        text(
            """
            SELECT principal.rolname, namespace.nspname,
                   pg_catalog.has_schema_privilege(
                       principal.rolname, namespace.nspname, 'USAGE'
                   ) AS has_usage,
                   pg_catalog.has_schema_privilege(
                       principal.rolname, namespace.nspname, 'CREATE'
                   ) AS has_create
            FROM pg_catalog.pg_roles AS principal
            CROSS JOIN pg_catalog.pg_namespace AS namespace
            WHERE principal.rolname = ANY(CAST(:principals AS text[]))
              AND namespace.nspname <> 'information_schema'
              AND left(namespace.nspname, 3) <> 'pg_'
            ORDER BY principal.rolname, namespace.nspname
            """
        ),
        {"principals": sorted(principal_names)},
    ).mappings()
    for privilege_row in schema_privileges:
        for privilege, has_privilege in (
            ("USAGE", privilege_row["has_usage"]),
            ("CREATE", privilege_row["has_create"]),
        ):
            allowed = privilege_row["nspname"] == schema and privilege == "USAGE"
            if has_privilege and not allowed:
                raise RuntimeError(
                    f"Runtime principal {privilege_row['rolname']!r} has unexpected "
                    f"effective privilege {privilege} on schema "
                    f"{privilege_row['nspname']!r}."
                )
            if allowed and not has_privilege:
                raise RuntimeError(
                    f"Runtime principal {privilege_row['rolname']!r} lacks required "
                    f"effective privilege USAGE on schema {schema!r}."
                )

    relations = connection.execute(
        text(
            """
            SELECT c.oid, n.nspname, c.relname, c.relkind,
                   owner.rolname AS owner_name
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = c.relowner
            WHERE n.nspname <> 'information_schema'
              AND left(n.nspname, 3) <> 'pg_'
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
            ORDER BY n.nspname, c.relname
            """
        )
    ).mappings().all()
    for relation in relations:
        if relation["owner_name"] in principal_names:
            raise RuntimeError(
                f"Runtime principal {relation['owner_name']!r} owns object "
                f"{relation['nspname']}.{relation['relname']} (privilege=OWNERSHIP)."
            )
    unexpected_relation_privilege = connection.execute(
        text(
            """
            SELECT principal.rolname, namespace.nspname, relation.relname,
                   requested.privilege
            FROM pg_catalog.pg_class AS relation
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = relation.relnamespace
            CROSS JOIN pg_catalog.pg_roles AS principal
            CROSS JOIN LATERAL unnest(
                CASE WHEN relation.relkind = 'S'
                     THEN ARRAY['USAGE', 'SELECT', 'UPDATE']::text[]
                     ELSE ARRAY[
                         'SELECT', 'INSERT', 'UPDATE', 'DELETE',
                         'TRUNCATE', 'REFERENCES', 'TRIGGER'
                     ]::text[]
                END
            ) AS requested(privilege)
            WHERE principal.rolname = ANY(CAST(:principals AS text[]))
              AND namespace.nspname <> 'information_schema'
              AND left(namespace.nspname, 3) <> 'pg_'
              AND relation.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
              AND CASE WHEN relation.relkind = 'S'
                       THEN pg_catalog.has_sequence_privilege(
                           principal.rolname, relation.oid, requested.privilege
                       )
                       ELSE pg_catalog.has_table_privilege(
                           principal.rolname, relation.oid, requested.privilege
                       )
                  END
            ORDER BY principal.rolname, namespace.nspname, relation.relname,
                     requested.privilege
            LIMIT 1
            """
        ),
        {"principals": sorted(principal_names)},
    ).one_or_none()
    if unexpected_relation_privilege is not None:
        principal_name, namespace_name, relation_name, privilege = (
            unexpected_relation_privilege
        )
        raise RuntimeError(
            f"Runtime principal {principal_name!r} has unexpected effective "
            f"privilege {privilege} on object {namespace_name}.{relation_name}."
        )

    unexpected_column_privilege = connection.execute(
        text(
            """
            SELECT principal.rolname, namespace.nspname, relation.relname,
                   attribute.attname, requested.privilege
            FROM pg_catalog.pg_attribute AS attribute
            JOIN pg_catalog.pg_class AS relation
              ON relation.oid = attribute.attrelid
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = relation.relnamespace
            CROSS JOIN pg_catalog.pg_roles AS principal
            CROSS JOIN (
                VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')
            ) AS requested(privilege)
            WHERE principal.rolname = ANY(CAST(:principals AS text[]))
              AND namespace.nspname <> 'information_schema'
              AND left(namespace.nspname, 3) <> 'pg_'
              AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND attribute.attnum > 0
              AND NOT attribute.attisdropped
              AND pg_catalog.has_column_privilege(
                  principal.rolname, relation.oid, attribute.attnum,
                  requested.privilege
              )
            ORDER BY principal.rolname, namespace.nspname, relation.relname,
                     attribute.attnum, requested.privilege
            LIMIT 1
            """
        ),
        {"principals": sorted(principal_names)},
    ).one_or_none()
    if unexpected_column_privilege is not None:
        principal_name, namespace_name, relation_name, column_name, privilege = (
            unexpected_column_privilege
        )
        raise RuntimeError(
            f"Runtime principal {principal_name!r} has unexpected effective "
            f"privilege {privilege} on column "
            f"{namespace_name}.{relation_name}.{column_name}."
        )

    functions = connection.execute(
        text(
            """
            SELECT p.oid, n.nspname, p.proname,
                   pg_catalog.oidvectortypes(p.proargtypes) AS arguments,
                   p.prosecdef, p.proconfig,
                   owner.rolname AS owner_name
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
            JOIN pg_catalog.pg_roles AS owner ON owner.oid = p.proowner
            WHERE n.nspname <> 'information_schema'
              AND left(n.nspname, 3) <> 'pg_'
            ORDER BY n.nspname, p.proname,
                     pg_catalog.oidvectortypes(p.proargtypes)
            """
        )
    ).mappings().all()
    function_keys = {
        (row["nspname"], row["proname"], row["arguments"]): row
        for row in functions
    }
    expected_functions = {
        (schema, name, arguments)
        for name, arguments in allowed_runtime_functions
    }
    missing_functions = expected_functions - set(function_keys)
    if missing_functions:
        found_runtime_functions = sorted(
            (name, arguments)
            for namespace_name, name, arguments in function_keys
            if namespace_name == schema
            and name
            in {
                "claim_payment_audit_outbox",
                "acknowledge_payment_audit_outbox",
            }
        )
        raise RuntimeError(
            f"Required runtime functions are missing from schema {schema!r}: "
            f"{sorted(missing_functions)!r}; found={found_runtime_functions!r}."
        )

    owner_oid = connection.scalar(
        text("SELECT oid FROM pg_catalog.pg_roles WHERE rolname = :role"),
        {"role": owner_role},
    )
    runtime_oid = runtime_state[0]
    for function_key in expected_functions:
        function = function_keys[function_key]
        if function["owner_name"] != owner_role:
            raise RuntimeError(
                f"Runtime interface function {function['proname']!r} has owner "
                f"{function['owner_name']!r} (privilege=OWNERSHIP); "
                f"expected {owner_role!r}."
            )
        if not function["prosecdef"] or tuple(function["proconfig"] or ()) != (
            "search_path=pg_catalog",
        ):
            raise RuntimeError(
                f"Runtime interface function {function['proname']!r} must be "
                "SECURITY DEFINER with fixed search_path=pg_catalog."
            )

        acl_rows = connection.execute(
            text(
                """
                SELECT acl.grantee, acl.privilege_type, acl.is_grantable,
                       grantee.rolname
                FROM pg_catalog.pg_proc AS p
                JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
                CROSS JOIN LATERAL pg_catalog.aclexplode(
                    COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
                ) AS acl
                LEFT JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
                WHERE n.nspname = :schema AND p.oid = :function_oid
                """
            ),
            {"schema": schema, "function_oid": function["oid"]},
        ).mappings().all()
        for acl in acl_rows:
            if acl["grantee"] == owner_oid:
                continue
            if (
                acl["grantee"] == runtime_oid
                and acl["privilege_type"] == "EXECUTE"
                and not acl["is_grantable"]
            ):
                continue
            grantee_name = acl["rolname"] or "PUBLIC"
            raise RuntimeError(
                f"Runtime function {function['proname']!r} has unexpected "
                f"privilege grant {acl['privilege_type']} to role "
                f"{grantee_name!r}."
            )

    unexpected_function_privilege = connection.execute(
        text(
            """
            SELECT principal.rolname, namespace.nspname, procedure.proname,
                   pg_catalog.oidvectortypes(procedure.proargtypes)
                       AS arguments
            FROM pg_catalog.pg_proc AS procedure
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = procedure.pronamespace
            CROSS JOIN pg_catalog.pg_roles AS principal
            WHERE principal.rolname = ANY(CAST(:principals AS text[]))
              AND namespace.nspname <> 'information_schema'
              AND left(namespace.nspname, 3) <> 'pg_'
              AND pg_catalog.has_function_privilege(
                  principal.rolname, procedure.oid, 'EXECUTE'
              )
            ORDER BY principal.rolname, namespace.nspname, procedure.proname,
                     pg_catalog.oidvectortypes(procedure.proargtypes)
            """
        ),
        {"principals": sorted(principal_names)},
    ).mappings()
    for privilege_row in unexpected_function_privilege:
        function_key = (
            privilege_row["nspname"],
            privilege_row["proname"],
            privilege_row["arguments"],
        )
        if function_key not in expected_functions:
            raise RuntimeError(
                f"Runtime principal {privilege_row['rolname']!r} has unexpected "
                f"effective privilege EXECUTE on function "
                f"{privilege_row['nspname']}.{privilege_row['proname']}"
                f"({privilege_row['arguments']})."
            )

    for function in functions:
        if function["owner_name"] in principal_names:
            raise RuntimeError(
                f"Runtime principal {function['owner_name']!r} owns function "
                f"{function['nspname']}.{function['proname']} "
                "(privilege=OWNERSHIP)."
            )

    for name, arguments in allowed_runtime_functions:
        function = function_keys[(schema, name, arguments)]
        if not connection.scalar(
            text(
                "SELECT pg_catalog.has_function_privilege("
                ":role, :oid, 'EXECUTE')"
            ),
            {"role": runtime_role, "oid": function["oid"]},
        ):
            raise RuntimeError(
                f"Runtime group role {runtime_role!r} lacks required effective "
                f"privilege EXECUTE on function {schema}.{name}({arguments})."
            )


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _timestamp_utc(value: object) -> datetime:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str):
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("audit timestamp has an unsupported type")
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("audit timestamp is not timezone-aware")
    return timestamp.astimezone(timezone.utc)


def _audit_record_hash(
    *,
    sequence_number: int,
    previous_record_hash: str,
    canonical_event: str,
    event_timestamp: str,
    event_type: str,
    actor_role: str,
    record_id: str,
) -> str:
    material = _canonical_json(
        {
            "sequence_number": sequence_number,
            "previous_record_hash": previous_record_hash,
            "canonical_event": json.loads(canonical_event),
            "event_timestamp": event_timestamp,
            "event_type": event_type,
            "actor_role": actor_role,
            "record_id": record_id,
        }
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _validate_singletons_and_audit(
    connection: Connection,
    *,
    require_initial_kill_switch: bool = False,
) -> None:
    switches = connection.execute(
        text(
            "SELECT key, enabled, transition_version FROM payment_kill_switch "
            "WHERE key = 'payment_kill_switch'"
        )
    ).all()
    if len(switches) != 1 or switches[0][1] is None or switches[0][2] < 0:
        raise RuntimeError("PostgreSQL kill-switch singleton is missing or invalid.")
    if require_initial_kill_switch and switches[0][1:] != (False, 0):
        raise RuntimeError("New PostgreSQL schemas must begin with the disabled kill switch.")

    heads = connection.execute(
        text(
            "SELECT head_key, current_sequence, current_hash FROM payment_audit_head "
            "WHERE head_key = 'payment_audit'"
        )
    ).all()
    if (
        len(heads) != 1
        or heads[0][1] < 0
        or not isinstance(heads[0][2], str)
        or not HASH_PATTERN.fullmatch(heads[0][2])
    ):
        raise RuntimeError("PostgreSQL audit-head singleton is missing or invalid.")

    chain_rows = connection.execute(
        text(
            "SELECT sequence_number, event_id, previous_record_hash, canonical_event, "
            "event_timestamp, event_type, actor_role, record_id, current_record_hash "
            "FROM payment_audit_chain ORDER BY sequence_number"
        )
    ).mappings().all()
    event_rows = connection.execute(
        text("SELECT event_id, canonical_event FROM payment_events ORDER BY event_id")
    ).all()
    events = {event_id: payload for event_id, payload in event_rows}
    if len(events) != len(event_rows) or len(events) != len(chain_rows):
        raise RuntimeError("PostgreSQL audit events and chain rows are not one-to-one.")

    previous_hash = ZERO_HASH
    for expected_sequence, row in enumerate(chain_rows, start=1):
        if row["sequence_number"] != expected_sequence:
            raise RuntimeError("PostgreSQL audit chain has a sequence gap.")
        if (
            not isinstance(row["previous_record_hash"], str)
            or not HASH_PATTERN.fullmatch(row["previous_record_hash"])
            or not isinstance(row["current_record_hash"], str)
            or not HASH_PATTERN.fullmatch(row["current_record_hash"])
            or row["previous_record_hash"] != previous_hash
        ):
            raise RuntimeError("PostgreSQL audit chain has malformed or inconsistent hashes.")
        try:
            parsed_event = json.loads(row["canonical_event"])
            canonical_payload = _canonical_json(parsed_event)
            recorded_timestamp = _timestamp_utc(row["event_timestamp"])
            payload_timestamp_text = parsed_event["timestamp"]
            payload_timestamp = _timestamp_utc(payload_timestamp_text)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, OverflowError) as error:
            raise RuntimeError("PostgreSQL audit chain contains unverifiable data.") from error
        if (
            not isinstance(parsed_event, dict)
            or canonical_payload != row["canonical_event"]
            or parsed_event.get("event_id") != row["event_id"]
            or events.get(row["event_id"]) != row["canonical_event"]
            or payload_timestamp != recorded_timestamp
            or payload_timestamp_text != payload_timestamp.isoformat()
            or parsed_event.get("event_type") != row["event_type"]
            or (parsed_event.get("actor_role") or "application") != row["actor_role"]
            or (
                parsed_event.get("approval_id")
                or parsed_event.get("operation_id")
                or parsed_event.get("event_id")
            )
            != row["record_id"]
        ):
            raise RuntimeError("PostgreSQL audit event and chain metadata disagree.")
        try:
            calculated_hash = _audit_record_hash(
                sequence_number=expected_sequence,
                previous_record_hash=previous_hash,
                canonical_event=row["canonical_event"],
                event_timestamp=payload_timestamp_text,
                event_type=row["event_type"],
                actor_role=row["actor_role"],
                record_id=row["record_id"],
            )
        except (TypeError, ValueError, json.JSONDecodeError, OverflowError) as error:
            raise RuntimeError("PostgreSQL audit record hash cannot be verified.") from error
        if calculated_hash != row["current_record_hash"]:
            raise RuntimeError("PostgreSQL audit record hash verification failed.")
        previous_hash = calculated_hash

    head_sequence = heads[0][1]
    head_hash = heads[0][2]
    expected_head_hash = previous_hash if chain_rows else ZERO_HASH
    if head_sequence != len(chain_rows) or head_hash != expected_head_hash:
        raise RuntimeError("PostgreSQL audit head does not match the verified chain.")


def _validate_catalog_contract(
    connection: Connection,
    schema: str,
    current_revision: str,
    *,
    allow_bootstrap: bool,
) -> None:
    rows = connection.execute(
        text(
            "SELECT revision, fingerprint, initialized "
            "FROM agentsentinel_schema_contract WHERE contract_key = 'catalog'"
        )
    ).all()
    if len(rows) != 1:
        raise RuntimeError("PostgreSQL schema-definition contract is missing or duplicated.")
    revision, expected_fingerprint, initialized = rows[0]
    actual_fingerprint = schema_fingerprint(
        connection,
        schema,
        include_functions=current_revision == "p241_0003",
    )
    if not initialized:
        if not allow_bootstrap or revision != current_revision:
            raise RuntimeError("PostgreSQL schema-definition contract is uninitialized.")
        connection.execute(
            text(
                "UPDATE agentsentinel_schema_contract "
                "SET fingerprint = :fingerprint, initialized = TRUE "
                "WHERE contract_key = 'catalog' AND initialized = FALSE"
            ),
            {"fingerprint": actual_fingerprint},
        )
        return
    if revision != current_revision or expected_fingerprint != actual_fingerprint:
        raise RuntimeError(
            "PostgreSQL schema definitions differ from the recorded migration contract."
        )


def _validate_p21_baseline(
    connection: Connection,
    schema: str,
    owner_role: str,
) -> None:
    if P21_SCHEMA_FINGERPRINT == "P21_FINGERPRINT_PENDING":
        raise RuntimeError("Initial PostgreSQL schema baseline fingerprint is not configured.")
    if schema_fingerprint(connection, schema) != P21_SCHEMA_FINGERPRINT:
        raise RuntimeError(
            "Initial PostgreSQL schema differs from the recorded p21_0001 baseline."
        )
    _validate_owner(connection, schema, owner_role)
    _validate_singletons_and_audit(connection)


def _validate_schema(
    connection: Connection,
    schema: str,
    *,
    current_revision: str,
    owner_role: str,
    allow_bootstrap: bool = False,
    require_initial_kill_switch: bool = False,
) -> None:
    inspector = inspect(connection)
    table_names = set(inspector.get_table_names(schema=schema))
    missing_tables = APPLICATION_TABLES - table_names
    missing_indexes = REQUIRED_INDEXES - {
        row[0]
        for row in connection.execute(
            text("SELECT indexname FROM pg_indexes WHERE schemaname = :schema"),
            {"schema": schema},
        )
    }
    missing_checks = {
        f"{table}.{name}"
        for table, names in REQUIRED_CHECKS.items()
        for name in names
        if table in table_names
        if name
        not in {
            constraint["name"]
            for constraint in inspector.get_check_constraints(table, schema=schema)
        }
    }
    missing_unique_constraints = {
        f"{table}.{name}"
        for table, names in REQUIRED_UNIQUE_CONSTRAINTS.items()
        for name in names
        if table in table_names
        if name
        not in {
            constraint["name"]
            for constraint in inspector.get_unique_constraints(table, schema=schema)
        }
    }
    missing_foreign_keys = {
        f"{table}.{name}"
        for table, names in REQUIRED_FOREIGN_KEYS.items()
        for name in names
        if table in table_names
        if name
        not in {
            constraint["name"]
            for constraint in inspector.get_foreign_keys(table, schema=schema)
        }
    }
    triggers = {
        row[0]
        for row in connection.execute(
            text(
                "SELECT tg.tgname FROM pg_trigger AS tg "
                "JOIN pg_class AS rel ON rel.oid = tg.tgrelid "
                "JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = :schema AND NOT tg.tgisinternal"
            ),
            {"schema": schema},
        )
    }
    missing_triggers = REQUIRED_TRIGGERS - triggers
    missing_truncate_triggers = REQUIRED_TRUNCATE_TRIGGERS - triggers
    if any(
        (
            missing_tables,
            missing_indexes,
            missing_checks,
            missing_unique_constraints,
            missing_foreign_keys,
            missing_triggers,
            missing_truncate_triggers,
        )
    ):
        raise RuntimeError(
            "PostgreSQL schema is inconsistent "
            f"(missing_tables={sorted(missing_tables)!r}, "
            f"missing_indexes={sorted(missing_indexes)!r}, "
            f"missing_checks={sorted(missing_checks)!r}, "
            f"missing_unique_constraints={sorted(missing_unique_constraints)!r}, "
            f"missing_foreign_keys={sorted(missing_foreign_keys)!r}, "
            f"missing_triggers={sorted(missing_triggers)!r}, "
            f"missing_truncate_triggers={sorted(missing_truncate_triggers)!r})."
        )
    _validate_owner(connection, schema, owner_role)
    _validate_runtime_permissions(
        connection,
        schema,
        owner_role,
        current_revision,
    )
    _validate_singletons_and_audit(
        connection,
        require_initial_kill_switch=require_initial_kill_switch,
    )
    _validate_catalog_contract(
        connection,
        schema,
        current_revision,
        allow_bootstrap=allow_bootstrap,
    )


def _validate_before(connection: Connection, schema: str, owner_role: str) -> None:
    script = ScriptDirectory.from_config(config)
    script_heads = tuple(script.get_heads())
    if len(script_heads) != 1:
        raise RuntimeError("PostgreSQL migration history must have exactly one head.")

    current_heads, table_names = _migration_state(connection, schema)
    if len(current_heads) > 1:
        raise RuntimeError("Database has multiple Alembic heads; refusing migration.")
    for revision in current_heads:
        try:
            known_revision = script.get_revision(revision)
        except CommandError as error:
            raise RuntimeError(
                f"Database contains unknown Alembic revision {revision!r}; refusing migration."
            ) from error
        if known_revision is None:
            raise RuntimeError(
                f"Database contains unknown Alembic revision {revision!r}; refusing migration."
            )

    application_tables = table_names & APPLICATION_TABLES
    if not current_heads and application_tables:
        found = ", ".join(sorted(application_tables))
        raise RuntimeError(
            "Found application tables without migration history "
            f"({found}); refusing to adopt or modify them."
        )

    if current_heads == script_heads:
        _validate_schema(
            connection,
            schema,
            current_revision=script_heads[0],
            owner_role=owner_role,
        )
    elif current_heads == ("p21_0001",):
        _validate_p21_baseline(connection, schema, owner_role)
    elif current_heads == ("p23_0002",):
        _validate_schema(
            connection,
            schema,
            current_revision="p23_0002",
            owner_role=owner_role,
        )


def _validate_after(
    connection: Connection,
    schema: str,
    owner_role: str,
    *,
    allow_bootstrap: bool,
    require_initial_kill_switch: bool,
) -> None:
    script_heads = tuple(ScriptDirectory.from_config(config).get_heads())
    current_heads, _ = _migration_state(connection, schema)
    if current_heads == ("p21_0001",) and current_heads != script_heads:
        _validate_p21_baseline(connection, schema, owner_role)
        return
    if current_heads == ("p23_0002",) and current_heads != script_heads:
        _validate_schema(
            connection,
            schema,
            current_revision="p23_0002",
            owner_role=owner_role,
            allow_bootstrap=allow_bootstrap,
        )
        return
    if current_heads != script_heads:
        raise RuntimeError(
            "PostgreSQL migration completed in an inconsistent schema state "
            f"(current_heads={current_heads!r}, script_heads={script_heads!r})."
        )
    _validate_schema(
        connection,
        schema,
        current_revision=script_heads[0],
        owner_role=owner_role,
        allow_bootstrap=allow_bootstrap,
        require_initial_kill_switch=require_initial_kill_switch,
    )


def _run_migrations(connection: Connection) -> None:
    owner_role = _assume_migration_owner(connection)
    schema = config.attributes.get("version_table_schema") or os.environ.get(
        "AGENTSENTINEL_POSTGRES_SCHEMA"
    )
    if schema is None:
        schema = connection.scalar(text("SELECT current_schema()"))
        connection.commit()
    if not isinstance(schema, str) or not schema:
        raise RuntimeError("Could not determine the PostgreSQL migration schema.")
    quoted_schema = connection.dialect.identifier_preparer.quote(schema)
    connection.exec_driver_sql(f"SET search_path TO {quoted_schema}")
    _validate_owner(connection, schema, owner_role)
    connection.commit()

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema=schema,
        transactional_ddl=True,
        transaction_per_migration=True,
    )
    script_heads = tuple(ScriptDirectory.from_config(config).get_heads())
    current_heads, _ = _migration_state(connection, schema)
    with context.begin_transaction():
        _validate_before(connection, schema, owner_role)
        context.run_migrations()
        _validate_after(
            connection,
            schema,
            owner_role,
            allow_bootstrap=current_heads != script_heads,
            require_initial_kill_switch=not current_heads,
        )
    if connection.in_transaction():
        # Persist catalog-contract bootstrapping performed after the last revision.
        connection.commit()


def run_migrations_offline() -> None:
    raise RuntimeError("Offline SQL generation is disabled; migrations require state preflight.")


def run_migrations_online() -> None:
    supplied_connection = config.attributes.get("connection")
    if supplied_connection is not None:
        _run_migrations(supplied_connection)
        return

    engine = create_engine(_database_url(), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            _run_migrations(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()