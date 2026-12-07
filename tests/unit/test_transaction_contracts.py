"""Isolated contract tests for backend-neutral transaction groundwork."""

from __future__ import annotations

from contextlib import contextmanager
from typing import get_type_hints
from uuid import uuid4

import pytest

from agentsentinel.persistence import (
    CommitAttemptError,
    CommitOutcome,
    CommitOutcomeKind,
    COMMIT_UNKNOWN_RESOLUTION_HINT,
    RollbackAttemptError,
    RollbackOutcome,
    RollbackOutcomeKind,
    ROLLBACK_UNKNOWN_RESOLUTION_HINT,
    NestedTransactionError,
    NestedTransactionPolicy,
    ReadOnlyTransactionError,
    TransactionBackendMismatchError,
    TransactionBodyRollbackError,
    TransactionIdentity,
    TransactionIdentityError,
    TransactionIntent,
    TransactionOwnershipError,
    TransactionState,
    TransactionStateError,
    TransactionOutcomeError,
)


class FakeTransaction:
    def __init__(
        self,
        *,
        backend_identity: str,
        owner_id: str,
        intent: TransactionIntent = TransactionIntent.READ_WRITE,
        commit_result: CommitOutcomeKind = CommitOutcomeKind.CONFIRMED_COMMIT,
        commit_error: CommitAttemptError | None = None,
        rollback_result: RollbackOutcomeKind = RollbackOutcomeKind.CONFIRMED_ROLLBACK,
        rollback_error: RollbackAttemptError | None = None,
        on_closed=None,
    ) -> None:
        self.identity = TransactionIdentity(
            transaction_id=f"tx-{uuid4().hex}",
            backend_identity=backend_identity,
            owner_id=owner_id,
            intent=intent,
        )
        self._commit_result = commit_result
        self._commit_error = commit_error
        self._rollback_result = rollback_result
        self._rollback_error = rollback_error
        self._on_closed = on_closed
        self.state = TransactionState.OPEN
        self.unknown_durable_resolution_key: str | None = None
        self.commit_calls = 0
        self.rollback_calls = 0

    def require_owner(self, owner_id: str) -> None:
        if owner_id != self.identity.owner_id:
            raise TransactionOwnershipError("transaction belongs to a different owner")

    def require_read_write(self) -> None:
        if self.identity.intent == TransactionIntent.READ_ONLY:
            raise ReadOnlyTransactionError("read-only transaction cannot mutate state")

    def require_open(self) -> None:
        if self.state != TransactionState.OPEN:
            raise TransactionStateError("transaction is already closed")

    def _close(self, state: TransactionState) -> None:
        self.state = state
        if self._on_closed is not None:
            self._on_closed(self)

    def commit(self) -> CommitOutcome:
        self.require_open()
        self.commit_calls += 1
        if self._commit_error is not None:
            self.unknown_durable_resolution_key = (
                self._commit_error.durable_resolution_key
            )
            self._close(TransactionState.UNKNOWN)
            raise self._commit_error
        if self._commit_result == CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN:
            self._close(TransactionState.UNKNOWN)
            return CommitOutcome.commit_outcome_unknown(
                self.identity,
            )
        self._close(TransactionState.COMMITTED)
        return CommitOutcome.confirmed_commit(self.identity)

    def rollback(self) -> RollbackOutcome:
        self.require_open()
        self.rollback_calls += 1
        if self._rollback_error is not None:
            self.unknown_durable_resolution_key = (
                self._rollback_error.durable_resolution_key
            )
            self._close(TransactionState.UNKNOWN)
            raise self._rollback_error
        if self._rollback_result == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN:
            self._close(TransactionState.UNKNOWN)
            return RollbackOutcome.rollback_outcome_unknown(
                self.identity,
            )
        self._close(TransactionState.ROLLED_BACK)
        return RollbackOutcome.confirmed_rollback(self.identity)

    def begin_nested(
        self,
        *,
        policy: NestedTransactionPolicy = NestedTransactionPolicy.FORBID,
    ) -> "FakeTransaction":
        if policy != NestedTransactionPolicy.FORBID:
            raise NestedTransactionError("unsupported nested transaction policy")
        raise NestedTransactionError("nested transactions are prohibited")


class FakeUnitOfWork:
    def __init__(
        self,
        *,
        backend_identity: str,
        owner_id: str,
        commit_result: CommitOutcomeKind = CommitOutcomeKind.CONFIRMED_COMMIT,
        commit_error: CommitAttemptError | None = None,
        rollback_result: RollbackOutcomeKind = RollbackOutcomeKind.CONFIRMED_ROLLBACK,
        rollback_error: RollbackAttemptError | None = None,
    ) -> None:
        self.backend_identity = backend_identity
        self.owner_id = owner_id
        self._commit_result = commit_result
        self._commit_error = commit_error
        self._rollback_result = rollback_result
        self._rollback_error = rollback_error
        self.active_transaction: FakeTransaction | None = None

    def _on_closed(self, transaction: FakeTransaction) -> None:
        if (
            self.active_transaction is transaction
            and transaction.state
            in {TransactionState.COMMITTED, TransactionState.ROLLED_BACK}
        ):
            self.active_transaction = None

    def begin(
        self,
        *,
        intent: TransactionIntent = TransactionIntent.READ_WRITE,
    ) -> FakeTransaction:
        if self.active_transaction is not None:
            raise NestedTransactionError("an active transaction already belongs to this unit of work")
        transaction = FakeTransaction(
            backend_identity=self.backend_identity,
            owner_id=self.owner_id,
            intent=intent,
            commit_result=self._commit_result,
            commit_error=None,
            rollback_result=self._rollback_result,
            rollback_error=None,
            on_closed=self._on_closed,
        )
        if self._commit_error is not None:
            transaction._commit_error = CommitAttemptError(
                transaction.identity,
                durable_resolution_key=self._commit_error.durable_resolution_key,
            )
        if self._rollback_error is not None:
            transaction._rollback_error = RollbackAttemptError(
                transaction.identity,
                durable_resolution_key=self._rollback_error.durable_resolution_key,
            )
        self.active_transaction = transaction
        return transaction

    def begin_nested(
        self,
        *,
        policy: NestedTransactionPolicy = NestedTransactionPolicy.FORBID,
    ) -> FakeTransaction:
        if self.active_transaction is None:
            raise NestedTransactionError("no owning transaction is active")
        return self.active_transaction.begin_nested(policy=policy)

    @contextmanager
    def transaction(
        self,
        *,
        intent: TransactionIntent = TransactionIntent.READ_WRITE,
    ):
        transaction = self.begin(intent=intent)
        try:
            yield transaction
        except BaseException as body_exception:
            if transaction.state == TransactionState.OPEN:
                try:
                    rollback_outcome = transaction.rollback()
                except RollbackAttemptError as rollback_error:
                    raise TransactionBodyRollbackError(
                        body_exception,
                        rollback_error,
                    ) from rollback_error
                if rollback_outcome.kind == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN:
                    raise TransactionBodyRollbackError(
                        body_exception,
                        rollback_outcome,
                    ) from body_exception
            raise body_exception
        else:
            transaction.commit()


class FakeRepository:
    def __init__(
        self,
        *,
        backend_identity: str,
        owner_id: str,
        transaction: FakeTransaction | None = None,
    ) -> None:
        self.backend_identity = backend_identity
        self.owner_id = owner_id
        self.owning_transaction = transaction

    def bind_transaction(self, transaction: FakeTransaction) -> "FakeRepository":
        if (
            self.owning_transaction is not None
            and self.owning_transaction is not transaction
        ):
            raise TransactionOwnershipError(
                "repository is already bound to a different transaction"
            )
        if transaction.identity.owner_id != self.owner_id:
            raise TransactionOwnershipError("repository access has the wrong owner")
        if transaction.identity.backend_identity != self.backend_identity:
            raise TransactionBackendMismatchError("repository belongs to another backend")
        self.owning_transaction = transaction
        return self

    def require_usable_transaction(
        self,
        *,
        write: bool = False,
    ) -> FakeTransaction:
        transaction = self.owning_transaction
        if transaction is None:
            raise TransactionOwnershipError("repository is not bound to a transaction")
        if transaction.state != TransactionState.OPEN:
            raise TransactionStateError("repository transaction is closed")
        transaction.require_owner(self.owner_id)
        if transaction.identity.backend_identity != self.backend_identity:
            raise TransactionBackendMismatchError("repository transaction belongs to another backend")
        if write:
            transaction.require_read_write()
        return transaction

    def mutate(self) -> None:
        self.require_usable_transaction(write=True)

    def read(self) -> None:
        self.require_usable_transaction(write=False)


def test_successful_commit():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")
    transaction = uow.begin()

    outcome = transaction.commit()

    assert outcome.kind == CommitOutcomeKind.CONFIRMED_COMMIT
    assert transaction.state == TransactionState.COMMITTED


def test_explicit_rollback():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")
    transaction = uow.begin()

    outcome = transaction.rollback()

    assert outcome.kind == RollbackOutcomeKind.CONFIRMED_ROLLBACK
    assert transaction.state == TransactionState.ROLLED_BACK
    assert uow.active_transaction is None


def test_explicit_rollback_failure_leaves_transaction_unresolved():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        rollback_error=RollbackAttemptError(
            TransactionIdentity(
                transaction_id="tx-placeholder",
                backend_identity="fake:a",
                owner_id="owner:1",
                intent=TransactionIntent.READ_WRITE,
            ),
            durable_resolution_key="fake-record:rollback:placeholder",
        ),
    )
    transaction = uow.begin()

    with pytest.raises(RollbackAttemptError) as raised:
        transaction.rollback()

    assert raised.value.durable_resolution_key == "fake-record:rollback:placeholder"
    assert raised.value.resolution_hint
    assert transaction.state == TransactionState.UNKNOWN
    assert uow.active_transaction is transaction

def test_unknown_rollback_outcome_prevents_new_transaction():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        rollback_result=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
    )
    transaction = uow.begin()

    outcome = transaction.rollback()

    assert outcome.kind == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN
    assert outcome.durable_resolution_key is None
    assert transaction.state == TransactionState.UNKNOWN
    assert uow.active_transaction is transaction
    with pytest.raises(NestedTransactionError):
        uow.begin()


def test_body_exception_and_successful_rollback_preserves_original():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")

    with pytest.raises(ValueError) as raised:
        with uow.transaction():
            raise ValueError("original body error")

    assert str(raised.value) == "original body error"
    assert uow.active_transaction is None


def test_body_exception_and_rollback_failure_preserves_both():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        rollback_error=RollbackAttemptError(
            TransactionIdentity(
                transaction_id="tx-placeholder",
                backend_identity="fake:a",
                owner_id="owner:1",
                intent=TransactionIntent.READ_WRITE,
            ),
            durable_resolution_key="fake-record:rollback:placeholder",
        ),
    )

    with pytest.raises(TransactionBodyRollbackError) as raised:
        with uow.transaction():
            raise ValueError("original body error")

    assert isinstance(raised.value.body_exception, ValueError)
    assert str(raised.value.body_exception) == "original body error"
    assert isinstance(raised.value.rollback_error, RollbackAttemptError)
    assert uow.active_transaction is not None
    assert uow.active_transaction.state == TransactionState.UNKNOWN


def test_body_exception_and_unknown_rollback_outcome_is_visible():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        rollback_result=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
    )

    with pytest.raises(TransactionBodyRollbackError) as raised:
        with uow.transaction():
            raise ValueError("original body error")

    assert isinstance(raised.value.body_exception, ValueError)
    assert raised.value.rollback_outcome is not None
    assert raised.value.rollback_outcome.kind == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN
    assert uow.active_transaction is not None
    assert uow.active_transaction.state == TransactionState.UNKNOWN

def test_exception_inside_body_triggers_confirmed_rollback():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")

    with pytest.raises(ValueError):
        with uow.transaction():
            raise ValueError("body failure")

    assert uow.active_transaction is None


def test_commit_exception_is_genuinely_unknown():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        commit_error=CommitAttemptError(
            TransactionIdentity(
                transaction_id="tx-placeholder",
                backend_identity="fake:a",
                owner_id="owner:1",
                intent=TransactionIntent.READ_WRITE,
            ),
            durable_resolution_key="fake-record:operation:placeholder",
        ),
    )
    transaction = uow.begin()

    with pytest.raises(CommitAttemptError) as raised:
        transaction.commit()

    assert raised.value.transaction_identity == transaction.identity
    assert raised.value.durable_resolution_key == "fake-record:operation:placeholder"
    assert "backend-specific trusted resolver" in raised.value.resolution_hint
    assert transaction.state == TransactionState.UNKNOWN
    assert uow.active_transaction is transaction
    assert transaction.commit_calls == 1
    assert not hasattr(transaction, "resolve_unknown")
    assert not hasattr(uow, "resolve_unknown")


def test_unknown_rollback_remains_blocked_without_public_resolution():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        rollback_result=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
    )
    transaction = uow.begin()
    transaction.rollback()

    assert transaction.state == TransactionState.UNKNOWN
    assert uow.active_transaction is transaction
    assert transaction.rollback_calls == 1
    assert not hasattr(transaction, "resolve_unknown")
    assert not hasattr(uow, "resolve_unknown")
    with pytest.raises(NestedTransactionError):
        uow.begin()


def test_unknown_errors_require_identity_but_not_resolution_key():
    identity = TransactionIdentity(
        transaction_id="tx-1",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )

    commit_error = CommitAttemptError(identity)
    rollback_error = RollbackAttemptError(identity)

    assert commit_error.transaction_identity is identity
    assert commit_error.durable_resolution_key is None
    assert rollback_error.transaction_identity is identity
    assert rollback_error.durable_resolution_key is None
    with pytest.raises(TransactionIdentityError):
        CommitAttemptError(None)  # type: ignore[arg-type]
    with pytest.raises(TransactionIdentityError):
        RollbackAttemptError(None)  # type: ignore[arg-type]


def test_confirmed_rollback_differs_from_unknown_commit():
    rollback_transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:1"
    ).begin()
    rollback_outcome = rollback_transaction.rollback()
    unknown_transaction = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        commit_result=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
    ).begin()
    unknown_outcome = unknown_transaction.commit()

    assert rollback_outcome.kind == RollbackOutcomeKind.CONFIRMED_ROLLBACK
    assert rollback_transaction.state == TransactionState.ROLLED_BACK
    assert unknown_outcome.kind == CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN
    assert unknown_transaction.state == TransactionState.UNKNOWN


def test_double_commit_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:1"
    ).begin()
    transaction.commit()

    with pytest.raises(TransactionStateError):
        transaction.commit()


def test_commit_after_rollback_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:1"
    ).begin()
    transaction.rollback()

    with pytest.raises(TransactionStateError):
        transaction.commit()


def test_rollback_after_commit_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:1"
    ).begin()
    transaction.commit()

    with pytest.raises(TransactionStateError):
        transaction.rollback()


def test_commit_after_unknown_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        commit_result=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
    ).begin()
    transaction.commit()

    with pytest.raises(TransactionStateError):
        transaction.commit()


def test_rollback_after_unknown_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        commit_result=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
    ).begin()
    transaction.commit()

    with pytest.raises(TransactionStateError):
        transaction.rollback()


def test_repository_use_after_commit_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:1"
    ).begin()
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    ).bind_transaction(transaction)
    transaction.commit()

    with pytest.raises(TransactionStateError):
        repository.read()


def test_repository_use_after_rollback_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:1"
    ).begin()
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    ).bind_transaction(transaction)
    transaction.rollback()

    with pytest.raises(TransactionStateError):
        repository.read()


def test_repository_use_after_unknown_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        commit_result=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
    ).begin()
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    ).bind_transaction(transaction)
    transaction.commit()

    with pytest.raises(TransactionStateError):
        repository.read()


def test_nested_transaction_is_rejected():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")
    uow.begin()

    with pytest.raises(NestedTransactionError):
        uow.begin_nested(policy=NestedTransactionPolicy.FORBID)


def test_new_transaction_after_commit():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")
    first = uow.begin()
    first.commit()

    second = uow.begin()

    assert second is not first
    assert uow.active_transaction is second


def test_new_transaction_after_rollback():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")
    first = uow.begin()
    first.rollback()

    second = uow.begin()

    assert second is not first
    assert uow.active_transaction is second


def test_cross_backend_transaction_identity_mismatch():
    transaction = FakeUnitOfWork(
        backend_identity="fake:b", owner_id="owner:1"
    ).begin()
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    )

    with pytest.raises(TransactionBackendMismatchError):
        repository.bind_transaction(transaction)


def test_repository_access_outside_owner_transaction_rejected():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a", owner_id="owner:2"
    ).begin()
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    )

    with pytest.raises(TransactionOwnershipError):
        repository.bind_transaction(transaction)

    with pytest.raises(TransactionOwnershipError):
        FakeRepository(
            backend_identity="fake:a",
            owner_id="owner:1",
        ).mutate()


def test_repository_binding_to_different_transaction_rejected():
    uow = FakeUnitOfWork(backend_identity="fake:a", owner_id="owner:1")
    first = uow.begin()
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    ).bind_transaction(first)
    first.rollback()
    second = uow.begin()

    with pytest.raises(TransactionOwnershipError):
        repository.bind_transaction(second)


def test_unknown_commit_outcome_never_confirms_commit():
    uow = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
        commit_result=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
    )
    transaction = uow.begin()

    outcome = transaction.commit()

    assert outcome.kind == CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN
    assert outcome.durable_resolution_key is None
    assert outcome.resolution_hint is not None
    assert "backend-specific trusted resolver" in outcome.resolution_hint
    assert transaction.state == TransactionState.UNKNOWN
    assert uow.active_transaction is transaction


def test_read_only_transaction_rejects_mutation_but_allows_read():
    transaction = FakeUnitOfWork(
        backend_identity="fake:a",
        owner_id="owner:1",
    ).begin(intent=TransactionIntent.READ_ONLY)
    repository = FakeRepository(
        backend_identity="fake:a",
        owner_id="owner:1",
    ).bind_transaction(transaction)

    repository.read()
    with pytest.raises(ReadOnlyTransactionError):
        repository.mutate()


def test_commit_outcome_direct_construction_validates_invariants():
    identity = TransactionIdentity(
        transaction_id="tx-outcome",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )

    committed = CommitOutcome(
        kind=CommitOutcomeKind.CONFIRMED_COMMIT,
        transaction_identity=identity,
    )
    unknown = CommitOutcome(
        kind=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
        transaction_identity=identity,
        resolution_hint=COMMIT_UNKNOWN_RESOLUTION_HINT,
    )

    assert committed.kind == CommitOutcomeKind.CONFIRMED_COMMIT
    assert unknown.kind == CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN
    assert unknown.transaction_identity is identity
    assert unknown.durable_resolution_key is None


def test_unknown_commit_with_durable_resolution_key_keeps_it_as_locator():
    identity = TransactionIdentity(
        transaction_id="tx-outcome",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )
    lookup_key = "fake-record:operation-42"

    outcome = CommitOutcome.commit_outcome_unknown(
        identity,
        durable_resolution_key=lookup_key,
    )

    assert outcome.transaction_identity is identity
    assert outcome.durable_resolution_key == lookup_key
    assert outcome.durable_resolution_key != identity.transaction_id
    assert outcome.kind == CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN
    assert "backend-specific trusted resolver" in outcome.resolution_hint


def test_commit_outcome_direct_construction_rejects_invalid_metadata():
    identity = TransactionIdentity(
        transaction_id="tx-outcome",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )

    with pytest.raises(TransactionOutcomeError):
        CommitOutcome(
            kind=CommitOutcomeKind.CONFIRMED_COMMIT,
            transaction_identity=identity,
            durable_resolution_key="fake-record:contradictory",
        )
    with pytest.raises(TransactionOutcomeError):
        CommitOutcome(
            kind=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
            transaction_identity=identity,
            durable_resolution_key="",
            resolution_hint="resolve",
        )
    with pytest.raises(TransactionOutcomeError):
        CommitOutcome(
            kind=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
            transaction_identity=identity,
            durable_resolution_key="fake-record:valid",
            resolution_hint="wrong hint",
        )
    with pytest.raises(TransactionOutcomeError):
        CommitOutcome(
            kind=CommitOutcomeKind.CONFIRMED_COMMIT,
            transaction_identity=object(),
        )
    with pytest.raises(TransactionOutcomeError):
        CommitOutcome(
            kind=CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
            transaction_identity=object(),
            durable_resolution_key="fake-record:valid",
            resolution_hint=COMMIT_UNKNOWN_RESOLUTION_HINT,
        )
    with pytest.raises(TransactionOutcomeError):
        CommitOutcome(
            kind=CommitOutcomeKind.CONFIRMED_COMMIT,
            transaction_identity=None,
        )


def test_rollback_outcome_direct_construction_validates_invariants():
    identity = TransactionIdentity(
        transaction_id="tx-outcome",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )

    rolled_back = RollbackOutcome(
        kind=RollbackOutcomeKind.CONFIRMED_ROLLBACK,
        transaction_identity=identity,
    )
    unknown = RollbackOutcome(
        kind=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
        transaction_identity=identity,
        resolution_hint=ROLLBACK_UNKNOWN_RESOLUTION_HINT,
    )

    assert rolled_back.kind == RollbackOutcomeKind.CONFIRMED_ROLLBACK
    assert unknown.kind == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN
    assert unknown.transaction_identity is identity
    assert unknown.durable_resolution_key is None


def test_outcome_transaction_identity_annotations_are_required():
    assert get_type_hints(CommitOutcome)["transaction_identity"] is TransactionIdentity
    assert get_type_hints(RollbackOutcome)["transaction_identity"] is TransactionIdentity


def test_unknown_rollback_with_durable_resolution_key_keeps_it_as_locator():
    identity = TransactionIdentity(
        transaction_id="tx-outcome",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )
    lookup_key = "fake-record:rollback-42"

    outcome = RollbackOutcome.rollback_outcome_unknown(
        identity,
        durable_resolution_key=lookup_key,
    )

    assert outcome.transaction_identity is identity
    assert outcome.durable_resolution_key == lookup_key
    assert outcome.durable_resolution_key != identity.transaction_id
    assert outcome.kind == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN
    assert "backend-specific trusted resolver" in outcome.resolution_hint


def test_rollback_outcome_direct_construction_rejects_invalid_metadata():
    identity = TransactionIdentity(
        transaction_id="tx-outcome",
        backend_identity="fake:a",
        owner_id="owner:1",
        intent=TransactionIntent.READ_WRITE,
    )

    with pytest.raises(TransactionOutcomeError):
        RollbackOutcome(
            kind=RollbackOutcomeKind.CONFIRMED_ROLLBACK,
            transaction_identity=identity,
            resolution_hint="contradictory",
        )
    with pytest.raises(TransactionOutcomeError):
        RollbackOutcome(
            kind=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
            transaction_identity=identity,
            durable_resolution_key="",
            resolution_hint="resolve",
        )
    with pytest.raises(TransactionOutcomeError):
        RollbackOutcome(
            kind=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
            transaction_identity=identity,
            durable_resolution_key="fake-record:valid",
            resolution_hint="wrong hint",
        )
    with pytest.raises(TransactionOutcomeError):
        RollbackOutcome(
            kind=RollbackOutcomeKind.CONFIRMED_ROLLBACK,
            transaction_identity=object(),
        )
    with pytest.raises(TransactionOutcomeError):
        RollbackOutcome(
            kind=RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
            transaction_identity=object(),
            durable_resolution_key="fake-record:valid",
            resolution_hint=ROLLBACK_UNKNOWN_RESOLUTION_HINT,
        )
    with pytest.raises(TransactionOutcomeError):
        RollbackOutcome(
            kind=RollbackOutcomeKind.CONFIRMED_ROLLBACK,
            transaction_identity=None,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("transaction_id", ""),
        ("backend_identity", " "),
        ("owner_id", ""),
    ],
)
def test_transaction_identity_rejects_empty_required_fields(field, value):
    values = {
        "transaction_id": "tx-1",
        "backend_identity": "fake:a",
        "owner_id": "owner:1",
        "intent": TransactionIntent.READ_WRITE,
    }
    values[field] = value

    with pytest.raises(TransactionIdentityError):
        TransactionIdentity(**values)
