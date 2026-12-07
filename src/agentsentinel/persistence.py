"""Backend-neutral persistence contracts for the payment safety boundary."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal, Protocol, runtime_checkable

from agentsentinel.payment_policy import AuthenticatedScope, AuthorizationRepository, PolicyDecision
from agentsentinel.schema.payment import PaymentAuthorization, PaymentIntent
from agentsentinel.schema.payment_telemetry import PaymentTelemetryEvent


@runtime_checkable
class PersistenceIdentity(Protocol):
    @property
    def persistence_identity(self) -> str:
        """Stable identity for stores that must share safety state."""
        ...


class TransactionIntent(str, Enum):
    READ_ONLY = "READ_ONLY"
    READ_WRITE = "READ_WRITE"


class TransactionState(str, Enum):
    OPEN = "OPEN"
    COMMITTED = "COMMITTED"
    ROLLED_BACK = "ROLLED_BACK"
    UNKNOWN = "UNKNOWN"


class NestedTransactionPolicy(str, Enum):
    FORBID = "FORBID"


class CommitOutcomeKind(str, Enum):
    CONFIRMED_COMMIT = "CONFIRMED_COMMIT"
    COMMIT_OUTCOME_UNKNOWN = "COMMIT_OUTCOME_UNKNOWN"


class RollbackOutcomeKind(str, Enum):
    CONFIRMED_ROLLBACK = "CONFIRMED_ROLLBACK"
    ROLLBACK_OUTCOME_UNKNOWN = "ROLLBACK_OUTCOME_UNKNOWN"


@dataclass(frozen=True)
class TransactionIdentity:
    """Identifies one transaction, its backend, and exactly one owner."""

    transaction_id: str
    backend_identity: str
    owner_id: str
    intent: TransactionIntent

    def __post_init__(self) -> None:
        for field_name in ("transaction_id", "backend_identity", "owner_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise TransactionIdentityError(
                    f"{field_name} must be a non-empty string"
                )
        if not isinstance(self.intent, TransactionIntent):
            raise TransactionIdentityError("intent must be a TransactionIntent")


@dataclass(frozen=True)
class CommitOutcome:
    """Result of a transaction close attempt.

    COMMIT_OUTCOME_UNKNOWN is not evidence that an external side effect may be
    repeated. A durable resolution key, when present, is only a lookup locator;
    only a backend-specific trusted resolver may inspect authoritative state.
    This generic contract cannot resolve UNKNOWN transactions.
    """

    kind: CommitOutcomeKind
    transaction_identity: TransactionIdentity
    durable_resolution_key: str | None = None
    resolution_hint: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, CommitOutcomeKind):
            raise TransactionOutcomeError("kind must be a CommitOutcomeKind")
        if not isinstance(self.transaction_identity, TransactionIdentity):
            raise TransactionOutcomeError(
                "transaction_identity must be a valid TransactionIdentity"
            )
        if self.transaction_identity is not None and not isinstance(
            self.transaction_identity, TransactionIdentity
        ):
            raise TransactionOutcomeError(
                "transaction_identity must be a valid TransactionIdentity"
            )
        if self.kind == CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN:
            if self.durable_resolution_key is not None and (
                not isinstance(self.durable_resolution_key, str)
                or not self.durable_resolution_key.strip()
            ):
                raise TransactionOutcomeError(
                    "durable_resolution_key must be non-empty when provided"
                )
            if self.resolution_hint != COMMIT_UNKNOWN_RESOLUTION_HINT:
                raise TransactionOutcomeError(
                    "unknown commit outcomes require the safety resolution hint"
                )
        elif self.kind == CommitOutcomeKind.CONFIRMED_COMMIT:
            if self.durable_resolution_key is not None or self.resolution_hint is not None:
                raise TransactionOutcomeError(
                    "confirmed commit or rollback outcomes cannot carry unknown-outcome metadata"
                )

    @classmethod
    def confirmed_commit(
        cls, transaction_identity: TransactionIdentity
    ) -> "CommitOutcome":
        return cls(
            CommitOutcomeKind.CONFIRMED_COMMIT,
            transaction_identity,
        )

    @classmethod
    def commit_outcome_unknown(
        cls,
        transaction_identity: TransactionIdentity,
        *,
        durable_resolution_key: str | None = None,
    ) -> "CommitOutcome":
        if durable_resolution_key is not None and (
            not isinstance(durable_resolution_key, str)
            or not durable_resolution_key.strip()
        ):
            raise TransactionIdentityError(
                "durable_resolution_key must be non-empty when provided"
            )
        return cls(
            CommitOutcomeKind.COMMIT_OUTCOME_UNKNOWN,
            transaction_identity,
            durable_resolution_key=durable_resolution_key,
            resolution_hint=COMMIT_UNKNOWN_RESOLUTION_HINT,
        )


class TransactionError(RuntimeError):
    pass


COMMIT_UNKNOWN_RESOLUTION_HINT = (
    "The commit outcome is unknown. A durable resolution key, if present, is "
    "only a lookup locator for a backend-specific trusted resolver; no generic "
    "resolution is supported."
)

ROLLBACK_UNKNOWN_RESOLUTION_HINT = (
    "The rollback outcome is unknown. A durable resolution key, if present, is "
    "only a lookup locator for a backend-specific trusted resolver; no generic "
    "resolution is supported."
)


class TransactionOutcomeError(TransactionError):
    pass


class TransactionIdentityError(TransactionError):
    pass


class CommitAttemptError(TransactionError):
    """A commit attempt failed before its outcome could be confirmed.

    Implementations that lose confirmation must set the transaction state to
    UNKNOWN and retain its transaction identity. A durable resolution key is
    optional and is only a lookup locator for a backend-specific trusted
    resolver, not evidence of the outcome. They must not raise this as a
    confirmed rollback.
    """

    def __init__(
        self,
        transaction_identity: TransactionIdentity,
        *,
        durable_resolution_key: str | None = None,
    ) -> None:
        if not isinstance(transaction_identity, TransactionIdentity):
            raise TransactionIdentityError(
                "transaction_identity must be a valid TransactionIdentity"
            )
        self.transaction_identity = transaction_identity
        if durable_resolution_key is not None and (
            not isinstance(durable_resolution_key, str)
            or not durable_resolution_key.strip()
        ):
            raise TransactionIdentityError(
                "durable_resolution_key must be non-empty when provided"
            )
        self.durable_resolution_key = durable_resolution_key
        super().__init__("commit outcome unknown")

    @property
    def resolution_hint(self) -> str:
        return COMMIT_UNKNOWN_RESOLUTION_HINT


@dataclass(frozen=True)
class RollbackOutcome:
    """Result of a rollback attempt.

    A durable resolution key, when present, is only a lookup locator. An
    UNKNOWN transaction cannot be resolved by this generic contract; only a
    backend-specific trusted resolver may inspect authoritative durable state.
    """

    kind: RollbackOutcomeKind
    transaction_identity: TransactionIdentity
    durable_resolution_key: str | None = None
    resolution_hint: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, RollbackOutcomeKind):
            raise TransactionOutcomeError("kind must be a RollbackOutcomeKind")
        if not isinstance(self.transaction_identity, TransactionIdentity):
            raise TransactionOutcomeError(
                "transaction_identity must be a valid TransactionIdentity"
            )
        if self.transaction_identity is not None and not isinstance(
            self.transaction_identity, TransactionIdentity
        ):
            raise TransactionOutcomeError(
                "transaction_identity must be a valid TransactionIdentity"
            )
        if self.kind == RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN:
            if self.durable_resolution_key is not None and (
                not isinstance(self.durable_resolution_key, str)
                or not self.durable_resolution_key.strip()
            ):
                raise TransactionOutcomeError(
                    "durable_resolution_key must be non-empty when provided"
                )
            if self.resolution_hint != ROLLBACK_UNKNOWN_RESOLUTION_HINT:
                raise TransactionOutcomeError(
                    "unknown rollback outcomes require the safety resolution hint"
                )
        elif self.kind == RollbackOutcomeKind.CONFIRMED_ROLLBACK:
            if self.durable_resolution_key is not None or self.resolution_hint is not None:
                raise TransactionOutcomeError(
                    "confirmed rollback outcomes cannot carry unknown-outcome metadata"
                )

    @classmethod
    def confirmed_rollback(
        cls, transaction_identity: TransactionIdentity
    ) -> "RollbackOutcome":
        return cls(
            RollbackOutcomeKind.CONFIRMED_ROLLBACK,
            transaction_identity,
        )

    @classmethod
    def rollback_outcome_unknown(
        cls,
        transaction_identity: TransactionIdentity,
        *,
        durable_resolution_key: str | None = None,
    ) -> "RollbackOutcome":
        if durable_resolution_key is not None and (
            not isinstance(durable_resolution_key, str)
            or not durable_resolution_key.strip()
        ):
            raise TransactionIdentityError(
                "durable_resolution_key must be non-empty when provided"
            )
        return cls(
            RollbackOutcomeKind.ROLLBACK_OUTCOME_UNKNOWN,
            transaction_identity,
            durable_resolution_key=durable_resolution_key,
            resolution_hint=ROLLBACK_UNKNOWN_RESOLUTION_HINT,
        )


class RollbackAttemptError(TransactionError):
    """Rollback outcome could not be established.

    The transaction identity remains mandatory. A durable resolution key is
    optional and is only a lookup locator for a backend-specific trusted
    resolver, not evidence of the outcome.
    """

    def __init__(
        self,
        transaction_identity: TransactionIdentity,
        *,
        durable_resolution_key: str | None = None,
        rollback_detail: str | None = None,
    ) -> None:
        if not isinstance(transaction_identity, TransactionIdentity):
            raise TransactionIdentityError(
                "transaction_identity must be a valid TransactionIdentity"
            )
        self.transaction_identity = transaction_identity
        if durable_resolution_key is not None and (
            not isinstance(durable_resolution_key, str)
            or not durable_resolution_key.strip()
        ):
            raise TransactionIdentityError(
                "durable_resolution_key must be non-empty when provided"
            )
        self.durable_resolution_key = durable_resolution_key
        self.rollback_detail = rollback_detail
        super().__init__("rollback outcome unknown")

    @property
    def resolution_hint(self) -> str:
        return ROLLBACK_UNKNOWN_RESOLUTION_HINT


class TransactionBodyRollbackError(TransactionError):
    """A body exception and rollback failure are both visible."""

    def __init__(
        self,
        body_exception: BaseException,
        rollback_error: RollbackAttemptError | RollbackOutcome,
    ) -> None:
        self.body_exception = body_exception
        if isinstance(rollback_error, RollbackAttemptError):
            self.rollback_error = rollback_error
            self.rollback_outcome = None
        else:
            self.rollback_error = None
            self.rollback_outcome = rollback_error
        super().__init__(
            f"transaction body failed ({type(body_exception).__name__}) "
            "and rollback outcome is unknown"
        )


class TransactionStateError(TransactionError):
    pass


class TransactionOwnershipError(TransactionError):
    pass


class TransactionBackendMismatchError(TransactionError):
    pass


class NestedTransactionError(TransactionError):
    pass


class ReadOnlyTransactionError(TransactionError):
    pass


@runtime_checkable
class Transaction(Protocol):
    """One backend transaction with one clearly defined owner."""

    @property
    def identity(self) -> TransactionIdentity:
        ...

    @property
    def state(self) -> TransactionState:
        ...

    def require_owner(self, owner_id: str) -> None:
        ...

    def require_read_write(self) -> None:
        ...

    def commit(self) -> CommitOutcome:
        """Commit may raise CommitAttemptError; ordinary body exceptions are rollback."""
        ...

    def rollback(self) -> RollbackOutcome:
        ...

    def begin_nested(
        self,
        *,
        policy: NestedTransactionPolicy = NestedTransactionPolicy.FORBID,
    ) -> "Transaction":
        ...


@runtime_checkable
class UnitOfWork(Protocol):
    """Owns transaction creation and exposes no implicit cross-store context."""

    @property
    def backend_identity(self) -> str:
        ...

    @property
    def owner_id(self) -> str:
        ...

    @property
    def active_transaction(self) -> Transaction | None:
        ...

    def begin(
        self,
        *,
        intent: TransactionIntent = TransactionIntent.READ_WRITE,
    ) -> Transaction:
        ...

    def begin_nested(
        self,
        *,
        policy: NestedTransactionPolicy = NestedTransactionPolicy.FORBID,
    ) -> Transaction:
        ...

    def __enter__(self) -> Transaction:
        ...

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        ...


@runtime_checkable
class TransactionScopedRepository(Protocol):
    """Repository bound to one transaction context."""

    @property
    def owning_transaction(self) -> Transaction | None:
        ...

    def bind_transaction(self, transaction: Transaction) -> "TransactionScopedRepository":
        ...

    def require_usable_transaction(self, *, write: bool = False) -> Transaction:
        """Require an open transaction; write=True additionally requires READ_WRITE."""
        ...


@runtime_checkable
class PaymentOperationRepository(Protocol):
    def reserve_intent(
        self,
        intent: PaymentIntent,
        context: AuthenticatedScope,
        fingerprint: str,
        provider_mode: str = "MOCK",
    ) -> object:
        ...

    def finish(self, operation_id: str, fingerprint: str, result: object) -> None:
        ...

    def mark_dispatch_intent(
        self,
        operation_id: str,
        fingerprint: str,
        *,
        require_kill_switch: bool = False,
    ) -> bool:
        ...


@runtime_checkable
class AuthorizationRepositoryAndConsumer(AuthorizationRepository, Protocol):
    def claim(
        self,
        context: AuthenticatedScope,
        intent: PaymentIntent,
        decision: PolicyDecision,
        *,
        require_kill_switch: bool = False,
    ) -> bool:
        ...


@runtime_checkable
class KillSwitchRepository(Protocol):
    def is_kill_switch_active(self) -> bool:
        ...


@runtime_checkable
class TransactionScopedPaymentOperationRepository(
    PaymentOperationRepository,
    TransactionScopedRepository,
    Protocol,
):
    """Existing operation repository behavior bound to one transaction.

    This protocol explicitly does not claim that a store sharing a SQLite path
    automatically shares a transaction. Sharing PersistenceIdentity is still
    only a backend/boundary hint.
    """


@runtime_checkable
class TransactionScopedAuthorizationConsumer(
    AuthorizationRepositoryAndConsumer,
    TransactionScopedRepository,
    Protocol,
):
    """Authorization-consumption behavior bound to the same transaction."""


@runtime_checkable
class TransactionScopedKillSwitchRepository(
    KillSwitchRepository,
    TransactionScopedRepository,
    Protocol,
):
    """Kill-switch reads bound to the transaction that uses them."""


@dataclass(frozen=True)
class StableRepositoryIdentity:
    """Opaque stable identity for resolving unknown commits."""

    kind: str
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("identity kind must be non-empty")
        if not isinstance(self.value, str) or not self.value.strip():
            raise ValueError("identity value must be non-empty")


@dataclass(frozen=True)
class ApprovalCreateRequest:
    intent: PaymentIntent
    context: AuthenticatedScope
    reason_codes: tuple[str, ...] = ("PENDING",)
    provider_mode: Literal["MOCK", "SANDBOX"] = "MOCK"


@dataclass(frozen=True)
class ApprovalDecisionRequest:
    approval_id: str
    request_fingerprint: str
    actor_role: str = "approver"
    reason_code: str = "APPROVED"


@dataclass(frozen=True)
class ApprovalRepositoryRecord:
    stable_identity: StableRepositoryIdentity
    status: str


@dataclass(frozen=True)
class IdempotencyReserveRequest:
    key_digest: str
    request_fingerprint: str
    operation_id: str
    intent_id: str
    trace_id: str
    canonical_request_json: str
    provider_mode: Literal["MOCK", "SANDBOX", "LIVE"]
    gateway_fingerprint: str
    requested_at: datetime


@dataclass(frozen=True)
class IdempotencyCompleteRequest:
    key_digest: str
    owner_token: str
    state: str
    response_json: str
    now: datetime


@dataclass(frozen=True)
class AuditVerificationResult:
    valid: bool
    records_checked: int
    first_broken_sequence: int | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class OutboxEntryRequest:
    event_id: str
    dedupe_key: str
    aggregate_type: Literal[
        "payment_operation",
        "approval",
        "authorization",
        "kill_switch",
        "reconciliation",
    ]
    aggregate_id: str
    transition_version: int
    event_ordinal: int
    event_type: str
    canonical_event: str


@dataclass(frozen=True)
class OutboxClaimRequest:
    lease_owner: str
    lease_seconds: int
    batch_size: int


@dataclass(frozen=True)
class OutboxClaim:
    event_id: str
    dedupe_key: str
    canonical_event: str
    lease_owner: str
    lease_generation: int


@dataclass(frozen=True)
class OutboxAckRequest:
    event_id: str
    lease_owner: str
    lease_generation: int


@dataclass(frozen=True)
class RecoveryRequest:
    operation_id: str
    expected_fingerprint: str
    stale_before: datetime
    limit: int | None = None


@dataclass(frozen=True)
class RecoveryRepositoryResult:
    outcome: str
    stable_operation_identity: StableRepositoryIdentity
    transitioned: bool


@dataclass(frozen=True)
class ReconciliationRepositoryResult:
    outcome: str
    stable_operation_identity: StableRepositoryIdentity


@runtime_checkable
class ApprovalRepository(TransactionScopedRepository, Protocol):
    """Approval lifecycle scoped to one transaction."""

    def create_approval(
        self, request: ApprovalCreateRequest
    ) -> ApprovalRepositoryRecord:
        ...

    def approve(
        self, request: ApprovalDecisionRequest
    ) -> ApprovalRepositoryRecord:
        ...

    def reject(
        self, request: ApprovalDecisionRequest
    ) -> ApprovalRepositoryRecord:
        ...

    def expire(
        self,
        *,
        now: datetime,
        approval_id: str | None = None,
    ) -> tuple[ApprovalRepositoryRecord, ...]:
        ...


@runtime_checkable
class APIIdempotencyRepository(TransactionScopedRepository, Protocol):
    """API idempotency reservation and owner-fenced completion."""

    def reserve(self, request: IdempotencyReserveRequest) -> StableRepositoryIdentity:
        ...

    def claim_recovery(
        self,
        *,
        key_digest: str,
        now: datetime,
    ) -> StableRepositoryIdentity:
        ...

    def complete(self, request: IdempotencyCompleteRequest) -> bool:
        ...


@runtime_checkable
class AuditRepository(TransactionScopedRepository, Protocol):
    """Stable-ID audit append and verification scoped to a transaction."""

    def append(
        self, event: PaymentTelemetryEvent
    ) -> Literal["appended", "duplicate"]:
        ...

    def verify(self) -> AuditVerificationResult:
        ...


@runtime_checkable
class OutboxRepository(TransactionScopedRepository, Protocol):
    """Durable outbox intent and lease-fenced publication metadata."""

    def insert(self, request: OutboxEntryRequest) -> StableRepositoryIdentity:
        ...

    def claim(
        self, request: OutboxClaimRequest
    ) -> tuple[OutboxClaim, ...]:
        ...

    def acknowledge(self, request: OutboxAckRequest) -> bool:
        ...


@runtime_checkable
class RecoveryRepository(TransactionScopedRepository, Protocol):
    """Targeted and bounded stale-operation recovery."""

    def recover_operation(
        self, request: RecoveryRequest
    ) -> RecoveryRepositoryResult:
        ...

    def recover_stale_operations(
        self, request: RecoveryRequest
    ) -> tuple[RecoveryRepositoryResult, ...]:
        ...


@runtime_checkable
class ReconciliationRepository(TransactionScopedRepository, Protocol):
    """Snapshot-checked read-only reconciliation transitions."""

    def snapshot(
        self, operation_id: str
    ) -> StableRepositoryIdentity:
        ...

    def reconcile(
        self, operation_id: str
    ) -> ReconciliationRepositoryResult:
        ...
