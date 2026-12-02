from __future__ import annotations

import os
import hashlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
pytest.importorskip("alembic")
pytest.importorskip("sqlalchemy")

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.engine import Connection, make_url

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_TABLES = {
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


def _validate_disposable_cluster_metadata(
    *,
    admin_database: str,
    data_directory: str,
    temporary_directory: str,
    other_databases: tuple[str, ...],
    other_roles: tuple[str, ...],
    can_create_database: bool,
    can_create_roles: bool,
) -> None:
    if admin_database != "postgres":
        raise RuntimeError(
            "PostgreSQL migration tests require an administrator DSN to the "
            "fresh cluster's postgres maintenance database."
        )
    temp_root = Path(temporary_directory).resolve()
    cluster_path = Path(data_directory).resolve()
    if cluster_path == temp_root or not cluster_path.is_relative_to(temp_root):
        raise RuntimeError(
            "PostgreSQL migration tests require a cluster data directory "
            "inside the system temporary directory."
        )
    if other_databases:
        raise RuntimeError(
            "PostgreSQL migration tests refuse a cluster containing other "
            f"databases: {sorted(other_databases)!r}."
        )
    if other_roles:
        raise RuntimeError(
            "PostgreSQL migration tests refuse a cluster containing other "
            f"roles: {sorted(other_roles)!r}."
        )
    if not can_create_database or not can_create_roles:
        raise RuntimeError(
            "PostgreSQL migration tests require an administrator that can "
            "create disposable databases and test roles."
        )


def _list_other_databases(connection: Connection) -> tuple[str, ...]:
    return tuple(
        connection.execute(
            text(
                """
                SELECT datname FROM pg_catalog.pg_database
                WHERE NOT datistemplate
                  AND datname <> current_database()
                ORDER BY datname
                """
            )
        ).scalars()
    )


def _postgres_binary_paths() -> tuple[Path, Path]:
    executable_suffix = ".exe" if os.name == "nt" else ""
    configured_bin = os.environ.get("AGENTSENTINEL_POSTGRES_BIN")
    if configured_bin:
        bin_directory = Path(configured_bin).expanduser().resolve()
    else:
        initdb_path = shutil.which("initdb")
        postgres_path = None if initdb_path else shutil.which("postgres")
        executable_path = initdb_path or postgres_path
        if executable_path is None:
            raise RuntimeError(
                "Could not locate PostgreSQL binaries. Set "
                "AGENTSENTINEL_POSTGRES_BIN to the PostgreSQL bin directory "
                "(for example, E:\\postgresinstall\\bin) or add initdb to PATH."
            )
        bin_directory = Path(executable_path).resolve().parent

    initdb = bin_directory / f"initdb{executable_suffix}"
    pg_ctl = bin_directory / f"pg_ctl{executable_suffix}"
    postgres = bin_directory / f"postgres{executable_suffix}"
    missing = [
        path.name for path in (initdb, pg_ctl, postgres) if not path.is_file()
    ]
    if missing:
        raise RuntimeError(
            f"PostgreSQL bin directory {str(bin_directory)!r} is missing required "
            f"binary/binaries: {', '.join(missing)}."
        )
    return initdb, pg_ctl


@pytest.mark.parametrize("discovery", ("configured_bin", "postgres_on_path"))
def test_postgres_binary_paths_use_one_deterministic_bin_directory(
    tmp_path,
    monkeypatch,
    discovery,
):
    bin_directory = tmp_path / "postgres-bin"
    bin_directory.mkdir()
    executable_suffix = ".exe" if os.name == "nt" else ""
    for binary in ("initdb", "pg_ctl", "postgres"):
        (bin_directory / f"{binary}{executable_suffix}").write_text(
            "test binary placeholder",
            encoding="utf-8",
        )

    if discovery == "configured_bin":
        monkeypatch.setenv("AGENTSENTINEL_POSTGRES_BIN", str(bin_directory))
        monkeypatch.setattr(shutil, "which", lambda _: None)
    else:
        monkeypatch.delenv("AGENTSENTINEL_POSTGRES_BIN", raising=False)
        monkeypatch.setattr(
            shutil,
            "which",
            lambda name: (
                str(bin_directory / f"postgres{executable_suffix}")
                if name == "postgres"
                else None
            ),
        )

    initdb, pg_ctl = _postgres_binary_paths()

    assert initdb == bin_directory / f"initdb{executable_suffix}"
    assert pg_ctl == bin_directory / f"pg_ctl{executable_suffix}"


def test_postgres_binary_paths_reports_missing_required_binary(
    tmp_path,
    monkeypatch,
):
    bin_directory = tmp_path / "incomplete-postgres-bin"
    bin_directory.mkdir()
    monkeypatch.setenv("AGENTSENTINEL_POSTGRES_BIN", str(bin_directory))

    with pytest.raises(RuntimeError, match="missing required binary"):
        _postgres_binary_paths()


def _available_local_port() -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
        if port != 5432:
            return port


def _pg_ctl_status(pg_ctl: Path, data_directory: Path) -> int:
    result = subprocess.run(
        [str(pg_ctl), "-D", str(data_directory), "status"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode not in (0, 3):
        raise RuntimeError(
            "Could not determine whether the fixture-owned PostgreSQL cluster "
            f"is running: {result.stderr.strip() or result.stdout.strip()}."
        )
    return result.returncode


def _stop_postgres_cluster(pg_ctl: Path, data_directory: Path) -> None:
    if _pg_ctl_status(pg_ctl, data_directory) == 0:
        subprocess.run(
            [
                str(pg_ctl),
                "-D",
                str(data_directory),
                "-m",
                "fast",
                "-w",
                "-t",
                "60",
                "stop",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=90,
        )
    if _pg_ctl_status(pg_ctl, data_directory) == 0:
        raise RuntimeError(
            f"Fixture-owned PostgreSQL cluster did not stop: {data_directory}."
        )


@contextmanager
def _temporary_postgres_cluster():
    initdb, pg_ctl = _postgres_binary_paths()
    cluster_directory = Path(
        tempfile.mkdtemp(prefix="agentsentinel-postgres-test-")
    ).resolve()
    data_directory = cluster_directory / "data"
    temporary_directory = Path(tempfile.gettempdir()).resolve()
    if cluster_directory.parent != temporary_directory:
        shutil.rmtree(cluster_directory)
        raise RuntimeError(
            "The fixture-owned PostgreSQL cluster directory must be created "
            "directly inside the system temporary directory."
        )

    initialized = False
    try:
        subprocess.run(
            [
                str(initdb),
                "-D",
                str(data_directory),
                "-U",
                "postgres",
                "--auth-local=trust",
                "--auth-host=trust",
                "--no-instructions",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=180,
        )
        initialized = True
        port = _available_local_port()
        log_path = cluster_directory / "postgres.log"
        try:
            subprocess.run(
                [
                    str(pg_ctl),
                    "-D",
                    str(data_directory),
                    "-o",
                    f"-h 127.0.0.1 -p {port}",
                    "-l",
                    str(log_path),
                    "-w",
                    "-t",
                    "60",
                    "start",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=90,
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                "Could not start fixture-owned PostgreSQL cluster; "
                f"inspect {log_path}."
            ) from error

        admin_url = make_url(
            f"postgresql+psycopg://postgres@127.0.0.1:{port}/postgres"
        )
        admin_engine = create_engine(admin_url, pool_pre_ping=True)
        try:
            with admin_engine.connect() as connection:
                identity = connection.execute(
                    text(
                        """
                        SELECT current_database() AS database_name,
                               current_setting('data_directory') AS data_directory,
                               current_setting('server_version') AS server_version,
                               role.rolcreatedb, role.rolcreaterole, role.rolsuper
                        FROM pg_catalog.pg_roles AS role
                        WHERE role.rolname = current_user
                        """
                    )
                ).mappings().one()
                if Path(identity["data_directory"]).resolve() != data_directory.resolve():
                    raise RuntimeError(
                        "PostgreSQL connection did not reach the fixture-owned "
                        "cluster data directory."
                    )
                other_databases = _list_other_databases(connection)
                other_roles = tuple(
                    connection.execute(
                        text(
                            """
                            SELECT rolname FROM pg_catalog.pg_roles
                            WHERE rolname <> current_user
                              AND left(rolname, 3) <> 'pg_'
                            ORDER BY rolname
                            """
                        )
                    ).scalars()
                )
                _validate_disposable_cluster_metadata(
                    admin_database=identity["database_name"],
                    data_directory=identity["data_directory"],
                    temporary_directory=str(temporary_directory),
                    other_databases=other_databases,
                    other_roles=other_roles,
                    can_create_database=(
                        identity["rolcreatedb"] or identity["rolsuper"]
                    ),
                    can_create_roles=(
                        identity["rolcreaterole"] or identity["rolsuper"]
                    ),
                )
                print(
                    "Fixture-owned PostgreSQL cluster: "
                    f"version={identity['server_version']}, "
                    f"port={port}, "
                    f"cluster_directory={cluster_directory}, "
                    f"data_directory={identity['data_directory']}"
                )
        finally:
            admin_engine.dispose()

        yield admin_url
    finally:
        if initialized:
            _stop_postgres_cluster(pg_ctl, data_directory)
        shutil.rmtree(cluster_directory)


def _drop_owned_database(admin_engine, database_name: str) -> None:
    quoted_database = admin_engine.dialect.identifier_preparer.quote(database_name)
    with admin_engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as connection:
        connection.execute(
            text(
                """
                SELECT pg_catalog.pg_terminate_backend(pid)
                FROM pg_catalog.pg_stat_activity
                WHERE datname = :database_name
                  AND pid <> pg_catalog.pg_backend_pid()
                """
            ),
            {"database_name": database_name},
        )
        connection.exec_driver_sql(f"DROP DATABASE {quoted_database}")


@contextmanager
def _created_database(admin_engine, database_name: str):
    quoted_database = admin_engine.dialect.identifier_preparer.quote(database_name)
    created = False
    try:
        with admin_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            connection.exec_driver_sql(
                f"CREATE DATABASE {quoted_database} TEMPLATE template0"
            )
            created = True
        yield database_name
    finally:
        if created:
            _drop_owned_database(admin_engine, database_name)


@pytest.mark.parametrize(
    ("metadata", "message"),
    (
        (
            {
                "admin_database": "postgres",
                "data_directory": str(Path(tempfile.gettempdir()).parent / "postgres"),
                "other_databases": (),
                "other_roles": (),
            },
            "inside the system temporary directory",
        ),
        (
            {
                "admin_database": "postgres",
                "data_directory": str(Path(tempfile.gettempdir()) / "postgres"),
                "other_databases": ("agentsentinel",),
                "other_roles": (),
            },
            "containing other databases",
        ),
        (
            {
                "admin_database": "postgres",
                "data_directory": str(Path(tempfile.gettempdir()) / "postgres"),
                "other_databases": (),
                "other_roles": ("agentsentinel_owner",),
            },
            "containing other roles",
        ),
    ),
)
def test_disposable_cluster_guard_rejects_non_disposable_targets(metadata, message):
    with pytest.raises(RuntimeError, match=message):
        _validate_disposable_cluster_metadata(
            temporary_directory=tempfile.gettempdir(),
            can_create_database=True,
            can_create_roles=True,
            **metadata,
        )


def test_disposable_cluster_guard_rejects_disabled_non_template_database(
    disposable_postgres_database,
):
    disposable_url = make_url(disposable_postgres_database)
    admin_url = disposable_url.set(database="postgres")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    disabled_database = f"agentsentinel_disabled_{uuid.uuid4().hex}"
    try:
        with _created_database(admin_engine, disabled_database):
            quoted_database = admin_engine.dialect.identifier_preparer.quote(
                disabled_database
            )
            with admin_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                connection.exec_driver_sql(
                    f"ALTER DATABASE {quoted_database} ALLOW_CONNECTIONS false"
                )

            with admin_engine.connect() as connection:
                assert connection.scalar(
                    text(
                        "SELECT datallowconn FROM pg_catalog.pg_database "
                        "WHERE datname = :database"
                    ),
                    {"database": disabled_database},
                ) is False
                other_databases = tuple(
                    database
                    for database in _list_other_databases(connection)
                    if database != disposable_url.database
                )
                assert other_databases == (disabled_database,)

                with pytest.raises(RuntimeError, match="containing other databases"):
                    _validate_disposable_cluster_metadata(
                        admin_database="postgres",
                        data_directory=connection.scalar(
                            text("SELECT current_setting('data_directory')")
                        ),
                        temporary_directory=tempfile.gettempdir(),
                        other_databases=other_databases,
                        other_roles=(),
                        can_create_database=True,
                        can_create_roles=True,
                    )
    finally:
        admin_engine.dispose()


def test_failed_database_creation_does_not_drop_existing_database(
    disposable_postgres_database,
):
    admin_url = make_url(disposable_postgres_database).set(database="postgres")
    admin_engine = create_engine(admin_url, pool_pre_ping=True)
    database_name = f"agentsentinel_creation_failure_{uuid.uuid4().hex}"
    quoted_database = admin_engine.dialect.identifier_preparer.quote(database_name)
    created_by_test = False

    try:
        with admin_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            connection.exec_driver_sql(
                f"CREATE DATABASE {quoted_database} TEMPLATE template0"
            )
            created_by_test = True

        with pytest.raises(DBAPIError):
            with _created_database(admin_engine, database_name):
                pytest.fail("A duplicate database name must not be created.")

        with admin_engine.connect() as connection:
            assert connection.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_database "
                    "WHERE datname = :database)"
                ),
                {"database": database_name},
            )
    finally:
        if created_by_test:
            _drop_owned_database(admin_engine, database_name)
        admin_engine.dispose()


@pytest.mark.parametrize(
    "failure_stage",
    ("initdb", "start", "start_after_server"),
)
def test_temporary_cluster_failure_cleans_only_owned_directory(
    tmp_path,
    monkeypatch,
    failure_stage,
):
    cluster_directory = Path(tempfile.mkdtemp(prefix="agentsentinel-failure-test-"))
    data_directory = cluster_directory / "data"
    initdb = tmp_path / "bin" / ("initdb.exe" if os.name == "nt" else "initdb")
    pg_ctl = tmp_path / "bin" / ("pg_ctl.exe" if os.name == "nt" else "pg_ctl")
    monkeypatch.setattr(
        sys.modules[__name__],
        "_postgres_binary_paths",
        lambda: (initdb, pg_ctl),
    )
    monkeypatch.setattr(
        sys.modules[__name__],
        "_available_local_port",
        lambda: 55443,
    )
    monkeypatch.setattr(
        tempfile,
        "mkdtemp",
        lambda prefix: str(cluster_directory),
    )
    calls = []
    server_running = False

    def fake_run(arguments, **kwargs):
        nonlocal server_running
        arguments = [str(argument) for argument in arguments]
        calls.append(arguments)
        if Path(arguments[0]).name.startswith("initdb"):
            data_directory.mkdir()
            if failure_stage == "initdb":
                raise subprocess.CalledProcessError(1, arguments, stderr="initdb failed")
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")
        if arguments[-1] == "start":
            server_running = failure_stage == "start_after_server"
            raise subprocess.CalledProcessError(1, arguments, stderr="startup failed")
        if arguments[-1] == "stop":
            assert server_running
            server_running = False
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")
        if arguments[-1] == "status":
            return subprocess.CompletedProcess(
                arguments,
                0 if server_running else 3,
                stdout="",
                stderr="",
            )
        raise AssertionError(f"Unexpected PostgreSQL command: {arguments!r}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    expected_exception = (
        subprocess.CalledProcessError
        if failure_stage == "initdb"
        else RuntimeError
    )
    with pytest.raises(expected_exception):
        with _temporary_postgres_cluster():
            pytest.fail("The simulated cluster failure should prevent yielding.")

    assert not cluster_directory.exists()
    pg_ctl_calls = [call for call in calls if Path(call[0]).name.startswith("pg_ctl")]
    if failure_stage == "initdb":
        assert pg_ctl_calls == []
    elif failure_stage == "start":
        assert any(call[-1] == "status" for call in pg_ctl_calls)
        assert not any(call[-1] == "stop" for call in pg_ctl_calls)
    else:
        assert any(call[-1] == "status" for call in pg_ctl_calls)
        assert any(call[-1] == "stop" for call in pg_ctl_calls)


@pytest.fixture(scope="session")
def disposable_postgres_database():
    with _temporary_postgres_cluster() as admin_url:
        admin_engine = create_engine(admin_url, pool_pre_ping=True)
        database_name = f"agentsentinel_phase23_{uuid.uuid4().hex}"
        try:
            with _created_database(admin_engine, database_name):
                yield admin_url.set(database=database_name).render_as_string(
                    hide_password=False
                )
        finally:
            admin_engine.dispose()


@pytest.fixture
def isolated_postgres_schema(disposable_postgres_database, monkeypatch):
    dsn = disposable_postgres_database
    monkeypatch.setenv("AGENTSENTINEL_TEST_DATABASE_URL", dsn)
    database_name = make_url(dsn).database
    engine = create_engine(dsn, pool_pre_ping=True)
    schema = f"agentsentinel_migration_test_{uuid.uuid4().hex}"
    suffix = uuid.uuid4().hex
    owner_role = f"agentsentinel_owner_{suffix}"
    runtime_role = f"agentsentinel_runtime_{suffix}"
    migration_role = f"agentsentinel_migrator_{suffix}"
    application_role = f"agentsentinel_application_{suffix}"
    quoted_database = engine.dialect.identifier_preparer.quote(database_name)
    quoted_schema = engine.dialect.identifier_preparer.quote(schema)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"REVOKE CREATE, TEMPORARY ON DATABASE {quoted_database} FROM PUBLIC"
        )
        connection.exec_driver_sql("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        connection.exec_driver_sql(
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC"
        )
        connection.exec_driver_sql(
            "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC"
        )
        connection.exec_driver_sql(
            "REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC"
        )
        connection.exec_driver_sql(
            f'CREATE ROLE "{owner_role}" NOLOGIN NOSUPERUSER NOCREATEDB '
            "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        )
        connection.exec_driver_sql(
            f'CREATE ROLE "{runtime_role}" NOLOGIN NOSUPERUSER NOCREATEDB '
            "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        )
        connection.exec_driver_sql(
            f'CREATE ROLE "{migration_role}" LOGIN INHERIT NOSUPERUSER '
            "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        )
        connection.exec_driver_sql(
            f'CREATE ROLE "{application_role}" LOGIN INHERIT NOSUPERUSER '
            "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        )
        connection.exec_driver_sql(
            f'GRANT "{owner_role}" TO "{migration_role}"'
        )
        connection.exec_driver_sql(
            f'GRANT "{runtime_role}" TO "{application_role}"'
        )
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}" AUTHORIZATION "{owner_role}"')
        connection.exec_driver_sql(f'REVOKE ALL ON SCHEMA "{schema}" FROM PUBLIC')
        connection.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{schema}" TO "{runtime_role}"')
        connection.exec_driver_sql(
            f'ALTER ROLE "{application_role}" IN DATABASE {quoted_database} '
            f'SET search_path TO pg_catalog, {quoted_schema}'
        )
        connection.exec_driver_sql(
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA "{schema}" '
            f'REVOKE ALL ON TABLES FROM PUBLIC, "{runtime_role}"'
        )
        connection.exec_driver_sql(
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA "{schema}" '
            f'REVOKE ALL ON SEQUENCES FROM PUBLIC, "{runtime_role}"'
        )
        connection.exec_driver_sql(
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" '
            f'REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC, "{runtime_role}"'
        )
        connection.exec_driver_sql(
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_role}" IN SCHEMA "{schema}" '
            f'REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC, "{runtime_role}"'
        )

    connection = engine.connect()
    connection.exec_driver_sql(f'SET search_path TO "{schema}"')
    connection.exec_driver_sql(f'SET ROLE "{owner_role}"')
    connection.commit()
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    config.attributes["version_table_schema"] = schema
    config.attributes["migration_owner_role"] = owner_role
    config.attributes["migration_login_role"] = migration_role
    config.attributes["runtime_role"] = runtime_role
    runtime_url = make_url(dsn).set(username=application_role, password=None)
    config.attributes["application_dsn"] = runtime_url.render_as_string(
        hide_password=True
    )
    config.attributes["application_role"] = application_role

    try:
        yield config, connection, schema, owner_role, runtime_role
    finally:
        if connection.in_transaction():
            connection.rollback()
        connection.close()
        if schema.startswith("agentsentinel_migration_test_"):
            with engine.begin() as cleanup:
                cleanup.exec_driver_sql("RESET ROLE")
                cleanup.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
                cleanup.exec_driver_sql(
                    f'REVOKE "{runtime_role}" FROM "{application_role}"'
                )
                cleanup.exec_driver_sql(
                    f'REVOKE "{owner_role}" FROM "{migration_role}"'
                )
                cleanup.exec_driver_sql(f'REVOKE "{owner_role}" FROM "{runtime_role}"')
                cleanup.exec_driver_sql(f'DROP OWNED BY "{application_role}"')
                cleanup.exec_driver_sql(f'DROP OWNED BY "{runtime_role}"')
                cleanup.exec_driver_sql(f'DROP OWNED BY "{migration_role}"')
                cleanup.exec_driver_sql(f'DROP OWNED BY "{owner_role}"')
                cleanup.exec_driver_sql(f'DROP ROLE "{application_role}"')
                cleanup.exec_driver_sql(f'DROP ROLE "{runtime_role}"')
                cleanup.exec_driver_sql(f'DROP ROLE "{migration_role}"')
                cleanup.exec_driver_sql(f'DROP ROLE "{owner_role}"')
                cleanup.exec_driver_sql(
                    f"REVOKE CREATE, TEMPORARY ON DATABASE {quoted_database} FROM PUBLIC"
                )
                cleanup.exec_driver_sql("REVOKE ALL ON SCHEMA public FROM PUBLIC")
                cleanup.exec_driver_sql(
                    "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC"
                )
                cleanup.exec_driver_sql(
                    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC"
                )
                cleanup.exec_driver_sql(
                    "REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC"
                )
        engine.dispose()


@contextmanager
def _runtime_connection(config: Config):
    engine = create_engine(config.attributes["application_dsn"], pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def _call_claim(
    connection: Connection,
    schema: str,
    *,
    owner: str,
    lease_seconds: int = 60,
    batch_size: int = 10,
) -> list[dict[str, object]]:
    rows = connection.execute(
        text(
            f'SELECT * FROM "{schema}".claim_payment_audit_outbox('
            ":owner, :lease_seconds, :batch_size)"
        ),
        {
            "owner": owner,
            "lease_seconds": lease_seconds,
            "batch_size": batch_size,
        },
    ).mappings().all()
    connection.commit()
    return [dict(row) for row in rows]


def _call_acknowledge(
    connection: Connection,
    schema: str,
    *,
    event_id: str,
    owner: str,
    generation: int,
) -> bool:
    acknowledged = connection.scalar(
        text(
            f'SELECT "{schema}".acknowledge_payment_audit_outbox('
            ":event_id, :owner, :generation)"
        ),
        {"event_id": event_id, "owner": owner, "generation": generation},
    )
    connection.commit()
    return bool(acknowledged)


def _migration_version(connection: Connection) -> str | None:
    return connection.scalar(text("SELECT version_num FROM alembic_version"))


def _valid_operation_values(**overrides) -> dict[str, object]:
    values: dict[str, object] = {
        "operation_id": "migration_operation_001",
        "fingerprint": "a" * 64,
        "provider_mode": "MOCK",
        "principal_id": "migration_principal",
        "scope_id": "migration_scope",
        "intent_id": "migration_intent_001",
        "merchant_id": "MIGRATIONMERCHANT",
        "amount_minor": 100,
        "currency": "USD",
        "action": "create_order",
        "target_order_id": None,
        "authorization_id": None,
        "state": "RESERVED",
        "dispatch_state": "NOT_DISPATCHED",
        "updated_at": "2026-11-29T12:00:00+00:00",
    }
    values.update(overrides)
    return values


def _insert_operation(connection: Connection, **overrides) -> None:
    values = _valid_operation_values(**overrides)
    connection.execute(
        text(
            """INSERT INTO payment_operations (
                operation_id, fingerprint, provider_mode, principal_id, scope_id,
                intent_id, merchant_id, amount_minor, currency, action,
                target_order_id, authorization_id, state, dispatch_state, updated_at
            ) VALUES (
                :operation_id, :fingerprint, :provider_mode, :principal_id, :scope_id,
                :intent_id, :merchant_id, :amount_minor, :currency, :action,
                :target_order_id, :authorization_id, :state, :dispatch_state, :updated_at
            )"""
        ),
        values,
    )


def _insert_outbox_event(connection: Connection, event_id: str) -> None:
    canonical_event = json.dumps(
        {"event_id": event_id, "event_type": "PAYMENT_COMPLETED"},
        sort_keys=True,
        separators=(",", ":"),
    )
    connection.execute(
        text(
            """INSERT INTO payment_audit_outbox (
                event_id, dedupe_key, aggregate_type, aggregate_id,
                transition_version, event_ordinal, event_type, canonical_event
            ) VALUES (
                :event_id, :dedupe_key, 'payment_operation', :aggregate_id,
                1, 0, 'PAYMENT_COMPLETED', :canonical_event
            )"""
        ),
        {
            "event_id": event_id,
            "dedupe_key": f"payment_operation:{event_id}:1:0",
            "aggregate_id": event_id,
            "canonical_event": canonical_event,
        },
    )


def test_empty_schema_migrates_and_rerun_is_safe(isolated_postgres_schema):
    config, connection, schema, _, _ = isolated_postgres_schema

    command.upgrade(config, "head")
    assert _migration_version(connection) == "p241_0003"
    assert EXPECTED_TABLES <= set(inspect(connection).get_table_names(schema=schema))
    assert connection.execute(
        text("SELECT enabled, transition_version FROM payment_kill_switch")
    ).one() == (False, 0)
    assert connection.execute(
        text("SELECT current_sequence, current_hash FROM payment_audit_head")
    ).one() == (0, "0" * 64)
    assert connection.execute(
        text(
            "SELECT revision, initialized FROM agentsentinel_schema_contract "
            "WHERE contract_key='catalog'"
        )
    ).one() == ("p241_0003", True)

    before = set(inspect(connection).get_table_names(schema=schema))
    command.upgrade(config, "head")
    after = set(inspect(connection).get_table_names(schema=schema))
    assert after == before
    assert _migration_version(connection) == "p241_0003"


def test_alembic_cli_uses_explicit_dsn_and_current_schema(isolated_postgres_schema):
    config, connection, schema, owner_role, runtime_role = isolated_postgres_schema
    environment = os.environ.copy()
    migration_url = make_url(
        environment["AGENTSENTINEL_TEST_DATABASE_URL"]
    ).set(username=config.attributes["migration_login_role"], password=None)
    environment["AGENTSENTINEL_POSTGRES_DSN"] = migration_url.render_as_string(
        hide_password=False
    )
    environment["AGENTSENTINEL_POSTGRES_OWNER_ROLE"] = owner_role
    environment["AGENTSENTINEL_POSTGRES_RUNTIME_ROLE"] = runtime_role
    environment["AGENTSENTINEL_POSTGRES_SCHEMA"] = schema

    arguments = [
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(ROOT / "alembic.ini"),
        "upgrade",
        "head",
    ]
    result = subprocess.run(
        arguments,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    connection.commit()
    version_tables = connection.execute(
        text(
            "SELECT schemaname, tablename FROM pg_tables "
            "WHERE tablename='alembic_version' ORDER BY schemaname"
        )
    ).all()
    assert (schema, "alembic_version") in version_tables, version_tables
    assert connection.scalar(
        text(f'SELECT version_num FROM "{schema}".alembic_version')
    ) == "p241_0003"
    assert connection.execute(
        text(
            "SELECT revision, initialized FROM agentsentinel_schema_contract "
            "WHERE contract_key='catalog'"
        )
    ).one() == ("p241_0003", True)
    assert EXPECTED_TABLES <= set(inspect(connection).get_table_names(schema=schema))
    connection.commit()

    rerun = subprocess.run(
        arguments,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rerun.returncode == 0, rerun.stderr


def test_required_constraints_and_partial_indexes_exist(isolated_postgres_schema):
    config, connection, schema, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    inspector = inspect(connection)

    operation_checks = {
        item["name"] for item in inspector.get_check_constraints("payment_operations", schema=schema)
    }
    assert "ck_payment_operations_amount_minor" in operation_checks
    assert "ck_payment_operations_state" in operation_checks
    assert "ck_payment_operations_terminal_dispatch" in operation_checks

    operation_foreign_keys = inspector.get_foreign_keys("payment_operations", schema=schema)
    assert any(
        foreign_key["constrained_columns"] == ["authorization_id", "operation_id"]
        and foreign_key["referred_columns"] == ["authorization_id", "operation_id"]
        and foreign_key["referred_table"] == "payment_authorizations"
        for foreign_key in operation_foreign_keys
    )
    authorization_foreign_keys = inspector.get_foreign_keys("payment_authorizations", schema=schema)
    assert any(
        foreign_key["constrained_columns"] == ["approval_id"]
        and foreign_key["referred_table"] == "payment_approvals"
        for foreign_key in authorization_foreign_keys
    )
    operation_uniques = {
        item["name"] for item in inspector.get_unique_constraints("payment_operations", schema=schema)
    }
    assert "uq_payment_operations_authorization_id" in operation_uniques

    indexes = {
        row[0]
        for row in connection.execute(
            text("SELECT indexname FROM pg_indexes WHERE schemaname = :schema"),
            {"schema": schema},
        )
    }
    assert "ix_payment_audit_outbox_pending" in indexes
    assert "ix_payment_audit_outbox_expired_lease" in indexes
    assert "ix_payment_operations_recovery" in indexes


def test_applied_revision_with_missing_schema_object_fails_safely(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with connection.begin():
        connection.exec_driver_sql("DROP INDEX ix_payment_operations_recovery")

    with pytest.raises(RuntimeError, match="schema is inconsistent"):
        command.upgrade(config, "head")

    assert _migration_version(connection) == "p241_0003"


def test_postgres_rejects_invalid_payment_state_and_money(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    invalid_rows = (
        {"amount_minor": 0},
        {"currency": "GBP"},
        {"currency": "JPY", "amount_minor": 1_000_000_000},
        {"state": "INVALID_STATE"},
        {"state": "COMPLETED", "dispatch_state": "NOT_DISPATCHED"},
    )
    for index, overrides in enumerate(invalid_rows):
        with pytest.raises(IntegrityError):
            with connection.begin():
                _insert_operation(connection, operation_id=f"migration_invalid_{index}", **overrides)


def test_json_money_payloads_use_minor_units_and_match_columns(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with pytest.raises(IntegrityError):
        with connection.begin():
            connection.execute(
                text(
                    """INSERT INTO payment_api_idempotency (
                        key_digest, request_fingerprint, operation_id, intent_id, trace_id,
                        canonical_request_json, provider_mode, state, lease_owner,
                        lease_expires_at, created_at
                    ) VALUES (
                        :key_digest, :fingerprint, 'api_operation_invalid_money',
                        'api_intent_invalid_money', 'api_trace_invalid_money',
                        '{"amount":"1.00","currency":"USD"}', 'MOCK', 'IN_PROGRESS',
                        'migration_worker', '2026-11-29T12:05:00+00:00',
                        '2026-11-29T12:00:00+00:00'
                    )"""
                ),
                {"key_digest": "c" * 64, "fingerprint": "d" * 64},
            )

    with connection.begin():
        connection.execute(
            text(
                """INSERT INTO payment_api_idempotency (
                    key_digest, request_fingerprint, operation_id, intent_id, trace_id,
                    canonical_request_json, provider_mode, state, lease_owner,
                    lease_expires_at, created_at
                ) VALUES (
                    :key_digest, :fingerprint, 'api_operation_valid_money',
                    'api_intent_valid_money', 'api_trace_valid_money',
                    :canonical_request, 'MOCK', 'IN_PROGRESS',
                    'migration_worker', '2026-11-29T12:05:00+00:00',
                    '2026-11-29T12:00:00+00:00'
                )"""
            ),
            {
                "key_digest": "e" * 64,
                "fingerprint": "f" * 64,
                "canonical_request": '{"amount_minor":100,"currency":"USD"}',
            },
        )

    with pytest.raises(IntegrityError):
        with connection.begin():
            connection.execute(
                text(
                    """INSERT INTO payment_approvals (
                        approval_id, operation_id, trace_id, intent_id, principal_id,
                        scope_id, action, provider_mode, merchant_id, amount_minor,
                        currency, request_fingerprint, intent_snapshot, created_at,
                        expires_at, status
                    ) VALUES (
                        'approval_invalid_money', 'operation_invalid_money', 'trace_invalid_money',
                        'intent_invalid_money', 'principal', 'scope', 'create_order', 'MOCK',
                        'MIGRATIONMERCHANT', 100, 'USD', :fingerprint,
                        '{"money":{"amount":"1.00","currency":"USD"}}',
                        '2026-11-29T12:00:00+00:00', '2026-11-29T12:05:00+00:00', 'PENDING'
                    )"""
                ),
                {"fingerprint": "a" * 64},
            )

    with connection.begin():
        connection.execute(
            text(
                """INSERT INTO payment_approvals (
                    approval_id, operation_id, trace_id, intent_id, principal_id,
                    scope_id, action, provider_mode, merchant_id, amount_minor,
                    currency, request_fingerprint, intent_snapshot, created_at,
                    expires_at, status
                ) VALUES (
                    'approval_valid_money', 'operation_valid_money', 'trace_valid_money',
                    'intent_valid_money', 'principal', 'scope', 'create_order', 'MOCK',
                    'MIGRATIONMERCHANT', 100, 'USD', :fingerprint,
                    :snapshot,
                    '2026-11-29T12:00:00+00:00', '2026-11-29T12:05:00+00:00', 'PENDING'
                )"""
            ),
            {
                "fingerprint": "b" * 64,
                "snapshot": '{"money":{"amount_minor":100,"currency":"USD"}}',
            },
        )

    with pytest.raises(IntegrityError):
        with connection.begin():
            connection.execute(
                text(
                    """INSERT INTO payment_events (event_id, canonical_event)
                    VALUES (
                        'evt_legacy_money',
                        '{"event_id":"evt_legacy_money","amount_text":"1.00","currency":"USD"}'
                    )"""
                )
            )
            connection.commit()

    with connection.begin():
        _insert_valid_audit_record(
            connection,
            amount_minor=100,
            currency="USD",
        )


def test_kill_switch_and_audit_head_singletons_are_protected(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    "UPDATE payment_kill_switch SET enabled=true, transition_version=0 "
                    "WHERE key='payment_kill_switch'"
                )
            )

    with connection.begin():
        connection.execute(
            text(
                "UPDATE payment_kill_switch SET enabled=true, transition_version=1 "
                "WHERE key='payment_kill_switch'"
            )
        )

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    "UPDATE payment_kill_switch SET transition_version=2 "
                    "WHERE key='payment_kill_switch'"
                )
            )

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text("DELETE FROM payment_kill_switch WHERE key='payment_kill_switch'")
            )

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text("DELETE FROM payment_audit_head WHERE head_key='payment_audit'")
            )


def test_outbox_claim_generation_fences_stale_ack_and_payload_is_immutable(
    isolated_postgres_schema,
):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    event_id = "evt_migration_outbox_001"
    canonical_event = '{"event_id":"evt_migration_outbox_001","event_type":"PAYMENT_COMPLETED"}'

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    """INSERT INTO payment_audit_outbox (
                        event_id, dedupe_key, aggregate_type, aggregate_id,
                        transition_version, event_ordinal, event_type, canonical_event,
                        published_at
                    ) VALUES (
                        :event_id, :dedupe_key, 'payment_operation', 'operation_001',
                        1, 0, 'PAYMENT_COMPLETED', :canonical_event, statement_timestamp()
                    )"""
                ),
                {
                    "event_id": "evt_migration_outbox_premature",
                    "dedupe_key": "payment_operation:operation_001:1:1",
                    "canonical_event": '{"event_id":"evt_migration_outbox_premature"}',
                },
            )

    with connection.begin():
        connection.execute(
            text(
                """INSERT INTO payment_audit_outbox (
                    event_id, dedupe_key, aggregate_type, aggregate_id,
                    transition_version, event_ordinal, event_type, canonical_event
                ) VALUES (
                    :event_id, :dedupe_key, 'payment_operation', 'operation_001',
                    1, 0, 'PAYMENT_COMPLETED', :canonical_event
                )"""
            ),
            {
                "event_id": event_id,
                "dedupe_key": "payment_operation:operation_001:1:0",
                "canonical_event": canonical_event,
            },
        )

    with connection.begin():
        result = connection.execute(
            text(
                """UPDATE payment_audit_outbox SET
                    lease_owner='stale_worker',
                    lease_expires_at=statement_timestamp() + interval '50 milliseconds',
                    lease_generation=1,
                    attempt_count=1
                WHERE event_id=:event_id"""
            ),
            {"event_id": event_id},
        )
        assert result.rowcount == 1

    time.sleep(0.08)
    with connection.begin():
        connection.execute(
            text(
                """UPDATE payment_audit_outbox SET
                    lease_owner='current_worker',
                    lease_expires_at=statement_timestamp() + interval '5 minutes',
                    lease_generation=2,
                    attempt_count=2
                WHERE event_id=:event_id"""
            ),
            {"event_id": event_id},
        )

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    """UPDATE payment_audit_outbox SET published_at=statement_timestamp(),
                        lease_owner='stale_worker'
                    WHERE event_id=:event_id"""
                ),
                {"event_id": event_id},
            )

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    "UPDATE payment_audit_outbox SET canonical_event=:payload WHERE event_id=:event_id"
                ),
                {
                    "event_id": event_id,
                    "payload": '{"event_id":"evt_migration_outbox_001","event_type":"TAMPERED"}',
                },
            )

    with connection.begin():
        connection.execute(
            text(
                "UPDATE payment_audit_outbox SET published_at=statement_timestamp() WHERE event_id=:event_id"
            ),
            {"event_id": event_id},
        )

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    """UPDATE payment_audit_outbox SET
                        lease_owner='new_worker',
                        lease_expires_at=statement_timestamp() + interval '5 minutes',
                        lease_generation=3,
                        attempt_count=3
                    WHERE event_id=:event_id"""
                ),
                {"event_id": event_id},
            )


def test_p21_data_survives_forward_hardening_migrations(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "p21_0001")
    connection.commit()

    with connection.begin():
        _insert_operation(connection, operation_id="p241_preserved_operation")
        _insert_outbox_event(connection, "evt_p241_preserved")

    command.upgrade(config, "head")
    assert _migration_version(connection) == "p241_0003"
    assert connection.scalar(
        text(
            "SELECT operation_id FROM payment_operations "
            "WHERE operation_id='p241_preserved_operation'"
        )
    ) == "p241_preserved_operation"
    assert connection.execute(
        text(
            "SELECT event_id, lease_generation, published_at "
            "FROM payment_audit_outbox WHERE event_id='evt_p241_preserved'"
        )
    ).one() == ("evt_p241_preserved", 0, None)


def test_p23_database_upgrades_without_losing_existing_rows(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "p23_0002")
    assert _migration_version(connection) == "p23_0002"
    assert connection.execute(
        text(
            "SELECT revision, initialized FROM agentsentinel_schema_contract "
            "WHERE contract_key='catalog'"
        )
    ).one() == ("p23_0002", True)
    connection.commit()

    with connection.begin():
        _insert_operation(connection, operation_id="p241_preserved_p23_operation")
        _insert_outbox_event(connection, "evt_p241_preserved_p23")

    command.upgrade(config, "head")
    assert _migration_version(connection) == "p241_0003"
    assert connection.scalar(
        text(
            "SELECT operation_id FROM payment_operations "
            "WHERE operation_id='p241_preserved_p23_operation'"
        )
    ) == "p241_preserved_p23_operation"
    assert connection.scalar(
        text(
            "SELECT event_id FROM payment_audit_outbox "
            "WHERE event_id='evt_p241_preserved_p23'"
        )
    ) == "evt_p241_preserved_p23"


def test_runtime_outbox_functions_enforce_generation_owner_and_expiry(
    isolated_postgres_schema,
):
    config, owner_connection, schema, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    owner_connection.commit()
    event_id = "evt_p241_fenced_ack"
    with owner_connection.begin():
        _insert_outbox_event(owner_connection, event_id)

    with _runtime_connection(config) as runtime_connection:
        assert runtime_connection.scalar(text("SELECT current_user")) == config.attributes[
            "application_role"
        ]
        assert runtime_connection.scalar(text("SELECT session_user")) == config.attributes[
            "application_role"
        ]

        first_claim = _call_claim(
            runtime_connection,
            schema,
            owner="shared_worker",
            lease_seconds=1,
            batch_size=1,
        )
        assert len(first_claim) == 1
        assert first_claim[0]["event_id"] == event_id
        assert first_claim[0]["lease_generation"] == 1

        assert not _call_acknowledge(
            runtime_connection,
            schema,
            event_id=event_id,
            owner="shared_worker",
            generation=99,
        )
        assert not _call_acknowledge(
            runtime_connection,
            schema,
            event_id=event_id,
            owner="different_worker",
            generation=1,
        )
        assert not _call_acknowledge(
            runtime_connection,
            schema,
            event_id="evt_p241_nonexistent",
            owner="shared_worker",
            generation=1,
        )

        time.sleep(1.1)
        second_claim = _call_claim(
            runtime_connection,
            schema,
            owner="shared_worker",
            lease_seconds=1,
            batch_size=1,
        )
        assert len(second_claim) == 1
        assert second_claim[0]["lease_generation"] == 2
        assert second_claim[0]["lease_owner"] == "shared_worker"

        assert not _call_acknowledge(
            runtime_connection,
            schema,
            event_id=event_id,
            owner="shared_worker",
            generation=1,
        )
        time.sleep(1.1)
        assert not _call_acknowledge(
            runtime_connection,
            schema,
            event_id=event_id,
            owner="shared_worker",
            generation=2,
        )

        third_claim = _call_claim(
            runtime_connection,
            schema,
            owner="shared_worker",
            lease_seconds=60,
            batch_size=1,
        )
        assert len(third_claim) == 1
        assert third_claim[0]["lease_generation"] == 3
        assert _call_acknowledge(
            runtime_connection,
            schema,
            event_id=event_id,
            owner="shared_worker",
            generation=3,
        )
        published_at = owner_connection.scalar(
            text(
                f'SELECT published_at FROM "{schema}".payment_audit_outbox '
                "WHERE event_id=:event_id"
            ),
            {"event_id": event_id},
        )
        owner_connection.commit()
        assert published_at is not None
        assert not _call_acknowledge(
            runtime_connection,
            schema,
            event_id=event_id,
            owner="shared_worker",
            generation=3,
        )
        assert owner_connection.scalar(
            text(
                f'SELECT published_at FROM "{schema}".payment_audit_outbox '
                "WHERE event_id=:event_id"
            ),
            {"event_id": event_id},
        ) == published_at
        owner_connection.commit()

        with pytest.raises(DBAPIError) as error:
            with runtime_connection.begin():
                runtime_connection.execute(
                    text(
                        f'UPDATE "{schema}".payment_audit_outbox '
                        "SET published_at=pg_catalog.clock_timestamp() "
                        "WHERE event_id=:event_id"
                    ),
                    {"event_id": event_id},
                )
        assert error.value.orig.sqlstate == "42501"


def test_runtime_login_cannot_create_temp_shadow_and_resolves_application_table(
    isolated_postgres_schema,
):
    config, connection, schema, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with _runtime_connection(config) as runtime_connection:
        assert runtime_connection.scalar(text("SELECT current_user")) == config.attributes[
            "application_role"
        ]
        search_path = runtime_connection.scalar(text("SHOW search_path"))
        assert "pg_catalog" in search_path
        assert schema in search_path
        runtime_connection.commit()

        with pytest.raises(DBAPIError) as error:
            with runtime_connection.begin():
                runtime_connection.exec_driver_sql(
                    "CREATE TEMP TABLE payment_events(event_id text)"
                )
        assert error.value.orig.sqlstate == "42501"

        resolved_oid = runtime_connection.scalar(
            text("SELECT pg_catalog.to_regclass('payment_events')::oid")
        )
        qualified_oid = runtime_connection.scalar(
            text(f"SELECT pg_catalog.to_regclass(:relation)::oid"),
            {"relation": f'"{schema}".payment_events'},
        )
        assert resolved_oid == qualified_oid
        runtime_connection.commit()


def _admin_grant(
    connection: Connection,
    owner_role: str,
    statement: str | tuple[str, ...],
) -> None:
    if connection.in_transaction():
        connection.rollback()
    connection.exec_driver_sql("RESET ROLE")
    connection.commit()
    with connection.begin():
        statements = (statement,) if isinstance(statement, str) else statement
        for item in statements:
            connection.exec_driver_sql(item)
    connection.exec_driver_sql(f'SET ROLE "{owner_role}"')
    connection.commit()


@pytest.mark.parametrize(
    ("attack", "message"),
    (
        ("public_create", "effective privilege CREATE on schema 'public'"),
        ("public_select", "effective privilege SELECT on object public."),
        ("public_select_public", "effective privilege SELECT on object public."),
        ("owner_membership", "unauthorized membership in role"),
        ("membership_temp", "unauthorized membership in role"),
        ("protected_ownership", "unexpected ownership"),
        ("database_create", "effective privilege CREATE on database"),
        ("database_temp", "effective privilege TEMPORARY on database"),
        ("public_temp", "effective privilege TEMPORARY on database"),
    ),
)
def test_runtime_preflight_rejects_effective_privilege_escalation(
    isolated_postgres_schema,
    attack,
    message,
):
    config, connection, schema, owner_role, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    database = make_url(os.environ["AGENTSENTINEL_TEST_DATABASE_URL"]).database
    quoted_database = connection.dialect.identifier_preparer.quote(database)
    probe_table = f"p241_runtime_probe_{uuid.uuid4().hex}"
    temp_role = f"agentsentinel_temp_holder_{uuid.uuid4().hex}"

    if attack == "public_create":
        statement = f'GRANT CREATE ON SCHEMA public TO "{runtime_role}"'
    elif attack == "public_select":
        statement = (
            f'CREATE TABLE public."{probe_table}" (id integer)',
            f'GRANT SELECT ON TABLE public."{probe_table}" TO "{runtime_role}"',
        )
    elif attack == "public_select_public":
        statement = (
            f'CREATE TABLE public."{probe_table}" (id integer)',
            f'GRANT SELECT ON TABLE public."{probe_table}" TO PUBLIC',
        )
    elif attack == "owner_membership":
        statement = f'GRANT "{owner_role}" TO "{runtime_role}"'
    elif attack == "membership_temp":
        statement = (
            f'CREATE ROLE "{temp_role}" NOLOGIN NOSUPERUSER NOCREATEDB '
            "NOCREATEROLE NOREPLICATION NOBYPASSRLS",
            f'GRANT TEMPORARY ON DATABASE {quoted_database} TO "{temp_role}"',
            f'GRANT "{temp_role}" TO "{runtime_role}"',
        )
    elif attack == "protected_ownership":
        statement = (
            f'ALTER TABLE "{schema}".payment_events OWNER TO "{runtime_role}"'
        )
    elif attack == "database_create":
        statement = f'GRANT CREATE ON DATABASE {quoted_database} TO "{runtime_role}"'
    elif attack == "database_temp":
        statement = f'GRANT TEMPORARY ON DATABASE {quoted_database} TO "{runtime_role}"'
    else:
        statement = f"GRANT TEMPORARY ON DATABASE {quoted_database} TO PUBLIC"

    _admin_grant(connection, owner_role, statement)
    try:
        with pytest.raises(RuntimeError, match=message):
            command.upgrade(config, "head")
    finally:
        if connection.in_transaction():
            connection.rollback()
        connection.exec_driver_sql("RESET ROLE")
        connection.commit()
        with connection.begin():
            if attack == "public_create":
                connection.exec_driver_sql(
                    f'REVOKE CREATE ON SCHEMA public FROM "{runtime_role}"'
                )
            elif attack in ("public_select", "public_select_public"):
                connection.exec_driver_sql(
                    f'DROP TABLE IF EXISTS public."{probe_table}"'
                )
            elif attack == "owner_membership":
                connection.exec_driver_sql(
                    f'REVOKE "{owner_role}" FROM "{runtime_role}"'
                )
            elif attack == "membership_temp":
                connection.exec_driver_sql(
                    f'REVOKE "{temp_role}" FROM "{runtime_role}"'
                )
                connection.exec_driver_sql(
                    f'REVOKE TEMPORARY ON DATABASE {quoted_database} FROM "{temp_role}"'
                )
                connection.exec_driver_sql(f'DROP ROLE "{temp_role}"')
            elif attack == "protected_ownership":
                connection.exec_driver_sql(
                    f'ALTER TABLE "{schema}".payment_events OWNER TO "{owner_role}"'
                )
            elif attack == "database_create":
                connection.exec_driver_sql(
                    f'REVOKE CREATE ON DATABASE {quoted_database} FROM "{runtime_role}"'
                )
            elif attack == "database_temp":
                connection.exec_driver_sql(
                    f'REVOKE TEMPORARY ON DATABASE {quoted_database} FROM "{runtime_role}"'
                )
            else:
                connection.exec_driver_sql(
                    f"REVOKE TEMPORARY ON DATABASE {quoted_database} FROM PUBLIC"
                )
        connection.exec_driver_sql(f'SET ROLE "{owner_role}"')
        connection.commit()


@pytest.mark.parametrize(
    ("grantee_kind", "privilege", "column_name"),
    (
        ("runtime_login", "SELECT", "canonical_event"),
        ("runtime_group", "SELECT", "canonical_event"),
        ("runtime_group", "UPDATE", "canonical_event"),
        ("public", "SELECT", "canonical_event"),
        ("runtime_group", "INSERT", "event_id"),
        ("runtime_group", "REFERENCES", "event_id"),
    ),
)
def test_preflight_rejects_effective_column_privileges(
    isolated_postgres_schema,
    grantee_kind,
    privilege,
    column_name,
):
    config, connection, schema, owner_role, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    command.upgrade(config, "head")
    connection.commit()

    application_role = config.attributes["application_role"]
    grantee = {
        "runtime_login": connection.dialect.identifier_preparer.quote(
            application_role
        ),
        "runtime_group": connection.dialect.identifier_preparer.quote(runtime_role),
        "public": "PUBLIC",
    }[grantee_kind]
    quoted_schema = connection.dialect.identifier_preparer.quote(schema)
    quoted_column = connection.dialect.identifier_preparer.quote(column_name)
    grant_statement = (
        f"GRANT {privilege} ({quoted_column}) ON TABLE "
        f"{quoted_schema}.payment_events TO {grantee}"
    )
    revoke_statement = (
        f"REVOKE {privilege} ({quoted_column}) ON TABLE "
        f"{quoted_schema}.payment_events FROM {grantee}"
    )

    granted = False
    try:
        _admin_grant(connection, owner_role, grant_statement)
        granted = True
        effective_privileges = connection.execute(
            text(
                """
                SELECT pg_catalog.has_table_privilege(
                           :principal, relation.oid, :privilege
                       ) AS table_privilege,
                       pg_catalog.has_column_privilege(
                           :principal, relation.oid, attribute.attnum,
                           :privilege
                       ) AS column_privilege
                FROM pg_catalog.pg_class AS relation
                JOIN pg_catalog.pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                JOIN pg_catalog.pg_attribute AS attribute
                  ON attribute.attrelid = relation.oid
                WHERE namespace.nspname = :schema
                  AND relation.relname = 'payment_events'
                  AND attribute.attname = :column_name
                  AND attribute.attnum > 0
                  AND NOT attribute.attisdropped
                """
            ),
            {
                "principal": application_role,
                "privilege": privilege,
                "schema": schema,
                "column_name": column_name,
            },
        ).one()
        assert effective_privileges == (False, True)

        with pytest.raises(
            RuntimeError,
            match=(
                f"unexpected effective privilege {privilege} on column "
                f"{schema}\\.payment_events\\.{column_name}"
            ),
        ):
            command.upgrade(config, "head")
    finally:
        if granted:
            _admin_grant(connection, owner_role, revoke_statement)
        command.upgrade(config, "head")
        connection.commit()


def test_preflight_rejects_transitive_column_privilege_membership(
    isolated_postgres_schema,
):
    config, connection, schema, owner_role, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    command.upgrade(config, "head")
    connection.commit()

    application_role = config.attributes["application_role"]
    intermediate_role = f"agentsentinel_intermediate_{uuid.uuid4().hex}"
    quoted_intermediate_role = connection.dialect.identifier_preparer.quote(
        intermediate_role
    )
    quoted_application_role = connection.dialect.identifier_preparer.quote(
        application_role
    )
    quoted_runtime_role = connection.dialect.identifier_preparer.quote(runtime_role)
    quoted_schema = connection.dialect.identifier_preparer.quote(schema)
    quoted_column = connection.dialect.identifier_preparer.quote("canonical_event")
    created = False

    try:
        _admin_grant(
            connection,
            owner_role,
            f"CREATE ROLE {quoted_intermediate_role} NOLOGIN INHERIT "
            "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS",
        )
        created = True
        _admin_grant(
            connection,
            owner_role,
            (
                f"GRANT {quoted_runtime_role} TO {quoted_intermediate_role}",
                f"GRANT {quoted_intermediate_role} TO {quoted_application_role}",
                "GRANT SELECT ("
                f"{quoted_column}) ON TABLE {quoted_schema}.payment_events "
                f"TO {quoted_intermediate_role}",
            ),
        )

        effective_privileges = connection.execute(
            text(
                """
                SELECT pg_catalog.has_table_privilege(
                           :principal, relation.oid, 'SELECT'
                       ) AS table_privilege,
                       pg_catalog.has_column_privilege(
                           :principal, relation.oid, attribute.attnum, 'SELECT'
                       ) AS column_privilege
                FROM pg_catalog.pg_class AS relation
                JOIN pg_catalog.pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                JOIN pg_catalog.pg_attribute AS attribute
                  ON attribute.attrelid = relation.oid
                WHERE namespace.nspname = :schema
                  AND relation.relname = 'payment_events'
                  AND attribute.attname = 'canonical_event'
                  AND attribute.attnum > 0
                  AND NOT attribute.attisdropped
                """
            ),
            {"principal": application_role, "schema": schema},
        ).one()
        assert effective_privileges == (False, True)

        with pytest.raises(
            RuntimeError,
            match=f"unauthorized membership in role '{intermediate_role}'",
        ):
            command.upgrade(config, "head")
    finally:
        if created:
            _admin_grant(
                connection,
                owner_role,
                (
                    "REVOKE SELECT ("
                    f"{quoted_column}) ON TABLE {quoted_schema}.payment_events "
                    f"FROM {quoted_intermediate_role}",
                    f"REVOKE {quoted_intermediate_role} FROM "
                    f"{quoted_application_role}",
                    f"REVOKE {quoted_runtime_role} FROM "
                    f"{quoted_intermediate_role}",
                    f"DROP ROLE {quoted_intermediate_role}",
                ),
            )
        command.upgrade(config, "head")
        connection.commit()


@pytest.mark.parametrize("attribute", ("SUPERUSER", "CREATEDB", "CREATEROLE", "REPLICATION", "BYPASSRLS"))
def test_runtime_preflight_rejects_privileged_role_attributes(
    isolated_postgres_schema,
    attribute,
):
    config, connection, _, owner_role, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    _admin_grant(connection, owner_role, f'ALTER ROLE "{runtime_role}" {attribute}')

    try:
        with pytest.raises(RuntimeError, match="prohibited"):
            command.upgrade(config, "head")
    finally:
        if connection.in_transaction():
            connection.rollback()
        connection.exec_driver_sql("RESET ROLE")
        connection.commit()
        with connection.begin():
            connection.exec_driver_sql(
                f'ALTER ROLE "{runtime_role}" NO{attribute}'
            )
        connection.exec_driver_sql(f'SET ROLE "{owner_role}"')
        connection.commit()


def test_preflight_accepts_only_the_configured_runtime_allowlist(
    isolated_postgres_schema,
):
    config, connection, schema, _, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    command.upgrade(config, "head")
    assert _migration_version(connection) == "p241_0003"

    with _runtime_connection(config) as runtime_connection:
        assert runtime_connection.scalar(text("SELECT current_user")) == config.attributes[
            "application_role"
        ]
        assert runtime_connection.scalar(
            text(
                "SELECT pg_catalog.has_schema_privilege("
                ":role, :schema, 'USAGE')"
            ),
            {"role": runtime_role, "schema": schema},
        )
        assert runtime_connection.scalar(
            text(
                "SELECT pg_catalog.has_function_privilege("
                ":role, pg_catalog.to_regprocedure(:function), 'EXECUTE')"
            ),
            {
                "role": runtime_role,
                "function": f'"{schema}".claim_payment_audit_outbox(text,integer,integer)',
            },
        )
        assert runtime_connection.scalar(
            text(
                "SELECT pg_catalog.has_function_privilege("
                ":role, pg_catalog.to_regprocedure(:function), 'EXECUTE')"
            ),
            {
                "role": runtime_role,
                "function": (
                    f'"{schema}".acknowledge_payment_audit_outbox(text,text,bigint)'
                ),
            },
        )
        assert not runtime_connection.scalar(
            text(
                "SELECT pg_catalog.has_database_privilege("
                ":role, pg_catalog.current_database(), 'TEMPORARY')"
            ),
            {"role": runtime_role},
        )
        runtime_connection.commit()


def test_preflight_rejects_revoked_runtime_acknowledgement_grant(
    isolated_postgres_schema,
):
    config, connection, schema, _, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with connection.begin():
        connection.exec_driver_sql(
            f'REVOKE EXECUTE ON FUNCTION "{schema}".'
            "acknowledge_payment_audit_outbox(text, text, bigint) "
            f'FROM "{runtime_role}"'
        )

    with pytest.raises(
        RuntimeError,
        match="lacks required effective privilege EXECUTE",
    ):
        command.upgrade(config, "head")


def test_preflight_rejects_replaced_outbox_function_definition(
    isolated_postgres_schema,
):
    config, connection, schema, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with connection.begin():
        connection.exec_driver_sql(
            f"""
            CREATE OR REPLACE FUNCTION "{schema}".acknowledge_payment_audit_outbox(
                p_event_id text,
                p_lease_owner text,
                p_lease_generation bigint
            )
            RETURNS boolean
            LANGUAGE sql
            SECURITY DEFINER
            SET search_path = pg_catalog
            AS $weak$ SELECT TRUE $weak$
            """
        )

    with pytest.raises(
        RuntimeError,
        match="schema definitions differ from the recorded migration contract",
    ):
        command.upgrade(config, "head")


@pytest.mark.parametrize(
    ("function_name", "arguments"),
    (
        ("claim_payment_audit_outbox", "text, integer, integer"),
        ("acknowledge_payment_audit_outbox", "text, text, bigint"),
    ),
)
@pytest.mark.parametrize("mutation", ("owner", "security", "search_path"))
def test_preflight_rejects_outbox_function_security_metadata_mutations(
    isolated_postgres_schema,
    function_name,
    arguments,
    mutation,
):
    config, connection, schema, owner_role, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    command.upgrade(config, "head")
    connection.commit()

    quoted_schema = connection.dialect.identifier_preparer.quote(schema)
    function = f"{quoted_schema}.{function_name}({arguments})"
    if mutation == "owner":
        statement = f'ALTER FUNCTION {function} OWNER TO "{runtime_role}"'
    elif mutation == "security":
        statement = f"ALTER FUNCTION {function} SECURITY INVOKER"
    else:
        statement = f"ALTER FUNCTION {function} SET search_path = public, pg_catalog"
    _admin_grant(connection, owner_role, statement)

    expected_error = (
        "unexpected ownership|has owner"
        if mutation == "owner"
        else "schema definitions differ|must be SECURITY DEFINER"
    )
    with pytest.raises(RuntimeError, match=expected_error):
        command.upgrade(config, "head")


def test_transactional_migration_failure_leaves_no_partial_schema(
    isolated_postgres_schema,
):
    config, connection, schema, _, _ = isolated_postgres_schema
    command.upgrade(config, "p21_0001")
    connection.commit()
    assert _migration_version(connection) == "p21_0001"

    def fail_after_some_ddl(
        conn, cursor, statement, parameters, execution_context, executemany
    ):
        if "CREATE TRIGGER trg_payment_audit_outbox_initial_pending" in statement:
            raise RuntimeError("injected migration failure")

    event.listen(connection, "before_cursor_execute", fail_after_some_ddl)
    try:
        with pytest.raises(RuntimeError, match="injected migration failure"):
            command.upgrade(config, "head")
    finally:
        event.remove(connection, "before_cursor_execute", fail_after_some_ddl)
        if connection.in_transaction():
            connection.rollback()

    remaining = set(inspect(connection).get_table_names(schema=schema))
    assert EXPECTED_TABLES - {"agentsentinel_schema_contract"} <= remaining
    assert "agentsentinel_schema_contract" not in remaining
    assert _migration_version(connection) == "p21_0001"
    assert connection.scalar(
        text(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname='trg_payment_audit_outbox_initial_pending'"
        )
    ) == 0


def test_unknown_migration_revision_fails_without_creating_application_tables(
    isolated_postgres_schema,
):
    config, connection, schema, _, _ = isolated_postgres_schema
    with connection.begin():
        connection.exec_driver_sql(
            f'''CREATE TABLE "{schema}".alembic_version (
                version_num VARCHAR(32) NOT NULL PRIMARY KEY
            )'''
        )
        connection.execute(
            text('INSERT INTO alembic_version(version_num) VALUES (:version)'),
            {"version": "unknown_revision_999"},
        )

    with pytest.raises(RuntimeError, match="unknown Alembic revision"):
        command.upgrade(config, "head")

    remaining = set(inspect(connection).get_table_names(schema=schema))
    assert not remaining.intersection(EXPECTED_TABLES)


def test_downgrade_refuses_without_destroying_schema_or_data(isolated_postgres_schema):
    config, connection, schema, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    with connection.begin():
        _insert_outbox_event(connection, "evt_p241_downgrade_preserved")
    before = set(inspect(connection).get_table_names(schema=schema))

    with pytest.raises(RuntimeError, match="Destructive downgrade is unsupported"):
        command.downgrade(config, "p21_0001")

    assert _migration_version(connection) == "p241_0003"
    assert set(inspect(connection).get_table_names(schema=schema)) == before
    assert connection.scalar(
        text(
            "SELECT count(*) FROM payment_audit_outbox "
            "WHERE event_id='evt_p241_downgrade_preserved'"
        )
    ) == 1


def test_runtime_role_cannot_truncate_or_change_protected_schema(isolated_postgres_schema):
    config, connection, _, _, runtime_role = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    connection.exec_driver_sql(f'SET ROLE "{runtime_role}"')
    connection.commit()
    assert connection.scalar(text("SELECT current_user")) == runtime_role
    connection.commit()
    for table_name in (
        "payment_kill_switch",
        "payment_audit_head",
        "payment_events",
        "payment_audit_chain",
        "payment_audit_outbox",
        "payment_operation_events",
        "approval_events",
    ):
        with pytest.raises(DBAPIError):
            with connection.begin():
                connection.exec_driver_sql(f'TRUNCATE TABLE "{table_name}"')

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.exec_driver_sql(
                "ALTER TABLE payment_events DISABLE TRIGGER trg_payment_events_append_only"
            )
    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.exec_driver_sql(
                "INSERT INTO payment_events (event_id, canonical_event) "
                "VALUES ('runtime_cannot_write', '{\"event_id\":\"runtime_cannot_write\"}')"
            )
    sequence_name = connection.scalar(
        text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname=current_schema() "
            "AND c.relkind='S' ORDER BY c.relname LIMIT 1"
        )
    )
    connection.commit()
    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.exec_driver_sql(f'SELECT nextval(\'"{sequence_name}"\')')

    connection.exec_driver_sql("RESET ROLE")
    connection.commit()


def test_migration_owner_truncate_triggers_and_kill_switch_preflight(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    protected_tables = (
        "payment_kill_switch",
        "payment_audit_head",
        "payment_events",
        "payment_audit_chain",
        "payment_audit_outbox",
        "payment_operation_events",
        "approval_events",
    )
    for table_name in protected_tables:
        with pytest.raises(DBAPIError):
            with connection.begin():
                connection.exec_driver_sql(f'TRUNCATE TABLE "{table_name}"')

    with connection.begin():
        connection.exec_driver_sql("ALTER TABLE payment_kill_switch DISABLE TRIGGER USER")
        connection.exec_driver_sql(
            "DELETE FROM payment_kill_switch WHERE key='payment_kill_switch'"
        )
        connection.exec_driver_sql("ALTER TABLE payment_kill_switch ENABLE TRIGGER USER")

    with pytest.raises(RuntimeError, match="kill-switch singleton is missing"):
        command.upgrade(config, "head")


def test_audit_head_rejects_direct_mutation_deletion_and_truncation(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.execute(
                text(
                    "UPDATE payment_audit_head SET current_sequence=1, current_hash=:hash "
                    "WHERE head_key='payment_audit'"
                ),
                {"hash": "f" * 64},
            )
    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.exec_driver_sql(
                "DELETE FROM payment_audit_head WHERE head_key='payment_audit'"
            )
    with pytest.raises(DBAPIError):
        with connection.begin():
            connection.exec_driver_sql("TRUNCATE TABLE payment_audit_head")


def test_preflight_rejects_inconsistent_audit_head_and_recomputed_hash_mismatch(
    isolated_postgres_schema,
):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with connection.begin():
        connection.exec_driver_sql("ALTER TABLE payment_audit_head DISABLE TRIGGER USER")
        connection.execute(
            text(
                "UPDATE payment_audit_head SET current_sequence=1, current_hash=:hash "
                "WHERE head_key='payment_audit'"
            ),
            {"hash": "f" * 64},
        )
        connection.exec_driver_sql("ALTER TABLE payment_audit_head ENABLE TRIGGER USER")

    with pytest.raises(RuntimeError, match="audit head does not match"):
        command.upgrade(config, "head")


def _insert_valid_audit_record(
    connection: Connection,
    **event_fields: object,
) -> tuple[str, str]:
    event_id = "evt_migration_chain_001"
    event_timestamp = "2026-11-29T12:00:00+00:00"
    event = {
        "event_id": event_id,
        "timestamp": event_timestamp,
        "event_type": "PAYMENT_COMPLETED",
        "actor_role": "application",
        "operation_id": "audit_operation_001",
    }
    event.update(event_fields)
    canonical_event = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    material = json.dumps(
        {
            "sequence_number": 1,
            "previous_record_hash": "0" * 64,
            "canonical_event": event,
            "event_timestamp": event_timestamp,
            "event_type": "PAYMENT_COMPLETED",
            "actor_role": "application",
            "record_id": "audit_operation_001",
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    record_hash = hashlib.sha256(material.encode("utf-8")).hexdigest()
    connection.execute(
        text("INSERT INTO payment_events (event_id, canonical_event) VALUES (:id, :event)"),
        {"id": event_id, "event": canonical_event},
    )
    connection.execute(
        text(
            """INSERT INTO payment_audit_chain (
                sequence_number, event_id, previous_record_hash, canonical_event,
                event_timestamp, event_type, actor_role, record_id, current_record_hash
            ) VALUES (
                1, :id, :previous_hash, :event, :event_timestamp,
                'PAYMENT_COMPLETED', 'application', 'audit_operation_001', :current_hash
            )"""
        ),
        {
            "id": event_id,
            "previous_hash": "0" * 64,
            "event": canonical_event,
            "event_timestamp": event_timestamp,
            "current_hash": record_hash,
        },
    )
    connection.execute(
        text(
            "UPDATE payment_audit_head SET current_sequence=1, current_hash=:hash "
            "WHERE head_key='payment_audit'"
        ),
        {"hash": record_hash},
    )
    return event_id, record_hash


def test_audit_preflight_recomputes_hash_instead_of_trusting_format(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    with connection.begin():
        _, record_hash = _insert_valid_audit_record(connection)
    command.upgrade(config, "head")
    connection.commit()
    assert connection.scalar(
        text("SELECT current_hash FROM payment_audit_head WHERE head_key='payment_audit'")
    ) == record_hash
    connection.commit()

    with connection.begin():
        connection.exec_driver_sql("ALTER TABLE payment_audit_chain DISABLE TRIGGER USER")
        connection.execute(
            text(
                "UPDATE payment_audit_chain SET current_record_hash=:hash "
                "WHERE sequence_number=1"
            ),
            {"hash": "e" * 64},
        )
        connection.exec_driver_sql("ALTER TABLE payment_audit_chain ENABLE TRIGGER USER")

    with pytest.raises(RuntimeError, match="record hash verification failed"):
        command.upgrade(config, "head")


def test_operation_events_and_approval_events_reject_update_and_delete(
    isolated_postgres_schema,
):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    with connection.begin():
        _insert_operation(connection, operation_id="event_operation_001")
        connection.exec_driver_sql(
            """INSERT INTO payment_operation_events (
                operation_id, from_state, to_state, event_type, occurred_at, provider_mode
            ) VALUES (
                'event_operation_001', NULL, 'RESERVED', 'reserve',
                '2026-11-29T12:00:00+00:00', 'MOCK'
            )"""
        )
        connection.exec_driver_sql(
            """INSERT INTO approval_events (
                approval_id, actor_role, action, event_at
            ) VALUES ('approval_event_001', 'approver', 'approval_created',
                      '2026-11-29T12:00:00+00:00')"""
        )

    for table_name, column, value in (
        ("payment_operation_events", "event_type", "finish"),
        ("approval_events", "action", "approval_approved"),
    ):
        with pytest.raises(DBAPIError):
            with connection.begin():
                connection.exec_driver_sql(f"UPDATE {table_name} SET {column}='{value}'")
        with pytest.raises(DBAPIError):
            with connection.begin():
                connection.exec_driver_sql(f"DELETE FROM {table_name}")


def test_operation_cannot_reference_an_authorization_for_another_operation(
    isolated_postgres_schema,
):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()
    with connection.begin():
        connection.execute(
            text(
                """INSERT INTO payment_authorizations (
                    authorization_id, issuer_id, principal_id, scope_id, intent_id,
                    operation_id, merchant_id, amount_minor, currency, action,
                    provider_mode, issued_at, expires_at, status, record_origin
                ) VALUES (
                    'authorization_for_operation_001', 'trusted_issuer', 'principal',
                    'scope', 'intent_001', 'operation_001', 'MIGRATIONMERCHANT',
                    100, 'USD', 'create_order', 'MOCK',
                    '2026-11-29T12:00:00+00:00', '2026-11-29T12:05:00+00:00',
                    'issued', 'application_issued'
                )"""
            )
        )
        with pytest.raises(IntegrityError):
            _insert_operation(
                connection,
                operation_id="operation_002",
                authorization_id="authorization_for_operation_001",
            )


@pytest.mark.parametrize(
    "drift",
    (
        "weakened_check",
        "wrong_index_columns",
        "wrong_partial_predicate",
        "column_type",
        "column_nullability",
        "foreign_key_action",
        "unique_constraint_columns",
        "noop_trigger",
        "disabled_trigger",
    ),
)
def test_schema_definition_preflight_rejects_same_name_drift(isolated_postgres_schema, drift):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with connection.begin():
        if drift == "weakened_check":
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations DROP CONSTRAINT ck_payment_operations_amount_minor"
            )
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations ADD CONSTRAINT "
                "ck_payment_operations_amount_minor CHECK (true)"
            )
        elif drift == "wrong_index_columns":
            connection.exec_driver_sql("DROP INDEX ix_payment_operations_recovery")
            connection.exec_driver_sql(
                "CREATE INDEX ix_payment_operations_recovery ON payment_operations (operation_id)"
            )
        elif drift == "wrong_partial_predicate":
            connection.exec_driver_sql("DROP INDEX ix_payment_audit_outbox_pending")
            connection.exec_driver_sql(
                "CREATE INDEX ix_payment_audit_outbox_pending "
                "ON payment_audit_outbox (created_at, event_id) WHERE published_at IS NOT NULL"
            )
        elif drift == "column_type":
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations DROP CONSTRAINT ck_payment_operations_amount_minor"
            )
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations ALTER COLUMN amount_minor TYPE NUMERIC "
                "USING amount_minor::NUMERIC"
            )
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations ADD CONSTRAINT "
                "ck_payment_operations_amount_minor CHECK (true)"
            )
        elif drift == "column_nullability":
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations ALTER COLUMN amount_minor DROP NOT NULL"
            )
        elif drift == "foreign_key_action":
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations "
                "DROP CONSTRAINT fk_payment_operations_authorization_operation"
            )
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations ADD CONSTRAINT "
                "fk_payment_operations_authorization_operation "
                "FOREIGN KEY (authorization_id, operation_id) "
                "REFERENCES payment_authorizations (authorization_id, operation_id) ON DELETE CASCADE"
            )
        elif drift == "unique_constraint_columns":
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations DROP CONSTRAINT uq_payment_operations_authorization_id"
            )
            connection.exec_driver_sql(
                "ALTER TABLE payment_operations ADD CONSTRAINT "
                "uq_payment_operations_authorization_id UNIQUE (operation_id)"
            )
        elif drift == "noop_trigger":
            connection.exec_driver_sql(
                "DROP TRIGGER trg_payment_operation_events_append_only ON payment_operation_events"
            )
            connection.exec_driver_sql(
                """CREATE FUNCTION migration_test_noop_trigger() RETURNS trigger
                   LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"""
            )
            connection.exec_driver_sql(
                "CREATE TRIGGER trg_payment_operation_events_append_only "
                "BEFORE UPDATE OR DELETE ON payment_operation_events "
                "FOR EACH ROW EXECUTE FUNCTION migration_test_noop_trigger()"
            )
        else:
            connection.exec_driver_sql(
                "ALTER TABLE payment_operation_events "
                "DISABLE TRIGGER trg_payment_operation_events_append_only"
            )

    with pytest.raises(RuntimeError, match="schema definitions differ"):
        command.upgrade(config, "head")


def test_preflight_rejects_missing_audit_head_singleton(isolated_postgres_schema):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    with connection.begin():
        connection.exec_driver_sql("ALTER TABLE payment_audit_head DISABLE TRIGGER USER")
        connection.exec_driver_sql("DELETE FROM payment_audit_head WHERE head_key='payment_audit'")
        connection.exec_driver_sql("ALTER TABLE payment_audit_head ENABLE TRIGGER USER")

    with pytest.raises(RuntimeError, match="audit-head singleton is missing"):
        command.upgrade(config, "head")


@pytest.mark.parametrize("amount_minor,valid", ((1, True), (1000, True), (0, False), (1001, False)))
def test_sandbox_reconciliation_keeps_usd_one_cent_to_ten_dollar_boundary(
    isolated_postgres_schema,
    amount_minor,
    valid,
):
    config, connection, _, _, _ = isolated_postgres_schema
    command.upgrade(config, "head")
    connection.commit()

    statement = text(
        """INSERT INTO sandbox_reconciliation_evidence (
            operation_id, source, provider_mode, merchant_id, amount_minor, currency,
            provider_order_id, reconciliation_status, attempted_at
        ) VALUES (
            :operation_id, 'manual_sandbox_spike', 'SANDBOX', 'MIGRATIONMERCHANT',
            :amount_minor, 'USD', 'sandbox_order_001', 'PENDING',
            '2026-11-29T12:00:00+00:00'
        )"""
    )
    if valid:
        with connection.begin():
            connection.execute(
                statement,
                {"operation_id": f"sandbox_boundary_{amount_minor}", "amount_minor": amount_minor},
            )
    else:
        with pytest.raises(IntegrityError):
            with connection.begin():
                connection.execute(
                    statement,
                    {
                        "operation_id": f"sandbox_boundary_{amount_minor}",
                        "amount_minor": amount_minor,
                    },
                )