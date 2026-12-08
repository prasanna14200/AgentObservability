"""Connection-owning SQLite transaction infrastructure."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable, Iterable, TypeAlias
from uuid import uuid4

from agentsentinel.persistence import (
    CommitAttemptError,
    CommitOutcome,
    NestedTransactionError,
    NestedTransactionPolicy,
    ReadOnlyTransactionError,
    RollbackAttemptError,
    RollbackOutcome,
    Transaction,
    TransactionBackendMismatchError,
    TransactionBodyRollbackError,
    TransactionIdentity,
    TransactionIntent,
    TransactionOwnershipError,
    TransactionState,
    TransactionStateError,
    UnitOfWork,
)

SQLiteConnectionFactory: TypeAlias = Callable[[Path, float], sqlite3.Connection]


def _default_connection_factory(path: Path, timeout: float) -> sqlite3.Connection:
    connection = sqlite3.connect(
        str(path),
        timeout=timeout,
        isolation_level=None,
        check_same_thread=True,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
    except BaseException as setup_error:
        try:
            connection.close()
        except BaseException as close_error:
            raise SQLiteConnectionSetupError(
                setup_error,
                close_error,
            ) from setup_error
        raise
    return connection


class SQLiteConnectionSetupError(RuntimeError):
    """Connection setup and its cleanup close both failed."""

    def __init__(
        self,
        setup_error: BaseException,
        connection_close_error: BaseException,
    ) -> None:
        self.setup_error = setup_error
        self.connection_close_error = connection_close_error
        super().__init__("SQLite connection setup and cleanup close failed")


class SQLiteTransaction(Transaction):
    """One SQLite connection and one transaction with an immutable identity."""

    def __init__(
        self,
        *,
        connection: sqlite3.Connection,
        backend_identity: str,
        owner_id: str,
        intent: TransactionIntent,
        transaction_id: str,
        on_closed: Callable[["SQLiteTransaction"], None],
    ) -> None:
        self._connection = connection
        self._identity = TransactionIdentity(
            transaction_id=transaction_id,
            backend_identity=backend_identity,
            owner_id=owner_id,
            intent=intent,
        )
        self._state = TransactionState.OPEN
        self._on_closed = on_closed
        self.cleanup_error: BaseException | None = None
        self.cleanup_rollback_error: BaseException | None = None
        self.connection_close_error: BaseException | None = None
        self.unknown_error: BaseException | None = None

    @property
    def identity(self) -> TransactionIdentity:
        return self._identity

    @property
    def state(self) -> TransactionState:
        return self._state

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the handle; direct SQL can bypass repository-level guards."""
        return self._connection

    def require_owner(self, owner_id: str) -> None:
        if owner_id != self.identity.owner_id:
            raise TransactionOwnershipError("transaction belongs to a different owner")

    def require_read_write(self) -> None:
        if self.identity.intent == TransactionIntent.READ_ONLY:
            raise ReadOnlyTransactionError("read-only transaction cannot mutate state")

    def _require_open(self) -> None:
        if self.state != TransactionState.OPEN:
            raise TransactionStateError(
                f"transaction is not usable in state {self.state.value}"
            )

    def _notify_closed(self) -> None:
        self._on_closed(self)

    def _close_connection(self) -> None:
        """Attempt to close the handle without treating failure as outcome evidence.

        A failed close may leave the raw handle usable. Transaction state still
        blocks repository use, but references already returned to callers cannot
        be revoked.
        """
        try:
            self._connection.close()
        except BaseException as error:
            self.cleanup_error = error
            self.connection_close_error = error

    def _quarantine_unknown(self, error: BaseException) -> None:
        self._state = TransactionState.UNKNOWN
        self.unknown_error = error
        # These are cleanup attempts only. Neither operation is evidence of the
        # outcome of the original commit or rollback request.
        try:
            self._connection.rollback()
        except BaseException as cleanup_error:
            self.cleanup_rollback_error = cleanup_error
        self._close_connection()
        self._notify_closed()

    def commit(self) -> CommitOutcome:
        self._require_open()
        try:
            self._connection.commit()
        except BaseException as error:
            self._quarantine_unknown(error)
            unknown = CommitAttemptError(self.identity)
            raise unknown from error
        self._state = TransactionState.COMMITTED
        self._close_connection()
        self._notify_closed()
        return CommitOutcome.confirmed_commit(self.identity)

    def rollback(self) -> RollbackOutcome:
        self._require_open()
        try:
            self._connection.rollback()
        except BaseException as error:
            unknown = RollbackAttemptError(
                self.identity,
                rollback_detail=str(error),
            )
            self._quarantine_unknown(error)
            raise unknown from error
        self._state = TransactionState.ROLLED_BACK
        self._close_connection()
        self._notify_closed()
        return RollbackOutcome.confirmed_rollback(self.identity)

    def begin_nested(
        self,
        *,
        policy: NestedTransactionPolicy = NestedTransactionPolicy.FORBID,
    ) -> "SQLiteTransaction":
        self._require_open()
        if policy != NestedTransactionPolicy.FORBID:
            raise NestedTransactionError("unsupported nested transaction policy")
        raise NestedTransactionError("nested transactions are prohibited")


class SQLiteUnitOfWork(UnitOfWork):
    """Owns one connection and prevents reuse after an uncertain outcome.

    Each connection-factory invocation must return a fresh, exclusively owned
    connection. Sharing connections across UoWs, pooling, and returning
    previously issued handles are unsupported. The default factory creates a
    new connection per invocation. Failed-close tracking is local to this UoW,
    not global; freshness and exclusive ownership are caller preconditions and
    cannot be enforced against arbitrary factories.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        owner_id: str,
        timeout: float = 1.0,
        connection_factory: SQLiteConnectionFactory = _default_connection_factory,
    ) -> None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout < 0:
            raise ValueError("timeout must be a non-negative number")
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        self.path = Path(path).resolve()
        self._backend_identity = f"sqlite:{self.path}"
        self._owner_id = owner_id
        self._timeout = float(timeout)
        self._connection_factory = connection_factory
        self._connection: sqlite3.Connection | None = None
        self._active_transaction: SQLiteTransaction | None = None
        self._failed_close_connections: list[sqlite3.Connection] = []

    @property
    def backend_identity(self) -> str:
        return self._backend_identity

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def active_transaction(self) -> SQLiteTransaction | None:
        return self._active_transaction

    @property
    def connection(self) -> sqlite3.Connection | None:
        return self._connection

    def _transaction_closed(self, transaction: SQLiteTransaction) -> None:
        if transaction.connection_close_error is not None:
            self._record_failed_close_connection(transaction.connection)
        if self._active_transaction is not transaction:
            return
        if transaction.state in {
            TransactionState.COMMITTED,
            TransactionState.ROLLED_BACK,
        }:
            self._active_transaction = None

    def _record_failed_close_connection(
        self,
        connection: sqlite3.Connection,
    ) -> None:
        if not any(
            connection is failed_connection
            for failed_connection in self._failed_close_connections
        ):
            self._failed_close_connections.append(connection)

    def begin(
        self,
        *,
        intent: TransactionIntent = TransactionIntent.READ_WRITE,
    ) -> SQLiteTransaction:
        if not isinstance(intent, TransactionIntent):
            raise TypeError("intent must be a TransactionIntent")
        if self._active_transaction is not None:
            raise NestedTransactionError(
                "an active transaction already belongs to this unit of work"
            )
        connection = self._connection_factory(self.path, self._timeout)
        if any(
            connection is failed_connection
            for failed_connection in self._failed_close_connections
        ):
            raise TransactionStateError(
                "connection factory returned a connection whose close previously failed"
            )
        self._connection = connection
        try:
            if intent == TransactionIntent.READ_ONLY:
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
            else:
                connection.execute("BEGIN IMMEDIATE")
        except BaseException as setup_error:
            try:
                connection.close()
            except BaseException as close_error:
                self._record_failed_close_connection(connection)
                self._connection = None
                raise SQLiteConnectionSetupError(
                    setup_error,
                    close_error,
                ) from setup_error
            self._connection = None
            raise
        transaction = SQLiteTransaction(
            connection=connection,
            backend_identity=self.backend_identity,
            owner_id=self.owner_id,
            intent=intent,
            transaction_id=f"sqlite-tx-{uuid4().hex}",
            on_closed=self._transaction_closed,
        )
        self._active_transaction = transaction
        return transaction

    def begin_nested(
        self,
        *,
        policy: NestedTransactionPolicy = NestedTransactionPolicy.FORBID,
    ) -> SQLiteTransaction:
        if self._active_transaction is None:
            raise NestedTransactionError("no owning transaction is active")
        return self._active_transaction.begin_nested(policy=policy)

    def __enter__(self) -> SQLiteTransaction:
        return self.begin()

    def __exit__(
        self,
        exc_type: object,
        exc: object,
        traceback: object,
    ) -> bool:
        transaction = self._active_transaction
        if transaction is None:
            raise TransactionStateError("unit of work has no active transaction")
        if exc_type is not None:
            if transaction.state == TransactionState.OPEN:
                try:
                    transaction.rollback()
                except RollbackAttemptError as rollback_error:
                    raise TransactionBodyRollbackError(
                        exc if isinstance(exc, BaseException) else RuntimeError("body failed"),
                        rollback_error,
                    ) from rollback_error
            return False
        transaction.commit()
        return False


class SQLiteBoundRepository:
    """Base for repositories bound to one UoW connection.

    Repository guards are application checks, not a database authorization
    boundary; direct access to the SQLite connection can bypass them.
    """

    def __init__(self, *, backend_identity: str, owner_id: str) -> None:
        if not isinstance(backend_identity, str) or not backend_identity.strip():
            raise ValueError("backend_identity must be a non-empty string")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        self.backend_identity = backend_identity
        self.owner_id = owner_id
        self._transaction: SQLiteTransaction | None = None
        self._connection: sqlite3.Connection | None = None

    @property
    def owning_transaction(self) -> SQLiteTransaction | None:
        return self._transaction

    def bind_transaction(self, transaction: Transaction) -> "SQLiteBoundRepository":
        if not isinstance(transaction, SQLiteTransaction):
            raise TypeError("SQLite repositories require a SQLite transaction")
        if self._transaction is not None and self._transaction is not transaction:
            raise TransactionOwnershipError(
                "repository is already bound to a different transaction"
            )
        if transaction.identity.owner_id != self.owner_id:
            raise TransactionOwnershipError("transaction belongs to a different owner")
        if transaction.identity.backend_identity != self.backend_identity:
            raise TransactionBackendMismatchError(
                "transaction belongs to a different SQLite backend"
            )
        transaction._require_open()
        self._transaction = transaction
        self._connection = transaction.connection
        return self

    def require_usable_transaction(self, *, write: bool = False) -> SQLiteTransaction:
        transaction = self._transaction
        if transaction is None:
            raise TransactionOwnershipError("repository is not bound to a transaction")
        transaction._require_open()
        transaction.require_owner(self.owner_id)
        if transaction.identity.backend_identity != self.backend_identity:
            raise TransactionBackendMismatchError(
                "transaction belongs to a different SQLite backend"
            )
        if write:
            transaction.require_read_write()
        if self._connection is not transaction.connection:
            raise TransactionOwnershipError("repository connection does not match transaction")
        return transaction

    def _execute(
        self,
        sql: str,
        parameters: Iterable[object] = (),
        *,
        write: bool,
    ) -> sqlite3.Cursor:
        transaction = self.require_usable_transaction(write=write)
        return transaction.connection.execute(sql, tuple(parameters))
