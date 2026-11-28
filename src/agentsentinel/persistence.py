"""Backend-neutral persistence contracts for the payment safety boundary."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from agentsentinel.payment_policy import AuthenticatedScope, AuthorizationRepository, PolicyDecision
from agentsentinel.schema.payment import PaymentAuthorization, PaymentIntent


@runtime_checkable
class PersistenceIdentity(Protocol):
    @property
    def persistence_identity(self) -> str:
        """Stable identity for stores that must share safety state."""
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
