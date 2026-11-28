"""Pre-execution gateway with fake tests and explicit manual Sandbox execution."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal, Protocol

from pydantic import field_validator

from agentsentinel.payment_policy import AuthenticatedScope, PaymentPolicy, PolicyDecision, PolicyAudit, POLICY_VERSION
from agentsentinel.payment_provider import ProviderMode, ProviderModeConfig
from agentsentinel.schema.payment import PaymentIntent, PaymentModel, _check_id
from agentsentinel.schema.payment_telemetry import PaymentTelemetryEvent
from agentsentinel.observability.payment_events import (
    PaymentTelemetryPublisher,
    build_payment_event,
)

GatewayStatus = Literal["REJECTED", "REVIEW_REQUIRED", "IN_PROGRESS", "COMPLETED", "UNCERTAIN"]
GatewayReason = Literal[
    "POLICY_BLOCK", "POLICY_REVIEW", "POLICY_FAILURE", "EXECUTED_FAKE", "EXECUTED_SANDBOX",
    "OPERATION_CONFLICT", "OPERATION_RESERVATION_FAILED", "OPERATION_IN_PROGRESS",
    "AUTHORIZATION_CONSUMPTION_FAILED", "EXECUTION_DISABLED", "PROVIDER_OUTCOME_UNCERTAIN",
    "OPERATION_FINALIZATION_FAILED", "RECONCILIATION_REQUIRED", "VERIFIED_COMPLETED", "VERIFIED_NO_PAYMENT",
    "KILL_SWITCH_ACTIVE", "RECOVERY_NOT_DISPATCHED", "DISPATCH_INTENT_FAILED",
    "PROVIDER_CONFIRMED_FAILURE",
    "LIVE_EXECUTION_DISABLED",
]


class GatewayResult(PaymentModel):
    """Safe response. A missing decision means evaluation did not finish."""

    operation_id: str
    provider_mode: ProviderMode = "MOCK"
    decision: PolicyDecision | None
    status: GatewayStatus
    reason_codes: tuple[GatewayReason, ...]
    provider_order_id: str | None = None
    provider_capture_id: str | None = None

    @field_validator("operation_id")
    @classmethod
    def valid_operation_id(cls, value: str) -> str:
        return _check_id(value, "operation identifier")

    @field_validator("provider_order_id", "provider_capture_id")
    @classmethod
    def valid_provider_id(cls, value: str | None) -> str | None:
        return None if value is None else _check_id(value, "provider identifier")


@dataclass(frozen=True)
class ApprovalRequired:
    approval_id: str
    decision: PolicyDecision


class AdapterOutcome(PaymentModel):
    """Sanitized adapter output; never a raw provider response."""

    status: Literal["COMPLETED", "FAILED", "ORDER_CREATED", "CAPTURE_COMPLETED"]
    provider_order_id: str | None = None
    provider_capture_id: str | None = None

    @field_validator("provider_order_id", "provider_capture_id")
    @classmethod
    def valid_provider_id(cls, value: str | None) -> str | None:
        return None if value is None else _check_id(value, "provider identifier")


class ProtectedAdapter(Protocol):
    def execute(self, intent: PaymentIntent) -> AdapterOutcome: ...


class TestOnlyAdapter(ABC):
    """Explicit Day 6 fake marker. Python inheritance is not a deployment boundary."""

    @abstractmethod
    def execute(self, intent: PaymentIntent) -> AdapterOutcome:
        ...


class SandboxOnlyAdapter(ABC):
    """Explicit manual Sandbox adapter marker; never grants agent access to credentials."""

    @abstractmethod
    def execute(self, intent: PaymentIntent) -> AdapterOutcome:
        ...


class LiveOnlyAdapter(ABC):
    """Reserved adapter boundary; LIVE execution remains unconditionally disabled."""

    @abstractmethod
    def execute(self, intent: PaymentIntent) -> AdapterOutcome:
        ...


class AuthorizationConsumer(Protocol):
    def claim(
        self,
        context: AuthenticatedScope,
        intent: PaymentIntent,
        decision: PolicyDecision,
        *,
        require_kill_switch: bool = False,
    ) -> bool:
        """Atomically admit execution and consume its authoritative authorization."""
        ...


@dataclass(frozen=True)
class Reservation:
    state: Literal["NEW", "RESERVED", "CLAIMED", "COMPLETED", "REJECTED", "REVIEW_REQUIRED", "UNCERTAIN", "CONFLICT", "SAFETY_BLOCK"]
    result: GatewayResult | None = None
    guard_reason: Literal["OPERATION_LOOP_LIMIT", "TRACE_LOOP_LIMIT", "DAILY_BUDGET_LIMIT", "MERCHANT_BUDGET_LIMIT"] | None = None


class OperationStore(Protocol):
    def reserve(self, operation_id: str, fingerprint: str) -> Reservation:
        """Atomically insert RESERVED if absent; otherwise return existing state/result."""
        ...

    def finish(self, operation_id: str, fingerprint: str, result: GatewayResult) -> None:
        """Atomically transition only a matching RESERVED operation to a terminal state."""
        ...

    def mark_dispatch_intent(
        self, operation_id: str, fingerprint: str, *, require_kill_switch: bool = False
    ) -> bool:
        """Durably mark that a provider request may be sent before adapter invocation."""
        ...


class InMemoryOperationStore:
    """Single-process test prototype; not durable, distributed, or crash-safe."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._records: dict[str, tuple[str, Reservation]] = {}

    def reserve(self, operation_id: str, fingerprint: str) -> Reservation:
        with self._lock:
            existing = self._records.get(operation_id)
            if existing is None:
                reservation = Reservation("NEW")
                self._records[operation_id] = (fingerprint, Reservation("RESERVED"))
                return reservation
            previous_fingerprint, reservation = existing
            return Reservation("CONFLICT") if previous_fingerprint != fingerprint else reservation

    def finish(self, operation_id: str, fingerprint: str, result: GatewayResult) -> None:
        with self._lock:
            existing = self._records.get(operation_id)
            if (existing is None or existing[0] != fingerprint
                    or existing[1].state not in {"RESERVED", "CLAIMED"}):
                raise RuntimeError("operation is not reserved")
            self._records[operation_id] = (fingerprint, Reservation(result.status, result))

    def mark_dispatch_intent(
        self, operation_id: str, fingerprint: str, *, require_kill_switch: bool = False
    ) -> bool:
        with self._lock:
            existing = self._records.get(operation_id)
            if (existing is None or existing[0] != fingerprint
                    or existing[1].state != "RESERVED"):
                return False
            if require_kill_switch:
                return False
            return True


def _fingerprint(
    intent: PaymentIntent, context: AuthenticatedScope, provider_mode: ProviderMode = "MOCK"
) -> str:
    # Digest comparison prevents returning another request's existing result.
    material = intent.model_dump_json() + "|" + context.model_dump_json() + "|" + provider_mode
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _legacy_fingerprint(intent: PaymentIntent, context: AuthenticatedScope) -> str:
    """Pre-provider-mode fingerprint retained only to read existing MOCK operations."""
    material = intent.model_dump_json() + "|" + context.model_dump_json()
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class PaymentGateway:
    """Trusted application component. Never expose this object or dependencies to an agent."""

    def __init__(
        self,
        policy: PaymentPolicy,
        operations: OperationStore,
        consumer: AuthorizationConsumer,
        adapter: ProtectedAdapter | None = None,
        *, enable_sandbox_execution: bool = False,
        kill_switch: object | None = None,
        telemetry_publisher: PaymentTelemetryPublisher | None = None,
        provider_mode: ProviderModeConfig | None = None,
    ) -> None:
        self._policy = policy
        self._operations = operations
        self._consumer = consumer
        self._adapter = adapter
        self._enable_sandbox_execution = enable_sandbox_execution
        self._provider_mode = (
            ProviderModeConfig.from_environment() if provider_mode is None else provider_mode
        )
        if not isinstance(self._provider_mode, ProviderModeConfig):
            raise TypeError("provider_mode must be trusted ProviderModeConfig")
        self._kill_switch = kill_switch
        self._telemetry_publisher = telemetry_publisher
        if kill_switch is not None:
            identities = tuple(getattr(dependency, "persistence_identity", None) for dependency in
                               (operations, consumer, kill_switch))
            if all(identity is not None for identity in identities):
                if len(set(identities)) != 1:
                    raise ValueError("kill switch and payment stores must use the same persistence boundary")
            else:
                paths = tuple(getattr(dependency, "path", None) for dependency in
                              (operations, consumer, kill_switch))
                if any(path is None for path in paths):
                    raise ValueError("kill switch requires payment and approval stores with shared SQLite path")
                try:
                    resolved_paths = tuple(Path(path).resolve() for path in paths)
                except (OSError, TypeError, ValueError):
                    raise ValueError("kill switch store paths could not be verified") from None
                if len(set(resolved_paths)) != 1:
                    raise ValueError("kill switch and payment stores must use the same SQLite database")
        if isinstance(adapter, SandboxOnlyAdapter) and self._provider_mode.mode != "SANDBOX":
            raise ValueError("Sandbox adapter requires explicit SANDBOX provider mode")
        if isinstance(adapter, LiveOnlyAdapter) and self._provider_mode.mode != "LIVE":
            raise ValueError("LIVE adapter requires LIVE provider mode")
        if self._provider_mode.mode == "SANDBOX" and isinstance(adapter, TestOnlyAdapter):
            raise ValueError("SANDBOX mode cannot use a mock test adapter")
        if self._provider_mode.mode == "LIVE" and adapter is not None:
            raise ValueError("LIVE payment execution is disabled")

    @property
    def provider_mode(self) -> ProviderMode:
        return self._provider_mode.mode

    def submit(
        self, intent: PaymentIntent, context: AuthenticatedScope,
        *, advisory_signals: tuple[Literal["request_review"], ...] = (),
        approval_id: str | None = None,
    ) -> GatewayResult:
        started = time.perf_counter()
        if not isinstance(intent, PaymentIntent) or not isinstance(context, AuthenticatedScope):
            raise TypeError("validated intent and trusted application context are required")
        intent = PaymentIntent.model_validate(intent.model_dump(mode="python"))
        context = AuthenticatedScope.model_validate(context.model_dump(mode="python"))
        self._publish_telemetry(
            build_payment_event(
                event_type="PAYMENT_PROPOSED",
                trace_id=intent.trace_id,
                operation_id=intent.operation_id,
                payment_intent_id=intent.intent_id,
                approval_id=approval_id,
                action=intent.action,
                amount_text=str(intent.money.amount),
                currency=intent.money.currency,
                actor_role="application",
            )
        )
        result = self._submit_inner(
            intent, context, advisory_signals=advisory_signals, approval_id=approval_id
        )
        decision = result.decision.outcome if result.decision else None
        if result.decision is not None:
            self._publish_decision_event(intent, result.decision, approval_id=approval_id)
        result_types = {
            "COMPLETED": ("PAYMENT_COMPLETED",),
            "UNCERTAIN": ("PAYMENT_UNCERTAIN",),
            "REVIEW_REQUIRED": ("PAYMENT_REVIEW_REQUIRED",),
            "REJECTED": ("PAYMENT_BLOCKED", "PAYMENT_REJECTED"),
        }.get(result.status, ())
        if result.reason_codes == ("PROVIDER_CONFIRMED_FAILURE",):
            result_types = ("PAYMENT_FAILED",)
        if result_types:
            provider_outcome = (
                "created" if result.status == "COMPLETED" and intent.action == "create_order"
                else "captured" if result.status == "COMPLETED"
                else "failed" if result.reason_codes == ("PROVIDER_CONFIRMED_FAILURE",)
                else "uncertain" if result.status == "UNCERTAIN"
                else "blocked" if result.status == "REJECTED"
                else "not_started"
            )
            reason_codes = (
                tuple(dict.fromkeys((*result.decision.reason_codes, *result.reason_codes)))
                if result.reason_codes == ("PROVIDER_CONFIRMED_FAILURE",)
                and result.decision is not None
                else result.decision.reason_codes if result.decision is not None
                else result.reason_codes
            )
            for result_type in result_types:
                self._publish_telemetry(
                    build_payment_event(
                        event_type=result_type,
                        trace_id=intent.trace_id,
                        operation_id=intent.operation_id,
                        payment_intent_id=intent.intent_id,
                        action=intent.action,
                        amount_text=str(intent.money.amount),
                        currency=intent.money.currency,
                        gateway_decision=decision or ("BLOCK" if result.status == "REJECTED" else None),
                        policy_version=result.decision.policy_version if result.decision else None,
                        approval_id=(
                            result.decision.audit_metadata.approval_id if result.decision else approval_id
                        ),
                        reason_codes=reason_codes,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        provider_outcome_category=provider_outcome,
                        actor_role="application",
                    )
                )
        return result

    def _submit_inner(
        self, intent: PaymentIntent, context: AuthenticatedScope,
        *, advisory_signals: tuple[Literal["request_review"], ...] = (),
        approval_id: str | None = None,
    ) -> GatewayResult:
        """Context must originate at an authenticated app boundary, never from the AI."""
        if not isinstance(intent, PaymentIntent) or not isinstance(context, AuthenticatedScope):
            raise TypeError("validated intent and trusted application context are required")
        # model_copy/model_construct can bypass Pydantic validators; revalidate untrusted input.
        intent = PaymentIntent.model_validate(intent.model_dump(mode="python"))
        context = AuthenticatedScope.model_validate(context.model_dump(mode="python"))
        provider_mode = self.provider_mode
        fingerprint = _fingerprint(intent, context, provider_mode)
        try:
            # Durable stores can persist the bounded intent/context fields needed for recovery.
            reserve_intent = getattr(self._operations, "reserve_intent", None)
            reservation = (
                reserve_intent(intent, context, fingerprint, provider_mode)
                if reserve_intent is not None
                else self._operations.reserve(intent.operation_id, fingerprint)
            )
        except Exception:
            return self._result(intent, None, "REJECTED", "OPERATION_RESERVATION_FAILED")

        if reservation.state == "CONFLICT":
            return self._result(intent, None, "REJECTED", "OPERATION_CONFLICT")
        if reservation.state == "SAFETY_BLOCK":
            kind = "LOOP_LIMIT_EXCEEDED" if reservation.guard_reason in {"OPERATION_LOOP_LIMIT", "TRACE_LOOP_LIMIT"} else "BUDGET_EXCEEDED"
            if reservation.guard_reason is None:
                return self._result(intent, None, "REJECTED", "OPERATION_RESERVATION_FAILED")
            # A rejected pre-reservation attempt has no operation row to finalize.
            decision = PolicyDecision(
                decision_id="decision_" + hashlib.sha256(
                    f"{intent.operation_id}:{reservation.guard_reason}".encode("ascii")
                ).hexdigest()[:24], operation_id=intent.operation_id, outcome="BLOCK",
                reason_codes=(kind, reservation.guard_reason), policy_version=POLICY_VERSION,
                provider_mode=self.provider_mode,
                evaluated_at=datetime.now(timezone.utc),
                audit_metadata=PolicyAudit(authorization_lookup="skipped"),
            )
            return self._result(intent, decision, "REJECTED", "POLICY_BLOCK")
        if reservation.state == "RESERVED":
            return self._result(intent, None, "IN_PROGRESS", "OPERATION_IN_PROGRESS")
        if reservation.state == "CLAIMED":
            return self._result(intent, None, "UNCERTAIN", "RECONCILIATION_REQUIRED")
        if reservation.state != "NEW":
            if reservation.result is None:
                return self._result(intent, None, "UNCERTAIN", "OPERATION_FINALIZATION_FAILED")
            return reservation.result

        if self._kill_switch_is_active():
            return self._block_for_kill_switch(intent, fingerprint)

        try:
            decision = self._policy.evaluate(
                intent,
                context,
                advisory_signals=advisory_signals,
                provider_mode=provider_mode,
            )
        except Exception:
            return self._finalize(intent, fingerprint, None, "REJECTED", "POLICY_FAILURE")
        self._publish_decision_event(intent, decision, approval_id=approval_id)
        if decision.outcome == "BLOCK":
            return self._finalize(intent, fingerprint, decision, "REJECTED", "POLICY_BLOCK")
        if provider_mode == "LIVE":
            return self._finalize(
                intent, fingerprint, decision, "REJECTED", "LIVE_EXECUTION_DISABLED"
            )
        if decision.outcome == "REVIEW":
            return self._finalize(intent, fingerprint, decision, "REVIEW_REQUIRED", "POLICY_REVIEW")

        if self._kill_switch_is_active():
            return self._block_for_kill_switch(intent, fingerprint)

        # Real Sandbox execution requires an explicit trusted application opt-in.
        sandbox_enabled = (
            provider_mode == "SANDBOX"
            and self._enable_sandbox_execution
            and isinstance(self._adapter, SandboxOnlyAdapter)
        )
        mock_enabled = provider_mode == "MOCK" and isinstance(self._adapter, TestOnlyAdapter)
        if self._adapter is None or not (mock_enabled or sandbox_enabled):
            return self._finalize(intent, fingerprint, decision, "REJECTED", "EXECUTION_DISABLED")
        try:
            if self._kill_switch is None:
                consumed = self._consumer.claim(context, intent, decision)
            else:
                consumed = self._consumer.claim(
                    context,
                    intent,
                    decision,
                    require_kill_switch=True,
                )
        except Exception:
            consumed = False
        if consumed is not True:
            if self._kill_switch_is_active():
                return self._block_for_kill_switch(intent, fingerprint)
            return self._finalize(intent, fingerprint, decision, "REJECTED", "AUTHORIZATION_CONSUMPTION_FAILED")

        try:
            if self._kill_switch is None:
                marked = self._operations.mark_dispatch_intent(intent.operation_id, fingerprint)
            else:
                marked = self._operations.mark_dispatch_intent(
                    intent.operation_id, fingerprint, require_kill_switch=True
                )
        except Exception:
            return self._finalize(
                intent, fingerprint, decision, "REJECTED", "DISPATCH_INTENT_FAILED"
            )
        if marked is not True:
            if self._kill_switch_is_active():
                return self._block_for_kill_switch(intent, fingerprint)
            return self._finalize(
                intent, fingerprint, decision, "REJECTED", "DISPATCH_INTENT_FAILED"
            )

        self._publish_telemetry(
            build_payment_event(
                event_type="PAYMENT_DISPATCHED",
                trace_id=intent.trace_id,
                operation_id=intent.operation_id,
                payment_intent_id=intent.intent_id,
                action=intent.action,
                amount_text=str(intent.money.amount),
                currency=intent.money.currency,
                gateway_decision=decision.outcome,
                policy_version=decision.policy_version,
                approval_id=decision.audit_metadata.approval_id,
                reason_codes=decision.reason_codes,
                provider_outcome_category="not_started",
                actor_role="application",
            )
        )

        try:
            outcome = self._adapter.execute(intent)
            if not isinstance(outcome, AdapterOutcome):
                raise ValueError("fake adapter returned invalid outcome")
            if outcome.status == "FAILED":
                return self._finalize(
                    intent,
                    fingerprint,
                    decision,
                    "REJECTED",
                    "PROVIDER_CONFIRMED_FAILURE",
                )
            if sandbox_enabled:
                expected = "ORDER_CREATED" if intent.action == "create_order" else "CAPTURE_COMPLETED"
                if (outcome.status != expected or outcome.provider_order_id is None
                        or (intent.action == "capture_order" and outcome.provider_capture_id is None)):
                    raise ValueError("Sandbox adapter returned an uncertain outcome")
            elif outcome.status != "COMPLETED":
                raise ValueError("fake adapter returned invalid outcome")
        except Exception:
            # Timeout may occur after a provider accepted a request. Never retry here.
            return self._finalize(intent, fingerprint, decision, "UNCERTAIN", "PROVIDER_OUTCOME_UNCERTAIN")
        reason = "EXECUTED_SANDBOX" if sandbox_enabled else "EXECUTED_FAKE"
        return self._finalize(intent, fingerprint, decision, "COMPLETED", reason, outcome=outcome)

    def _kill_switch_is_active(self) -> bool:
        if self._kill_switch is None:
            return False
        read_state = getattr(self._kill_switch, "is_kill_switch_active", None)
        if not callable(read_state):
            return True
        try:
            state = read_state()
            return state if type(state) is bool else True
        except Exception:
            return True

    def _block_for_kill_switch(self, intent: PaymentIntent, fingerprint: str) -> GatewayResult:
        decision = PolicyDecision(
            decision_id="decision_" + hashlib.sha256(
                f"{intent.operation_id}:kill_switch_active".encode("ascii")
            ).hexdigest()[:24],
            operation_id=intent.operation_id,
            outcome="BLOCK",
            reason_codes=("KILL_SWITCH_ACTIVE",),
            policy_version=POLICY_VERSION,
            provider_mode=self.provider_mode,
            evaluated_at=datetime.now(timezone.utc),
            audit_metadata=PolicyAudit(authorization_lookup="skipped"),
        )
        self._publish_decision_event(intent, decision)
        return self._finalize(intent, fingerprint, decision, "REJECTED", "KILL_SWITCH_ACTIVE")

    def _publish_decision_event(
        self,
        intent: PaymentIntent,
        decision: PolicyDecision,
        *,
        approval_id: str | None = None,
    ) -> None:
        effective_approval_id = approval_id or decision.audit_metadata.approval_id
        self._publish_telemetry(
            build_payment_event(
                event_type="POLICY_EVALUATED",
                trace_id=intent.trace_id,
                operation_id=intent.operation_id,
                payment_intent_id=intent.intent_id,
                action=intent.action,
                amount_text=str(intent.money.amount),
                currency=intent.money.currency,
                gateway_decision=decision.outcome,
                policy_version=decision.policy_version,
                reason_codes=decision.reason_codes,
                approval_id=effective_approval_id,
                actor_role="application",
            )
        )

    def evaluate_approval_request(
        self,
        intent: PaymentIntent,
        context: AuthenticatedScope,
        *,
        advisory_signals: tuple[Literal["request_review"], ...] = (),
    ) -> PolicyDecision:
        """Evaluate a pending human-review request without reserving payment execution."""
        intent = PaymentIntent.model_validate(intent.model_dump(mode="python"))
        context = AuthenticatedScope.model_validate(context.model_dump(mode="python"))
        if self._kill_switch is None or self._kill_switch_is_active():
            return PolicyDecision(
                decision_id="decision_" + hashlib.sha256(
                    f"{intent.operation_id}:kill_switch_active".encode("ascii")
                ).hexdigest()[:24],
                operation_id=intent.operation_id,
                outcome="BLOCK",
                reason_codes=("KILL_SWITCH_ACTIVE",),
                policy_version=POLICY_VERSION,
                provider_mode=self.provider_mode,
                evaluated_at=datetime.now(timezone.utc),
                audit_metadata=PolicyAudit(authorization_lookup="skipped"),
            )
        decision = self._policy.evaluate(
            intent,
            context,
            advisory_signals=advisory_signals,
            allow_pending_approval=True,
            provider_mode=self.provider_mode,
        )
        if decision.outcome == "BLOCK" or self.provider_mode != "LIVE":
            return decision
        return decision.model_copy(
            update={
                "outcome": "BLOCK",
                "reason_codes": ("LIVE_EXECUTION_DISABLED",),
            }
        )

    def record_approval_request(self, intent: PaymentIntent, decision: PolicyDecision) -> None:
        """Persist the review decision after its exact approval record is durable."""
        if (
            decision.outcome != "REVIEW"
            or decision.operation_id != intent.operation_id
            or decision.provider_mode != self.provider_mode
        ):
            raise ValueError("a matching REVIEW decision is required")
        self._publish_telemetry(
            build_payment_event(
                event_type="PAYMENT_PROPOSED",
                trace_id=intent.trace_id,
                operation_id=intent.operation_id,
                payment_intent_id=intent.intent_id,
                action=intent.action,
                amount_text=str(intent.money.amount),
                currency=intent.money.currency,
                actor_role="application",
            )
        )
        self._publish_decision_event(intent, decision)
        self._publish_telemetry(
            build_payment_event(
                event_type="PAYMENT_REVIEW_REQUIRED",
                trace_id=intent.trace_id,
                operation_id=intent.operation_id,
                payment_intent_id=intent.intent_id,
                action=intent.action,
                amount_text=str(intent.money.amount),
                currency=intent.money.currency,
                gateway_decision="REVIEW",
                policy_version=decision.policy_version,
                reason_codes=decision.reason_codes,
                provider_outcome_category="not_started",
                actor_role="application",
            )
        )

    def _publish_telemetry(self, event: PaymentTelemetryEvent) -> None:
        if self._telemetry_publisher is None:
            return
        self._telemetry_publisher.publish(event)

    def validate_approval_store(self, approval_store: ApprovalRequestStore) -> None:
        if self._kill_switch is None:
            raise ValueError("human approval requires a trusted kill-switch store")
        identities = tuple(
            getattr(dependency, "persistence_identity", None)
            for dependency in (self._operations, self._consumer, self._kill_switch, approval_store)
        )
        if all(identity is not None for identity in identities):
            if len(set(identities)) != 1:
                raise ValueError("approval and payment stores must share one persistence boundary")
            return

        paths = tuple(
            getattr(dependency, "path", None)
            for dependency in (self._operations, self._consumer, self._kill_switch, approval_store)
        )
        if any(path is None for path in paths):
            raise ValueError("human approval requires shared durable safety stores")
        try:
            resolved_paths = tuple(Path(path).resolve() for path in paths)
        except (OSError, TypeError, ValueError):
            raise ValueError("human approval store paths could not be verified") from None
        if len(set(resolved_paths)) != 1:
            raise ValueError("approval and payment stores must share one SQLite database")

    def _finalize(
        self, intent: PaymentIntent, fingerprint: str, decision: PolicyDecision | None,
        status: GatewayStatus, reason: GatewayReason, *, outcome: AdapterOutcome | None = None,
    ) -> GatewayResult:
        result = self._result(intent, decision, status, reason, outcome=outcome)
        try:
            self._operations.finish(intent.operation_id, fingerprint, result)
        except Exception:
            # A prior side effect may have happened. Keep the reservation non-retryable.
            return self._result(intent, decision, "UNCERTAIN", "OPERATION_FINALIZATION_FAILED")
        return result

    def _result(
        self, intent: PaymentIntent, decision: PolicyDecision | None, status: GatewayStatus, reason: GatewayReason,
        *, outcome: AdapterOutcome | None = None,
    ) -> GatewayResult:
        return GatewayResult(
            operation_id=intent.operation_id,
            provider_mode=self.provider_mode,
            decision=decision,
            status=status,
            reason_codes=(reason,),
            provider_order_id=outcome.provider_order_id if outcome else None,
            provider_capture_id=outcome.provider_capture_id if outcome else None,
        )


class AuthenticatedContextProvider(Protocol):
    """Trusted application boundary derives identity from its authenticated session."""

    def current_context(self) -> AuthenticatedScope: ...


class AdvisorySignalProvider(Protocol):
    """Internal-only source; its signals carry no authorization authority."""

    def signals_for(self, intent: PaymentIntent, context: AuthenticatedScope) -> tuple[Literal["request_review"], ...]: ...


class ApprovalRequestStore(Protocol):
    def create_approval(
        self,
        *,
        intent: PaymentIntent,
        context: AuthenticatedScope,
        reason_codes: tuple[str, ...],
        defer_telemetry: bool = False,
        provider_mode: ProviderMode = "MOCK",
    ) -> object: ...

    def publish_approval_requested(self, record: object) -> None: ...

    def approved_payment(
        self, approval_id: str
    ) -> tuple[PaymentIntent, AuthenticatedScope] | None: ...


class TrustedGatewayEntryPoint:
    """Narrow facade: AI-facing callers can supply only an intent, never scope."""

    def __init__(self, gateway: PaymentGateway, context_provider: AuthenticatedContextProvider,
                 advisory_provider: AdvisorySignalProvider | None = None) -> None:
        self._gateway = gateway
        self._context_provider = context_provider
        self._advisory_provider = advisory_provider

    def submit(self, intent: PaymentIntent) -> GatewayResult:
        # The agent-facing call has no signal argument. Only an injected internal
        # provider may request escalation; policy still applies hard blocks first.
        context = self._context_provider.current_context()
        signals = self._advisory_provider.signals_for(intent, context) if self._advisory_provider else ()
        return self._gateway.submit(intent, context, advisory_signals=signals)

    def submit_or_request_approval(
        self, intent: PaymentIntent, approval_store: ApprovalRequestStore
    ) -> GatewayResult | ApprovalRequired:
        context = self._context_provider.current_context()
        self._gateway.validate_approval_store(approval_store)
        signals = self._advisory_provider.signals_for(intent, context) if self._advisory_provider else ()
        decision = self._gateway.evaluate_approval_request(
            intent, context, advisory_signals=signals
        )
        if decision.outcome != "REVIEW":
            return self._gateway.submit(intent, context, advisory_signals=signals)
        record = approval_store.create_approval(
            intent=intent,
            context=context,
            reason_codes=decision.reason_codes,
            defer_telemetry=True,
            provider_mode=self._gateway.provider_mode,
        )
        approval_id = str(getattr(record, "approval_id"))
        self._gateway.record_approval_request(intent, decision)
        approval_store.publish_approval_requested(record)
        return ApprovalRequired(approval_id, decision)

    def submit_approved(
        self,
        intent: PaymentIntent,
        approved_context: AuthenticatedScope,
        approval_id: str,
    ) -> GatewayResult:
        context = self._context_provider.current_context()
        if context != approved_context:
            raise PermissionError("approved payment context does not match the current trusted identity")
        signals = self._advisory_provider.signals_for(intent, context) if self._advisory_provider else ()
        return self._gateway.submit(
            intent, context, advisory_signals=signals, approval_id=approval_id
        )