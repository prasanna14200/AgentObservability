# PostgreSQL Migration Foundation

Alembic is used as a versioned migration runner with hand-authored PostgreSQL DDL revisions. The application uses direct SQL and has no SQLAlchemy model layer, so migrations do not use ORM autogeneration. PostgreSQL DDL runs transactionally; Alembic stores the applied revision in `alembic_version`.

Run migrations explicitly; application startup never invokes Alembic:

```powershell
pip install -e ".[postgres-migrations]"
$env:AGENTSENTINEL_POSTGRES_DSN = "postgresql+psycopg://USER:PASSWORD@HOST:5432/agentsentinel"
alembic -c alembic.ini upgrade head
```

Do not put the DSN in source control. The runner rejects application tables without Alembic history, unknown or multiple revisions, and a head revision missing expected tables, indexes, constraints, foreign keys, or triggers. Downgrade is intentionally unsupported to avoid destructive schema reset.

Migration integration tests create a session-scoped PostgreSQL cluster in a
unique directory under the system temporary directory. The fixture starts it
on loopback at a selected port, constructs its own administrator DSN, and
verifies that the connected server reports the fixture's data directory. It
then creates a uniquely named database inside that cluster and supplies the
fixture-generated DSN to the tests, including through
`AGENTSENTINEL_TEST_DATABASE_URL` where needed. Caller-provided PostgreSQL DSN
environment variables do not select the test target.

The fixture's temporary cluster and databases are separate from the user's
persistent `agentsentinel` database. Cleanup is scoped to databases successfully
created by the fixture and to its temporary cluster; it does not intentionally
connect to or drop an arbitrary externally supplied or persistent database.
Cleanup can fail: for example, if stopping the cluster raises an error, removal
of its temporary directory may not be reached. A cleanup failure is surfaced
and may require inspection of the fixture-owned temporary resources.

The foundation places the payment, approval, outbox, and audit tables in the connection's current schema so a test can isolate them with `search_path`. For this foundation, those tables share one database because the outbox must commit with payment aggregates. The production decision to separate the audit chain into another schema/database, and ownership of its external checkpoint, remains open. This is a schema foundation only; it does not add a PostgreSQL repository, runtime connection path, data migration, or cutover.