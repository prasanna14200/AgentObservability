# PostgreSQL Migration and Runtime Roles

This is the deployment-time role contract for the PostgreSQL schema. The
migration owner and runtime group are separate `NOLOGIN` roles. PostgreSQL
runtime repositories do not exist yet, so the runtime role receives no direct
table, column, or sequence privileges. It receives `EXECUTE` only on the
narrowly scoped outbox claim and acknowledgement functions; all future
repository DML grants remain provisional and must be designed with each
repository.

The migration owner owns the application schema, tables, sequences, and
trigger functions. It is not a superuser and receives no cluster-wide
privileges. A separate migration login is granted membership in the owner role
so Alembic can `SET ROLE` before applying DDL. The application login is granted
membership in the runtime group only.

## Fresh schema setup

Run as the database provisioning administrator. Configure passwords or
identity-based login separately; do not put credentials in this file or source
control. Substitute the deployment's schema name consistently if it is not
`agentsentinel`.

```sql
CREATE ROLE agentsentinel_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE agentsentinel_runtime
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE agentsentinel_migrator
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE agentsentinel_application
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

GRANT agentsentinel_owner TO agentsentinel_migrator;
GRANT agentsentinel_runtime TO agentsentinel_application;

CREATE SCHEMA agentsentinel AUTHORIZATION agentsentinel_owner;
REVOKE ALL ON SCHEMA agentsentinel FROM PUBLIC;
GRANT USAGE ON SCHEMA agentsentinel TO agentsentinel_runtime;

REVOKE CREATE, TEMPORARY ON DATABASE agentsentinel
    FROM PUBLIC, agentsentinel_runtime, agentsentinel_application;
REVOKE ALL ON SCHEMA public
    FROM PUBLIC, agentsentinel_runtime, agentsentinel_application;
REVOKE ALL ON ALL TABLES IN SCHEMA public
    FROM PUBLIC, agentsentinel_runtime, agentsentinel_application;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public
    FROM PUBLIC, agentsentinel_runtime, agentsentinel_application;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public
    FROM PUBLIC, agentsentinel_runtime, agentsentinel_application;

REVOKE ALL ON ALL TABLES IN SCHEMA agentsentinel
    FROM PUBLIC, agentsentinel_runtime;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA agentsentinel
    FROM PUBLIC, agentsentinel_runtime;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA agentsentinel
    FROM PUBLIC, agentsentinel_runtime;

ALTER DEFAULT PRIVILEGES FOR ROLE agentsentinel_owner IN SCHEMA agentsentinel
    REVOKE ALL ON TABLES FROM PUBLIC, agentsentinel_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE agentsentinel_owner IN SCHEMA agentsentinel
    REVOKE ALL ON SEQUENCES FROM PUBLIC, agentsentinel_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE agentsentinel_owner
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC, agentsentinel_runtime;

ALTER ROLE agentsentinel_application IN DATABASE agentsentinel
    SET search_path TO pg_catalog, agentsentinel;
```

The SQL above creates roles and a schema only; it does not create application
tables. Alembic remains the only mechanism that creates or changes application
tables. The provisioning administrator must run the database and `public`
revokes in the same disposable or newly provisioned target database before
migrations. `TEMPORARY` is revoked from `PUBLIC` because PostgreSQL may search
a session's temporary schema before ordinary schemas even when `pg_temp` is
omitted from `search_path`. The runtime role must not receive TEMP through
another role or a direct grant.

For an existing schema, table-level `REVOKE ALL` statements do not replace
reviewing explicit column ACLs. Revoke any `SELECT`, `INSERT`, `UPDATE`, or
`REFERENCES` column grants to `PUBLIC`, the runtime group, or its login
members; for example:

```sql
REVOKE SELECT (canonical_event), UPDATE (canonical_event)
    ON TABLE agentsentinel.payment_events
    FROM PUBLIC, agentsentinel_runtime, agentsentinel_application;
```

Repeat for each affected column and relation in every non-system schema.
Preflight rejects effective column privileges that remain.

The explicit effective-privilege allowlist is:

- `CONNECT` on the configured database.
- `USAGE` on the configured `agentsentinel` application schema.
- `EXECUTE` on that schema's `claim_payment_audit_outbox(text, integer,
  integer)` and `acknowledge_payment_audit_outbox(text, text, bigint)`
  SECURITY DEFINER functions, granted to `agentsentinel_runtime`.

No other non-system schema `USAGE`/`CREATE`, database `CREATE`/`TEMPORARY`,
table, column, or sequence privilege, function execution privilege, object
ownership, or additional role membership is allowed for the runtime group or
its login members. In particular, column-level `SELECT`, `INSERT`, `UPDATE`,
and `REFERENCES` grants are prohibited even when no relation-level privilege
is present. Preflight checks their effective privileges for every non-dropped
column, including privileges inherited through the runtime group and PUBLIC
grants. PUBLIC grants that produce any such effective privilege are rejected
by preflight. The runtime role and its login members must be non-superusers and
must not have `CREATEDB`, `CREATEROLE`, `REPLICATION`, or `BYPASSRLS`.
Preflight reports the effective role, object, and unexpected privilege; it
does not report connection credentials.

The outbox functions run as the non-login schema owner with a fixed
`search_path = pg_catalog` and schema-qualified table references. Direct
outbox table DML remains denied to runtime. Future PostgreSQL repository code
must use schema-qualified application table references where practical; a
safe `search_path` is defense in depth, not a substitute for disabling TEMP.

`ALTER DATABASE ... REVOKE` and `ALTER ROLE ... SET` are provisioning actions,
not Alembic migrations. The migration role is deliberately not granted
database ownership or database-level DDL rights.

Configure migration execution explicitly:

```powershell
$env:AGENTSENTINEL_POSTGRES_DSN = "postgresql+psycopg://<migration-login>@<host>:<port>/<database>"
$env:AGENTSENTINEL_POSTGRES_OWNER_ROLE = "agentsentinel_owner"
$env:AGENTSENTINEL_POSTGRES_RUNTIME_ROLE = "agentsentinel_runtime"
$env:AGENTSENTINEL_POSTGRES_SCHEMA = "agentsentinel"
python -m alembic -c alembic.ini upgrade head
```

Use a migration login that is a member of the no-login owner role; the
migration environment assumes that role and rejects a login-enabled,
superuser, or cluster-privileged owner role. Do not use the runtime login for
migrations.

## Existing `p21_0001` schema

Do not rewrite or stamp over the existing revision. Before applying the
follow-up hardening revision, a database administrator must create the roles
and transfer ownership of the existing schema objects to the migration owner.
The following block is an example for the current schema's tables, sequences,
and functions; run it only after confirming the schema and role names:

```sql
ALTER SCHEMA agentsentinel OWNER TO agentsentinel_owner;

DO $ownership$
DECLARE
    object_row record;
BEGIN
    FOR object_row IN
        SELECT n.nspname, c.relname, c.relkind
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = 'agentsentinel' AND c.relkind IN ('r', 'p', 'S')
    LOOP
        IF object_row.relkind = 'S' THEN
            EXECUTE format(
                'ALTER SEQUENCE %I.%I OWNER TO agentsentinel_owner',
                object_row.nspname, object_row.relname
            );
        ELSE
            EXECUTE format(
                'ALTER TABLE %I.%I OWNER TO agentsentinel_owner',
                object_row.nspname, object_row.relname
            );
        END IF;
    END LOOP;

    FOR object_row IN
        SELECT n.nspname, p.proname,
               pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments
        FROM pg_catalog.pg_proc AS p
        JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'agentsentinel'
    LOOP
        EXECUTE format(
            'ALTER FUNCTION %I.%I(%s) OWNER TO agentsentinel_owner',
            object_row.nspname, object_row.proname, object_row.arguments
        );
    END LOOP;
END
$ownership$;
```

Then apply the same schema ACL and default-privilege statements above. The
database TEMP/CREATE and `public` schema/object revokes above must also be
applied by the provisioning administrator, and the application login must
receive the documented database-specific `search_path` setting. The
preflight compares a catalog fingerprint of the unmodified `p21_0001` schema
before the follow-up migration, so ownership transfer must not alter object
definitions. If the fingerprint differs, stop and investigate rather than
stamping or bypassing the preflight.

## Security boundary

The runtime group has no ownership or membership path to the migration owner.
Without table ownership or grants, it cannot issue DML, `TRUNCATE`, alter or
disable triggers, or use identity sequences. Its only schema function grants
are the fenced outbox claim and acknowledgement interface. Those functions
enforce exact event ID, owner, lease generation, pending publication state,
and live lease at acknowledgement; a reused worker name cannot replace the
generation token. Statement-level triggers also reject `TRUNCATE` when run by
a table owner who has not disabled them. These controls do **not** protect
against a trusted database owner, migration owner, or superuser: such an
administrator can change ownership, disable triggers, or modify catalog/data
state. Database-owner and superuser actions require separate operational
controls and audit.

No payment repository or payment execution path is implemented. When one is
approved, grant only the operations and objects it needs, review
trigger/security interactions, and add tests using the actual runtime login
before enabling it.
