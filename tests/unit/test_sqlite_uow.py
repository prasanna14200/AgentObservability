"""Focused tests for the connection-owning SQLite UoW foundation."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agentsentinel.persistence import (
    CommitAttemptError,
    CommitOutcomeKind,
    NestedTransactionError,
    ReadOnlyTransactionError,
    RollbackAttemptError,
    RollbackOutcomeKind,
    TransactionBackendMismatchError,
    TransactionBodyRollbackError,
    TransactionIdentity,
    TransactionIntent,
    TransactionOwnershipError,
    TransactionState,
    TransactionStateError,
)
from agentsentinel.sqlite_uow import SQLiteBoundRepository, SQLiteUnitOfWork
from agentsentinel.sqlite_uow import SQLiteConnectionSetupError


class KeyValueRepository(SQLiteBoundRepository):
    def put(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO values_store(key, value) VALUES (?, ?)",
            (key, value),
            write=True,
        )

    def get(self, key: str) -> str | None:
        row = self._execute(
            "SELECT value FROM values_store WHERE key=?",
            (key,),
            write=False,
        ).fetchone()
        return None if row is None else str(row[0])


class InjectedConnection(sqlite3.Connection):
    fail_setup = False
    fail_factory_setup = False
    fail_commit = False
    fail_rollback = False
    fail_close = False
    factory_setup_error: BaseException | None = None
    rollback_calls = 0
    close_calls = 0

    def execute(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> sqlite3.Cursor:
        if self.fail_factory_setup and sql == "PRAGMA synchronous=FULL":
            if self.factory_setup_error is not None:
                raise self.factory_setup_error
            raise OSError("injected default factory setup failure")
        if self.fail_setup and sql == "BEGIN IMMEDIATE":
            raise OSError("injected connection setup failure")
        return super().execute(sql, parameters)

    def commit(self) -> None:
        if self.fail_commit:
            raise OSError("injected commit failure")
        super().commit()

    def rollback(self) -> None:
        self.rollback_calls += 1
        if self.fail_rollback:
            raise OSError(f"injected rollback failure {self.rollback_calls}")
        super().rollback()

    def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise OSError("injected connection close failure")
        super().close()


def initialize(path: Path, *, unique_values: bool = False) -> None:
    connection = sqlite3.connect(path)
    try:
        value_constraint = " UNIQUE" if unique_values else ""
        connection.execute(
            "CREATE TABLE values_store("
            f"key TEXT PRIMARY KEY, value TEXT NOT NULL{value_constraint})"
        )
        connection.commit()
    finally:
        connection.close()


def release_injected_connection(connection: InjectedConnection) -> None:
    connection.fail_close = False
    connection.close()


def patch_default_factory_connection(
    monkeypatch: pytest.MonkeyPatch,
    *,
    setup_error: BaseException,
    fail_close: bool,
) -> list[InjectedConnection]:
    original_connect = sqlite3.connect
    connections: list[InjectedConnection] = []

    def controlled_connect(database: str, **kwargs: object) -> InjectedConnection:
        connection = original_connect(
            database,
            factory=InjectedConnection,
            **kwargs,
        )
        connection.fail_factory_setup = True
        connection.factory_setup_error = setup_error
        connection.fail_close = fail_close
        connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", controlled_connect)
    return connections


def repositories(uow: SQLiteUnitOfWork):
    transaction = uow.begin()
    first = KeyValueRepository(
        backend_identity=uow.backend_identity,
        owner_id=uow.owner_id,
    ).bind_transaction(transaction)
    second = KeyValueRepository(
        backend_identity=uow.backend_identity,
        owner_id=uow.owner_id,
    ).bind_transaction(transaction)
    return transaction, first, second


def test_two_repositories_retain_the_exact_uow_connection(tmp_path: Path):
    path = tmp_path / "atomicity.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="test-owner")

    transaction, first, second = repositories(uow)

    assert first._connection is uow.connection
    assert second._connection is uow.connection
    assert first._connection is second._connection
    assert first.owning_transaction is transaction
    assert second.owning_transaction is transaction

    transaction.rollback()


def test_default_connection_factory_setup_succeeds(tmp_path: Path):
    uow = SQLiteUnitOfWork(tmp_path / "default-factory-success.sqlite", owner_id="owner")

    transaction = uow.begin()

    assert uow.active_transaction is transaction
    assert transaction.connection.row_factory is sqlite3.Row
    assert transaction.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    transaction.rollback()


def test_default_connection_factory_closes_after_setup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    path = tmp_path / "default-factory-setup-failure.sqlite"
    setup_error = OSError("injected default factory setup failure")
    connections = patch_default_factory_connection(
        monkeypatch,
        setup_error=setup_error,
        fail_close=False,
    )
    uow = SQLiteUnitOfWork(path, owner_id="owner")

    with pytest.raises(OSError) as raised:
        uow.begin()

    assert raised.value is setup_error
    assert connections[0].close_calls == 1
    assert uow.active_transaction is None
    assert uow.connection is None
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_default_connection_factory_preserves_setup_and_close_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    path = tmp_path / "default-factory-close-failure.sqlite"
    setup_error = OSError("injected default factory setup failure")
    connections = patch_default_factory_connection(
        monkeypatch,
        setup_error=setup_error,
        fail_close=True,
    )
    uow = SQLiteUnitOfWork(path, owner_id="owner")

    try:
        with pytest.raises(SQLiteConnectionSetupError) as raised:
            uow.begin()

        connection = connections[0]
        assert raised.value.setup_error is setup_error
        assert isinstance(raised.value.connection_close_error, OSError)
        assert str(raised.value.connection_close_error) == "injected connection close failure"
        assert raised.value.__cause__ is setup_error
        assert connection.close_calls == 1
        assert not connection.in_transaction
        assert connection.execute("SELECT 1").fetchone()[0] == 1
        assert uow.active_transaction is None
        assert uow.connection is None
    finally:
        release_injected_connection(connections[0])


def test_writes_from_both_repositories_commit_together(tmp_path: Path):
    path = tmp_path / "commit.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="test-owner")
    transaction, first, second = repositories(uow)

    assert first.owning_transaction is transaction
    assert second.owning_transaction is transaction
    assert first._connection is transaction.connection
    assert second._connection is transaction.connection
    assert first._connection is second._connection

    first.put("a", "one")
    second.put("b", "two")
    transaction.commit()

    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT key, value FROM values_store ORDER BY key").fetchall() == [
            ("a", "one"),
            ("b", "two"),
        ]
    finally:
        check.close()


def test_failure_in_first_repository_rolls_back_both_writes(
    tmp_path: Path,
):
    path = tmp_path / "rollback-first-repository.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="test-owner")
    transaction, first, second = repositories(uow)

    first.put("a", "one")
    second.put("b", "two")
    with pytest.raises(sqlite3.IntegrityError):
        first.put("a", "duplicate")

    transaction.rollback()

    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM values_store").fetchone()[0] == 0
    finally:
        check.close()


def test_second_repository_first_write_failure_rolls_back_both_records(
    tmp_path: Path,
):
    path = tmp_path / "rollback-second-repository.sqlite"
    initialize(path, unique_values=True)
    connections: list[InjectedConnection] = []

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        connection = sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )
        connection.rollback_calls = 0
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        connections.append(connection)
        return connection

    uow = SQLiteUnitOfWork(
        path,
        owner_id="test-owner",
        connection_factory=factory,
    )
    transaction, first, second = repositories(uow)

    assert first.owning_transaction is transaction
    assert second.owning_transaction is transaction
    assert first._connection is transaction.connection
    assert second._connection is transaction.connection
    assert first._connection is second._connection

    first.put("a", "one")
    with pytest.raises(sqlite3.IntegrityError):
        second.put("b", "one")

    transaction.rollback()
    assert connections[0].rollback_calls == 1

    with pytest.raises(TransactionStateError):
        first.get("a")
    with pytest.raises(TransactionStateError):
        second.get("b")

    check = sqlite3.connect(path)
    try:
        assert check.execute(
            "SELECT key, value FROM values_store WHERE key IN ('a', 'b')"
        ).fetchall() == []
    finally:
        check.close()


def test_bound_repository_has_no_independent_connection_path(tmp_path: Path):
    path = tmp_path / "bound.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="test-owner")
    transaction, first, _ = repositories(uow)

    assert first._connection is transaction.connection
    assert first._connection is not None
    transaction.rollback()


def test_cross_uow_binding_is_rejected(tmp_path: Path):
    path = tmp_path / "ownership.sqlite"
    initialize(path)
    first_uow = SQLiteUnitOfWork(path, owner_id="same-owner")
    second_uow = SQLiteUnitOfWork(path, owner_id="same-owner")
    first_transaction = first_uow.begin(intent=TransactionIntent.READ_ONLY)
    second_transaction = second_uow.begin(intent=TransactionIntent.READ_ONLY)
    assert first_uow.backend_identity == second_uow.backend_identity
    assert first_transaction.identity.owner_id == second_transaction.identity.owner_id
    repository = KeyValueRepository(
        backend_identity=first_uow.backend_identity,
        owner_id=first_uow.owner_id,
    ).bind_transaction(first_transaction)

    with pytest.raises(TransactionOwnershipError):
        repository.bind_transaction(second_transaction)

    assert repository.owning_transaction is first_transaction
    assert repository._connection is first_transaction.connection
    assert repository._connection is not second_transaction.connection
    assert repository.get("missing") is None
    first_transaction.rollback()
    second_transaction.rollback()


def test_repository_binding_to_different_owner_is_rejected_without_rebinding(
    tmp_path: Path,
):
    path = tmp_path / "different-owner.sqlite"
    initialize(path)
    owner_uow = SQLiteUnitOfWork(path, owner_id="owner-a")
    other_uow = SQLiteUnitOfWork(path, owner_id="owner-b")
    owner_transaction = owner_uow.begin(intent=TransactionIntent.READ_ONLY)
    other_transaction = other_uow.begin(intent=TransactionIntent.READ_ONLY)
    repository = KeyValueRepository(
        backend_identity=owner_uow.backend_identity,
        owner_id=owner_uow.owner_id,
    ).bind_transaction(owner_transaction)

    with pytest.raises(TransactionOwnershipError):
        repository.bind_transaction(other_transaction)

    assert repository.owning_transaction is owner_transaction
    assert repository._connection is owner_transaction.connection
    assert repository._connection is not other_transaction.connection
    assert repository.get("missing") is None
    owner_transaction.rollback()
    other_transaction.rollback()


def test_backend_mismatch_is_rejected(tmp_path: Path):
    path = tmp_path / "backend.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="owner")
    transaction = uow.begin()
    repository = KeyValueRepository(backend_identity="sqlite:other", owner_id="owner")

    with pytest.raises(TransactionBackendMismatchError):
        repository.bind_transaction(transaction)

    transaction.rollback()


def test_closed_transaction_rejects_repository_reads_and_writes(tmp_path: Path):
    path = tmp_path / "closed.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="owner")
    transaction, repository, _ = repositories(uow)
    transaction.commit()

    with pytest.raises(TransactionStateError):
        repository.get("missing")
    with pytest.raises(TransactionStateError):
        repository.put("key", "value")


def test_unknown_commit_rejects_repository_operations_and_quarantines_connection(
    tmp_path: Path,
):
    path = tmp_path / "unknown-commit.sqlite"
    initialize(path)
    connections: list[sqlite3.Connection] = []

    def factory(database_path: Path, timeout: float) -> sqlite3.Connection:
        connection = sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )
        connections.append(connection)
        return connection

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction, repository, _ = repositories(uow)
    original_connection = transaction.connection
    original_connection.fail_commit = True
    with pytest.raises(CommitAttemptError) as raised:
        transaction.commit()

    assert transaction.state == TransactionState.UNKNOWN
    assert raised.value.transaction_identity is transaction.identity
    assert raised.value.durable_resolution_key is None
    assert uow.active_transaction is transaction
    assert transaction.unknown_error is not None
    with pytest.raises(TransactionStateError):
        repository.get("missing")
    with pytest.raises(TransactionStateError):
        repository.put("key", "value")
    with pytest.raises(NestedTransactionError):
        uow.begin()
    with pytest.raises(sqlite3.ProgrammingError):
        original_connection.execute("SELECT 1")
    assert connections == [original_connection]


def test_unknown_rollback_rejects_repository_operations_and_discards_connection(
    tmp_path: Path,
):
    path = tmp_path / "unknown-rollback.sqlite"
    initialize(path)
    def factory(database_path: Path, timeout: float) -> sqlite3.Connection:
        return sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction, repository, _ = repositories(uow)
    original_connection = transaction.connection
    original_connection.fail_rollback = True
    with pytest.raises(RollbackAttemptError) as raised:
        transaction.rollback()

    assert transaction.state == TransactionState.UNKNOWN
    assert raised.value.transaction_identity is transaction.identity
    assert raised.value.durable_resolution_key is None
    with pytest.raises(TransactionStateError):
        repository.get("missing")
    with pytest.raises(sqlite3.ProgrammingError):
        original_connection.execute("SELECT 1")


def test_subsequent_uow_does_not_reuse_unknown_connection(tmp_path: Path):
    path = tmp_path / "no-reuse.sqlite"
    initialize(path)
    def factory(database_path: Path, timeout: float) -> sqlite3.Connection:
        return sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction, _, _ = repositories(uow)
    uncertain_connection = transaction.connection
    uncertain_connection.fail_commit = True
    with pytest.raises(CommitAttemptError):
        transaction.commit()

    next_uow = SQLiteUnitOfWork(path, owner_id="owner")
    next_transaction = next_uow.begin()
    assert next_transaction.connection is not uncertain_connection
    next_transaction.rollback()


def test_read_only_transaction_rejects_repository_write_and_sqlite_write(
    tmp_path: Path,
):
    path = tmp_path / "read-only.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="owner")
    transaction = uow.begin(intent=TransactionIntent.READ_ONLY)
    repository = KeyValueRepository(
        backend_identity=uow.backend_identity,
        owner_id=uow.owner_id,
    ).bind_transaction(transaction)

    with pytest.raises(ReadOnlyTransactionError):
        repository.put("key", "value")
    with pytest.raises(sqlite3.OperationalError):
        transaction.connection.execute(
            "INSERT INTO values_store(key, value) VALUES ('key', 'value')"
        )
    transaction.rollback()


def test_confirmed_rollback_invalidates_transaction_and_closes_connection(
    tmp_path: Path,
):
    path = tmp_path / "confirmed-rollback.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="owner")
    transaction, repository, _ = repositories(uow)
    connection = transaction.connection

    transaction.rollback()

    assert transaction.state == TransactionState.ROLLED_BACK
    assert uow.active_transaction is None
    with pytest.raises(TransactionStateError):
        repository.get("missing")
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def test_body_failure_and_rollback_failure_preserve_both_exceptions(
    tmp_path: Path,
):
    path = tmp_path / "body-rollback.sqlite"
    initialize(path)
    connection: InjectedConnection | None = None

    def factory(database_path: Path, timeout: float) -> sqlite3.Connection:
        nonlocal connection
        connection = sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )
        connection.fail_rollback = True
        return connection

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction: object | None = None
    with pytest.raises(TransactionBodyRollbackError) as raised:
        with uow as active_transaction:
            transaction = active_transaction
            raise ValueError("body failure")

    assert isinstance(raised.value.body_exception, ValueError)
    assert str(raised.value.body_exception) == "body failure"
    assert isinstance(raised.value.rollback_error, RollbackAttemptError)
    assert transaction is not None
    assert transaction.state == TransactionState.UNKNOWN
    assert connection is not None


def test_commit_failure_and_cleanup_rollback_failure_are_both_preserved(
    tmp_path: Path,
):
    path = tmp_path / "commit-cleanup-failure.sqlite"
    initialize(path)

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        return sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction = uow.begin()
    identity = transaction.identity
    connection = transaction.connection
    connection.fail_commit = True
    connection.fail_rollback = True
    connection.fail_close = True
    with pytest.raises(CommitAttemptError) as raised:
        transaction.commit()

    assert raised.value.transaction_identity == identity
    assert raised.value.durable_resolution_key is None
    assert transaction.unknown_error is not None
    assert str(transaction.unknown_error) == "injected commit failure"
    assert transaction.cleanup_rollback_error is not None
    assert str(transaction.cleanup_rollback_error) == "injected rollback failure 1"
    assert raised.value.__cause__ is transaction.unknown_error
    assert transaction.connection_close_error is not None
    assert str(transaction.connection_close_error) == "injected connection close failure"
    assert transaction.state == TransactionState.UNKNOWN
    assert uow.active_transaction is transaction
    with pytest.raises(NestedTransactionError):
        uow.begin()
    assert connection.execute("SELECT 1").fetchone()[0] == 1
    release_injected_connection(connection)


def test_commit_failure_and_connection_close_failure_are_both_preserved(
    tmp_path: Path,
):
    path = tmp_path / "commit-close-failure.sqlite"
    initialize(path)

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        return sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction = uow.begin()
    connection = transaction.connection
    connection.fail_commit = True
    connection.fail_close = True

    with pytest.raises(CommitAttemptError):
        transaction.commit()

    assert transaction.state == TransactionState.UNKNOWN
    assert transaction.unknown_error is not None
    assert str(transaction.unknown_error) == "injected commit failure"
    assert transaction.cleanup_rollback_error is None
    assert transaction.connection_close_error is not None
    assert str(transaction.connection_close_error) == "injected connection close failure"
    assert transaction.cleanup_error is transaction.connection_close_error
    assert connection.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(NestedTransactionError):
        uow.begin()
    release_injected_connection(connection)


def test_rollback_failure_and_cleanup_rollback_failure_are_both_preserved(
    tmp_path: Path,
):
    path = tmp_path / "rollback-cleanup-failure.sqlite"
    initialize(path)

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        return sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction = uow.begin()
    connection = transaction.connection
    connection.fail_rollback = True
    connection.fail_close = True

    with pytest.raises(RollbackAttemptError) as raised:
        transaction.rollback()

    assert raised.value.transaction_identity is transaction.identity
    assert raised.value.durable_resolution_key is None
    assert transaction.state == TransactionState.UNKNOWN
    assert transaction.unknown_error is not None
    assert str(transaction.unknown_error) == "injected rollback failure 1"
    assert raised.value.rollback_detail == "injected rollback failure 1"
    assert raised.value.__cause__ is transaction.unknown_error
    assert transaction.cleanup_rollback_error is not None
    assert str(transaction.cleanup_rollback_error) == "injected rollback failure 2"
    assert transaction.connection_close_error is not None
    assert str(transaction.connection_close_error) == "injected connection close failure"
    assert uow.active_transaction is transaction
    with pytest.raises(NestedTransactionError):
        uow.begin()
    assert connection.execute("SELECT 1").fetchone()[0] == 1
    release_injected_connection(connection)


@pytest.mark.parametrize(
    ("outcome", "expected_state", "expected_kind"),
    [
        ("commit", TransactionState.COMMITTED, CommitOutcomeKind.CONFIRMED_COMMIT),
        ("rollback", TransactionState.ROLLED_BACK, RollbackOutcomeKind.CONFIRMED_ROLLBACK),
    ],
)
def test_confirmed_outcome_survives_close_failure_without_reusing_connection(
    tmp_path: Path,
    outcome: str,
    expected_state: TransactionState,
    expected_kind: CommitOutcomeKind | RollbackOutcomeKind,
):
    path = tmp_path / f"confirmed-close-{outcome}.sqlite"
    initialize(path)
    connections: list[InjectedConnection] = []

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        connection = sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )
        connections.append(connection)
        return connection

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction = uow.begin()
    repository = KeyValueRepository(
        backend_identity=uow.backend_identity,
        owner_id=uow.owner_id,
    ).bind_transaction(transaction)
    original_connection = transaction.connection
    original_connection.fail_close = True

    if outcome == "commit":
        result = transaction.commit()
    else:
        result = transaction.rollback()

    assert result.kind == expected_kind
    assert transaction.state == expected_state
    assert uow.active_transaction is None
    assert transaction.connection_close_error is not None
    assert str(transaction.connection_close_error) == "injected connection close failure"
    with pytest.raises(TransactionStateError):
        repository.get("missing")
    with pytest.raises(TransactionStateError):
        repository.put("key", "value")
    assert original_connection.execute("SELECT 1").fetchone()[0] == 1

    next_transaction = uow.begin()
    assert next_transaction.connection is not original_connection
    next_transaction.rollback()
    assert len(connections) == 2
    release_injected_connection(original_connection)


def test_uow_rejects_reuse_of_connection_after_close_failure(tmp_path: Path):
    path = tmp_path / "reject-reused-close-failure.sqlite"
    initialize(path)
    connections: list[InjectedConnection] = []

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        if connections:
            return connections[0]
        connection = sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )
        connections.append(connection)
        return connection

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    transaction = uow.begin()
    connection = transaction.connection
    connection.fail_close = True
    transaction.commit()

    assert transaction.state == TransactionState.COMMITTED
    assert uow.active_transaction is None
    assert connection.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(TransactionStateError):
        uow.begin()
    assert uow.connection is connection
    assert len(connections) == 1
    release_injected_connection(connection)


def test_setup_and_close_failures_are_preserved_and_handle_is_not_reused(
    tmp_path: Path,
):
    path = tmp_path / "setup-close-failure.sqlite"
    initialize(path)
    connections: list[InjectedConnection] = []

    def factory(database_path: Path, timeout: float) -> InjectedConnection:
        if connections:
            return connections[0]
        connection = sqlite3.connect(
            database_path,
            timeout=timeout,
            isolation_level=None,
            factory=InjectedConnection,
        )
        connection.fail_setup = True
        connection.fail_close = True
        connections.append(connection)
        return connection

    uow = SQLiteUnitOfWork(path, owner_id="owner", connection_factory=factory)
    with pytest.raises(SQLiteConnectionSetupError) as raised:
        uow.begin()

    connection = connections[0]
    assert isinstance(raised.value.setup_error, OSError)
    assert str(raised.value.setup_error) == "injected connection setup failure"
    assert isinstance(raised.value.connection_close_error, OSError)
    assert str(raised.value.connection_close_error) == "injected connection close failure"
    assert raised.value.__cause__ is raised.value.setup_error
    assert uow.active_transaction is None
    assert uow.connection is None
    assert connection.close_calls == 1
    assert connection.execute("SELECT 1").fetchone()[0] == 1

    connection.fail_setup = False
    with pytest.raises(TransactionStateError):
        uow.begin()

    assert uow.connection is None
    assert connection.close_calls == 1
    assert len(connections) == 1
    release_injected_connection(connection)


def test_transaction_identity_is_stable_and_owner_is_validated(tmp_path: Path):
    path = tmp_path / "identity.sqlite"
    initialize(path)
    uow = SQLiteUnitOfWork(path, owner_id="owner")
    transaction = uow.begin()
    identity = transaction.identity

    assert isinstance(identity, TransactionIdentity)
    assert identity == transaction.identity
    with pytest.raises(TransactionOwnershipError):
        transaction.require_owner("other-owner")

    transaction.rollback()
