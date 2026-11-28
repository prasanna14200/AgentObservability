"""Versioned REST adapter for payment proposals.

The route delegates all safety and execution decisions to TrustedGatewayEntryPoint.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import unicodedata
import uuid
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentsentinel.payment_gateway import AdapterOutcome, ApprovalRequired, TestOnlyAdapter, TrustedGatewayEntryPoint, _fingerprint
from agentsentinel.payment_policy import AuthenticatedScope
from agentsentinel.schema.payment import Money, PaymentAction, PaymentIntent, _check_id

IdempotencyState = Literal[
    "IN_PROGRESS",
    "COMPLETED",
    "REJECTED",
    "REVIEW_REQUIRED",
    "UNCERTAIN",
    "SERVICE_FAILURE",
]


class PaymentProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    merchant_id: str
    amount: str
    currency: str
    purpose: str = Field(min_length=1, max_length=160)
    action: PaymentAction
    target_order_id: str | None = None

    @field_validator("merchant_id")
    @classmethod
    def valid_merchant(cls, value: str) -> str:
        return _check_id(value, "merchant identifier", _MERCHANT_ID_PATTERN)

    @field_validator("amount")
    @classmethod
    def valid_amount(cls, value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value):
            raise ValueError("amount must be a plain decimal string")
        return value

    @field_validator("currency")
    @classmethod
    def valid_currency(cls, value: str) -> str:
        if value not in {"USD", "EUR", "JPY"}:
            raise ValueError("unsupported currency")
        return value

    @field_validator("purpose")
    @classmethod
    def valid_purpose(cls, value: str) -> str:
        if value != value.strip() or not value.isprintable():
            raise ValueError("purpose must be printable and have no surrounding whitespace")
        if re.search(
            r"(?i)(?:https?://|\b(?:password|client[_ -]?secret|access[_ -]?token|bearer|cvv|card[_ -]?number)\b|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?:\d[ -]?){13,19})",
            value,
        ):
            raise ValueError("purpose must not contain sensitive markers")
        return value

    @field_validator("target_order_id")
    @classmethod
    def valid_target(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _check_id(value, "target order identifier")

    @model_validator(mode="after")
    def validate_action_target(self) -> "PaymentProposalRequest":
        if self.action == "create_order" and self.target_order_id is not None:
            raise ValueError("create_order must not specify target_order_id")
        if self.action == "capture_order" and self.target_order_id is None:
            raise ValueError("capture_order requires target_order_id")
        try:
            Money(amount=self.amount, currency=self.currency)
        except Exception as error:
            raise ValueError("amount is invalid for the selected currency") from error
        return self


_MERCHANT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{2,79}\Z")


class PaymentProposalResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    intent_id: str
    trace_id: str
    decision: Literal["ALLOW", "REVIEW", "BLOCK", "NO_DECISION"]
    gateway_status: Literal[
        "REJECTED",
        "REVIEW_REQUIRED",
        "IN_PROGRESS",
        "COMPLETED",
        "UNCERTAIN",
    ]
    provider_mode: Literal["MOCK", "SANDBOX", "LIVE"]
    reason_codes: tuple[str, ...]
    approval_id: str | None = None


@dataclass(frozen=True)
class IdempotencyReservation:
    state: Literal["ADMITTED", "IN_PROGRESS", "TERMINAL", "CONFLICT", "SERVICE_FAILURE"]
    record: "IdempotencyRecord | None" = None


@dataclass(frozen=True)
class RecoveryLeaseClaim:
    state: Literal["ADMITTED", "LIVE_IN_PROGRESS", "NOT_RECOVERABLE", "SERVICE_FAILURE"]
    record: "IdempotencyRecord | None" = None
    owner_token: str | None = None


@dataclass(frozen=True)
class IdempotencyRecord:
    key_digest: str
    request_fingerprint: str
    operation_id: str
    intent_id: str
    trace_id: str
    provider_mode: str
    state: IdempotencyState
    response_json: str | None
    requested_at: str | None = None
    gateway_fingerprint: str | None = None
    canonical_request_json: str | None = None
    lease_owner: str | None = None
    lease_expires_at: str | None = None


class SQLitePaymentIdempotencyStore:
    """Database-enforced API idempotency. It never invokes a gateway or adapter."""

    def __init__(self, path: Path, *, lease_seconds: int = 300) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        self.lease_seconds = lease_seconds
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=1.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS payment_api_idempotency (
                    key_digest TEXT PRIMARY KEY,
                    request_fingerprint TEXT NOT NULL,
                    operation_id TEXT NOT NULL UNIQUE,
                    intent_id TEXT NOT NULL UNIQUE,
                    trace_id TEXT NOT NULL,
                    canonical_request_json TEXT NOT NULL,
                    requested_at TEXT,
                    gateway_fingerprint TEXT,
                    provider_mode TEXT NOT NULL
                        CHECK(provider_mode IN ('MOCK','SANDBOX','LIVE')),
                    state TEXT NOT NULL
                        CHECK(state IN ('IN_PROGRESS','COMPLETED','REJECTED','REVIEW_REQUIRED','UNCERTAIN','SERVICE_FAILURE')),
                    response_json TEXT,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );
            """)
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(payment_api_idempotency)")
            }
            if "requested_at" not in columns:
                connection.execute("ALTER TABLE payment_api_idempotency ADD COLUMN requested_at TEXT")
            if "gateway_fingerprint" not in columns:
                connection.execute("ALTER TABLE payment_api_idempotency ADD COLUMN gateway_fingerprint TEXT")

    def reserve(
        self,
        *,
        key_digest: str,
        request_fingerprint: str,
        canonical_request_json: str,
        operation_id: str,
        intent_id: str,
        trace_id: str,
        provider_mode: str,
        requested_at: datetime,
        gateway_fingerprint: str,
        now: datetime,
    ) -> IdempotencyReservation:
        now = now.astimezone(timezone.utc)
        lease_owner = uuid.uuid4().hex
        lease_expires_at = (now + timedelta(seconds=self.lease_seconds)).isoformat()
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM payment_api_idempotency WHERE key_digest=?",
                    (key_digest,),
                ).fetchone()
                if row is not None:
                    if str(row["request_fingerprint"] ) != request_fingerprint:
                        connection.execute("ROLLBACK")
                        return IdempotencyReservation("CONFLICT")
                    record = self._record(row)
                    if record.state == "IN_PROGRESS":
                        connection.execute("COMMIT")
                        return IdempotencyReservation("IN_PROGRESS", record)
                    connection.execute("COMMIT")
                    return IdempotencyReservation("TERMINAL", record)

                connection.execute(
                    """INSERT INTO payment_api_idempotency
                    (key_digest,request_fingerprint,operation_id,intent_id,trace_id,
                     canonical_request_json,requested_at,gateway_fingerprint,provider_mode,
                     state,response_json,lease_owner,lease_expires_at,created_at,completed_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        key_digest,
                        request_fingerprint,
                        operation_id,
                        intent_id,
                        trace_id,
                        canonical_request_json,
                        requested_at.astimezone(timezone.utc).isoformat(),
                        gateway_fingerprint,
                        provider_mode,
                        "IN_PROGRESS",
                        None,
                        lease_owner,
                        lease_expires_at,
                        now.isoformat(),
                        None,
                    ),
                )
                connection.execute("COMMIT")
                return IdempotencyReservation(
                    "ADMITTED",
                    IdempotencyRecord(
                        key_digest=key_digest,
                        request_fingerprint=request_fingerprint,
                        operation_id=operation_id,
                        intent_id=intent_id,
                        trace_id=trace_id,
                        provider_mode=provider_mode,
                        state="IN_PROGRESS",
                        response_json=None,
                        requested_at=requested_at.astimezone(timezone.utc).isoformat(),
                        gateway_fingerprint=gateway_fingerprint,
                        canonical_request_json=canonical_request_json,
                        lease_owner=lease_owner,
                        lease_expires_at=lease_expires_at,
                    ),
                )
        except sqlite3.Error:
            return IdempotencyReservation("SERVICE_FAILURE")

    def claim_recovery(
        self,
        *,
        key_digest: str,
        now: datetime,
    ) -> RecoveryLeaseClaim:
        now = now.astimezone(timezone.utc)
        owner_token = uuid.uuid4().hex
        lease_expires_at = (now + timedelta(seconds=self.lease_seconds)).isoformat()
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM payment_api_idempotency WHERE key_digest=?",
                    (key_digest,),
                ).fetchone()
                if row is None:
                    connection.execute("COMMIT")
                    return RecoveryLeaseClaim("NOT_RECOVERABLE")
                record = self._record(row)
                if record.state != "IN_PROGRESS":
                    connection.execute("COMMIT")
                    return RecoveryLeaseClaim("NOT_RECOVERABLE", record)

                expiry = record.lease_expires_at
                if expiry:
                    try:
                        expiry_at = datetime.fromisoformat(expiry)
                        if expiry_at.tzinfo is None or expiry_at.utcoffset() is None:
                            raise ValueError("lease expiry must be timezone-aware")
                        if expiry_at.astimezone(timezone.utc) > now:
                            connection.execute("COMMIT")
                            return RecoveryLeaseClaim("LIVE_IN_PROGRESS", record)
                    except (TypeError, ValueError):
                        connection.execute("COMMIT")
                        return RecoveryLeaseClaim("NOT_RECOVERABLE", record)

                changed = connection.execute(
                    """UPDATE payment_api_idempotency
                       SET lease_owner=?,lease_expires_at=?
                       WHERE key_digest=? AND state='IN_PROGRESS'""",
                    (owner_token, lease_expires_at, key_digest),
                ).rowcount
                connection.execute("COMMIT")
                if changed != 1:
                    return RecoveryLeaseClaim("NOT_RECOVERABLE", record)
                claimed = IdempotencyRecord(
                    key_digest=record.key_digest,
                    request_fingerprint=record.request_fingerprint,
                    operation_id=record.operation_id,
                    intent_id=record.intent_id,
                    trace_id=record.trace_id,
                    provider_mode=record.provider_mode,
                    state=record.state,
                    response_json=record.response_json,
                    requested_at=record.requested_at,
                    gateway_fingerprint=record.gateway_fingerprint,
                    canonical_request_json=record.canonical_request_json,
                    lease_owner=owner_token,
                    lease_expires_at=lease_expires_at,
                )
                return RecoveryLeaseClaim("ADMITTED", claimed, owner_token)
        except sqlite3.Error:
            return RecoveryLeaseClaim("SERVICE_FAILURE")

    def complete(
        self,
        *,
        key_digest: str,
        owner_token: str,
        state: IdempotencyState,
        response_json: str,
        now: datetime,
    ) -> bool:
        now = now.astimezone(timezone.utc)
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                changed = connection.execute(
                    """UPDATE payment_api_idempotency
                    SET state=?,response_json=?,lease_owner=NULL,lease_expires_at=NULL,
                        completed_at=?
                    WHERE key_digest=? AND state='IN_PROGRESS' AND lease_owner=?""",
                    (state, response_json, now.isoformat(), key_digest, owner_token),
                ).rowcount
                connection.execute("COMMIT")
            return changed == 1
        except sqlite3.Error:
            return False

    @staticmethod
    def _record(row: sqlite3.Row) -> IdempotencyRecord:
        return IdempotencyRecord(
            key_digest=str(row["key_digest"]),
            request_fingerprint=str(row["request_fingerprint"]),
            operation_id=str(row["operation_id"]),
            intent_id=str(row["intent_id"]),
            trace_id=str(row["trace_id"]),
            provider_mode=str(row["provider_mode"]),
            state=str(row["state"]),
            response_json=row["response_json"],
            requested_at=row["requested_at"] if "requested_at" in row.keys() else None,
            gateway_fingerprint=row["gateway_fingerprint"] if "gateway_fingerprint" in row.keys() else None,
            canonical_request_json=row["canonical_request_json"] if "canonical_request_json" in row.keys() else None,
            lease_owner=row["lease_owner"] if "lease_owner" in row.keys() else None,
            lease_expires_at=row["lease_expires_at"] if "lease_expires_at" in row.keys() else None,
        )


class MockPaymentAdapter(TestOnlyAdapter):
    def execute(self, intent: PaymentIntent) -> AdapterOutcome:
        return AdapterOutcome(status="COMPLETED")


class ServerContextProvider:
    def __init__(self, principal_id: str, scope_id: str) -> None:
        self._context = AuthenticatedScope(principal_id=principal_id, scope_id=scope_id)

    def current_context(self) -> AuthenticatedScope:
        return self._context


def normalize_idempotency_key(value: str) -> str:
    if not isinstance(value, str) or not 8 <= len(value) <= 128:
        raise ValueError("Idempotency-Key must contain 8 to 128 characters")
    if not all(ord(character) < 128 and character.isprintable() for character in value):
        raise ValueError("Idempotency-Key must contain printable ASCII characters")
    if value != value.strip():
        raise ValueError("Idempotency-Key must not have surrounding whitespace")
    return value


def canonical_amount(request: PaymentProposalRequest) -> str:
    digits = {"USD": 2, "EUR": 2, "JPY": 0}[request.currency]
    return format(Decimal(request.amount), f".{digits}f")


def canonical_request_fingerprint(request: PaymentProposalRequest) -> str:
    canonical = {
        "merchant_id": request.merchant_id,
        "amount": canonical_amount(request),
        "currency": request.currency,
        "purpose": unicodedata.normalize("NFC", request.purpose),
        "action": request.action,
        "target_order_id": request.target_order_id,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def key_digest(scope_id: str, idempotency_key: str) -> str:
    return hashlib.sha256(
        f"scope={scope_id}\0key={idempotency_key}".encode("utf-8")
    ).hexdigest()


def build_internal_ids(key_digest_value: str, fingerprint: str) -> tuple[str, str, str]:
    material = f"{key_digest_value}|{fingerprint}"
    digest = hashlib.sha256(material.encode("ascii")).hexdigest()[:24]
    return f"payop_{digest}", f"payintent_{digest}", f"paytrace_{digest}"


class AuthenticationFailureLimiter:
    """Bounded process-local limiter for local single-tenant MVP use only."""

    def __init__(self, *, max_failures: int = 10, window_seconds: int = 60, max_keys: int = 4096) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._failures: dict[str, list[float]] = {}

    def is_limited(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        timestamps = [value for value in self._failures.get(key, []) if now - value < self.window_seconds]
        if timestamps:
            self._failures[key] = timestamps
        else:
            self._failures.pop(key, None)
        if len(self._failures) >= self.max_keys and key not in self._failures:
            oldest = min(self._failures, key=lambda item: max(self._failures[item], default=0.0))
            self._failures.pop(oldest, None)
        return len(timestamps) >= self.max_failures

    def record_failure(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        timestamps = [value for value in self._failures.get(key, []) if now - value < self.window_seconds]
        timestamps.append(now)
        self._failures[key] = timestamps


def validate_api_secret(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    if value != value.strip() or len(value) < 32:
        return False
    lowered = value.lower()
    placeholders = {
        "replace_with_a_secret_of_at_least_32_characters",
        "replace-with-a-local-api-secret-at-least-32",
        "change-me",
        "changeme",
        "example",
        "placeholder",
        "your_api_secret",
    }
    if lowered in placeholders or "replace_with" in lowered or lowered.startswith("replace-with"):
        return False
    if len(set(value)) < 12:
        return False
    if len(value) >= 64 and value.lower() == (value.lower()[0] * len(value)):
        return False
    classes = sum((
        any(character.islower() for character in value),
        any(character.isupper() for character in value),
        any(character.isdigit() for character in value),
        any(not character.isalnum() for character in value),
    ))
    return classes >= 2


def _require_api_secret(
    request: Request,
    configured_secret: str | None,
    limiter: AuthenticationFailureLimiter,
) -> None:
    if not validate_api_secret(configured_secret):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment API unavailable")
    limiter_key = str(request.client.host if request.client else "unknown")
    if limiter.is_limited(limiter_key):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="authentication temporarily unavailable")
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        limiter.record_failure(limiter_key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required")
    supplied = header.split(" ", 1)[1].strip()
    if not hmac.compare_digest(supplied, configured_secret):
        limiter.record_failure(limiter_key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required")


def canonical_request_json(request: PaymentProposalRequest) -> str:
    canonical = {
        "merchant_id": request.merchant_id,
        "amount": canonical_amount(request),
        "currency": request.currency,
        "purpose": unicodedata.normalize("NFC", request.purpose),
        "action": request.action,
        "target_order_id": request.target_order_id,
    }
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def create_payment_api_router(
    *,
    idempotency_store: SQLitePaymentIdempotencyStore,
    entrypoint: TrustedGatewayEntryPoint,
    api_secret: str | None,
    principal_id: str,
    scope_id: str,
    provider_mode: Literal["MOCK", "SANDBOX", "LIVE"] = "MOCK",
) -> APIRouter:
    router = APIRouter(prefix="/v1/payments", tags=["payments"])
    limiter = AuthenticationFailureLimiter()

    @router.post("/propose", response_model=PaymentProposalResponse, status_code=status.HTTP_200_OK)
    def propose(
        request: Request,
        proposal: PaymentProposalRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> PaymentProposalResponse:
        _require_api_secret(request, api_secret, limiter)
        if entrypoint is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment service unavailable")
        if idempotency_key is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Idempotency-Key is required")
        try:
            normalized_key = normalize_idempotency_key(idempotency_key)
        except ValueError as error:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from None

        fingerprint = canonical_request_fingerprint(proposal)
        digest = key_digest(scope_id, normalized_key)
        operation_id, intent_id, trace_id = build_internal_ids(digest, fingerprint)
        now = datetime.now(timezone.utc)
        try:
            intent = PaymentIntent(
                intent_id=intent_id,
                operation_id=operation_id,
                trace_id=trace_id,
                scope_id=scope_id,
                money=Money(amount=proposal.amount, currency=proposal.currency),
                merchant_id=proposal.merchant_id,
                purpose=unicodedata.normalize("NFC", proposal.purpose),
                action=proposal.action,
                target_order_id=proposal.target_order_id,
                requested_at=now,
            )
            context = AuthenticatedScope(principal_id=principal_id, scope_id=scope_id)
            gateway_fingerprint = _fingerprint(intent, context, provider_mode)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid payment proposal") from None

        reservation = idempotency_store.reserve(
            key_digest=digest,
            request_fingerprint=fingerprint,
            canonical_request_json=canonical_request_json(proposal),
            operation_id=operation_id,
            intent_id=intent_id,
            trace_id=trace_id,
            provider_mode=provider_mode,
            requested_at=now,
            gateway_fingerprint=gateway_fingerprint,
            now=now,
        )
        if reservation.state == "CONFLICT":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency-Key conflicts with another proposal")
        if reservation.state == "SERVICE_FAILURE":
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment service unavailable")
        if reservation.state == "IN_PROGRESS":
            record = reservation.record
            if record is None:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment API unavailable")

            now = datetime.now(timezone.utc)
            lease_claim = idempotency_store.claim_recovery(key_digest=digest, now=now)
            if lease_claim.state == "LIVE_IN_PROGRESS":
                raise HTTPException(
                    status_code=status.HTTP_202_ACCEPTED,
                    detail={
                        "status": "IN_PROGRESS",
                        "operation_id": record.operation_id,
                        "intent_id": record.intent_id,
                        "trace_id": record.trace_id,
                    },
                )
            if lease_claim.state == "SERVICE_FAILURE":
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment API unavailable")
            if lease_claim.state != "ADMITTED" or lease_claim.record is None or lease_claim.owner_token is None:
                changed_record = lease_claim.record
                if changed_record is not None and changed_record.state != "IN_PROGRESS" and changed_record.response_json:
                    replay = PaymentProposalResponse.model_validate_json(changed_record.response_json)
                    replay_status = status.HTTP_202_ACCEPTED if replay.gateway_status in {"UNCERTAIN", "REVIEW_REQUIRED", "IN_PROGRESS"} else status.HTTP_200_OK
                    if replay_status == status.HTTP_202_ACCEPTED:
                        return JSONResponse(status_code=replay_status, content=replay.model_dump(mode="json"))
                    return replay
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="recovery state unavailable")

            recovery_record = lease_claim.record
            owner_token = lease_claim.owner_token
            payment_store = getattr(request.app.state, "payment_store", None)
            if payment_store is None:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GATEWAY_STATE_UNAVAILABLE")

            if not recovery_record.requested_at or not recovery_record.gateway_fingerprint:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="RECOVERY_IDENTITY_UNAVAILABLE")

            view = payment_store.lookup_operation(record.operation_id, record.gateway_fingerprint or "")
            if view.outcome == "STORE_UNAVAILABLE":
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GATEWAY_STATE_UNAVAILABLE")
            if view.outcome == "FINGERPRINT_MISMATCH":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="gateway fingerprint mismatch")

            if view.outcome == "OPERATION_NOT_FOUND":
                if not recovery_record.requested_at or not recovery_record.gateway_fingerprint:
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="RECOVERY_IDENTITY_UNAVAILABLE")
                try:
                    requested_at = datetime.fromisoformat(recovery_record.requested_at)
                    if requested_at.tzinfo is None or requested_at.utcoffset() is None:
                        raise ValueError("requested_at must be timezone-aware")
                    canonical_json = recovery_record.canonical_request_json
                except (TypeError, ValueError):
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="RECOVERY_IDENTITY_UNAVAILABLE") from None

                if canonical_json is None:
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="RECOVERY_IDENTITY_UNAVAILABLE")

                try:
                    canonical_request = json.loads(canonical_json)
                    original = PaymentProposalRequest.model_validate(canonical_request)
                    reconstructed = PaymentIntent(
                        intent_id=recovery_record.intent_id,
                        operation_id=recovery_record.operation_id,
                        trace_id=recovery_record.trace_id,
                        scope_id=scope_id,
                        money=Money(amount=canonical_request["amount"], currency=canonical_request["currency"]),
                        merchant_id=canonical_request["merchant_id"],
                        purpose=canonical_request["purpose"],
                        action=canonical_request["action"],
                        target_order_id=canonical_request["target_order_id"],
                        requested_at=requested_at.astimezone(timezone.utc),
                    )
                    reconstructed_context = AuthenticatedScope(principal_id=principal_id, scope_id=scope_id)
                    reconstructed_fingerprint = _fingerprint(reconstructed, reconstructed_context, recovery_record.provider_mode)
                    if reconstructed_fingerprint != recovery_record.gateway_fingerprint:
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="gateway fingerprint mismatch")
                except HTTPException:
                    raise
                except (KeyError, TypeError, ValueError):
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="RECOVERY_IDENTITY_UNAVAILABLE") from None

                try:
                    recovered_result = entrypoint.submit_or_request_approval(reconstructed, getattr(request.app.state, "approval_store"))
                except Exception:
                    idempotency_store.complete(
                        key_digest=digest,
                        owner_token=owner_token,
                        state="SERVICE_FAILURE",
                        response_json="{}",
                        now=datetime.now(timezone.utc),
                    )
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment service unavailable") from None

                if isinstance(recovered_result, ApprovalRequired):
                    recovered_response = PaymentProposalResponse(
                        operation_id=recovery_record.operation_id,
                        intent_id=recovery_record.intent_id,
                        trace_id=recovery_record.trace_id,
                        decision="REVIEW",
                        gateway_status="REVIEW_REQUIRED",
                        provider_mode=recovered_result.decision.provider_mode,
                        reason_codes=recovered_result.decision.reason_codes,
                        approval_id=recovered_result.approval_id,
                    )
                    recovered_state: IdempotencyState = "REVIEW_REQUIRED"
                    recovered_status = status.HTTP_202_ACCEPTED
                else:
                    recovered_decision = recovered_result.decision.outcome if recovered_result.decision is not None else "NO_DECISION"
                    recovered_reasons = (
                        tuple(recovered_result.decision.reason_codes)
                        if recovered_result.decision is not None
                        else tuple(recovered_result.reason_codes)
                    )
                    recovered_response = PaymentProposalResponse(
                        operation_id=recovery_record.operation_id,
                        intent_id=recovery_record.intent_id,
                        trace_id=recovery_record.trace_id,
                        decision=recovered_decision,
                        gateway_status=recovered_result.status,
                        provider_mode=recovered_result.provider_mode,
                        reason_codes=recovered_reasons,
                        approval_id=(recovered_result.decision.audit_metadata.approval_id if recovered_result.decision is not None else None),
                    )
                    recovered_state = (
                        "UNCERTAIN" if recovered_result.status == "UNCERTAIN"
                        else "COMPLETED" if recovered_result.status == "COMPLETED"
                        else "REVIEW_REQUIRED" if recovered_result.status == "REVIEW_REQUIRED"
                        else "IN_PROGRESS" if recovered_result.status == "IN_PROGRESS"
                        else "REJECTED"
                    )
                    recovered_status = status.HTTP_202_ACCEPTED if recovered_result.status in {"UNCERTAIN", "IN_PROGRESS"} else status.HTTP_200_OK

                completed = idempotency_store.complete(
                    key_digest=digest,
                    owner_token=owner_token,
                    state=recovered_state,
                    response_json=recovered_response.model_dump_json(),
                    now=datetime.now(timezone.utc),
                )
                if not completed:
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API_PERSISTENCE_UNAVAILABLE")
                if recovered_status == status.HTTP_202_ACCEPTED:
                    return JSONResponse(status_code=recovered_status, content=recovered_response.model_dump(mode="json"))
                return recovered_response

            if view.outcome == "INVALID_STATE":
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="INVALID_GATEWAY_STATE")

            if view.outcome == "FOUND" and view.state in {"COMPLETED", "REJECTED", "REVIEW_REQUIRED", "UNCERTAIN"}:
                gateway_result = view.result
                if gateway_result is None:
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GATEWAY_STATE_UNAVAILABLE")
                replay_response = PaymentProposalResponse(
                    operation_id=gateway_result.operation_id,
                    intent_id=recovery_record.intent_id,
                    trace_id=recovery_record.trace_id,
                    decision=(gateway_result.decision.outcome if gateway_result.decision is not None else "NO_DECISION"),
                    gateway_status=gateway_result.status,
                    provider_mode=gateway_result.provider_mode,
                    reason_codes=gateway_result.reason_codes,
                    approval_id=(gateway_result.decision.audit_metadata.approval_id if gateway_result.decision is not None else None),
                )
                replay_state: IdempotencyState = (
                    "UNCERTAIN" if gateway_result.status == "UNCERTAIN"
                    else "COMPLETED" if gateway_result.status == "COMPLETED"
                    else "REVIEW_REQUIRED" if gateway_result.status == "REVIEW_REQUIRED"
                    else "REJECTED"
                )
                completed = idempotency_store.complete(
                    key_digest=digest,
                    owner_token=owner_token,
                    state=replay_state,
                    response_json=replay_response.model_dump_json(),
                    now=datetime.now(timezone.utc),
                )
                if not completed:
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API_PERSISTENCE_UNAVAILABLE")
                replay_status = status.HTTP_202_ACCEPTED if gateway_result.status in {"UNCERTAIN", "REVIEW_REQUIRED", "IN_PROGRESS"} else status.HTTP_200_OK
                if replay_status == status.HTTP_202_ACCEPTED:
                    return JSONResponse(status_code=replay_status, content=replay_response.model_dump(mode="json"))
                return replay_response

            if view.outcome == "FOUND" and view.state in {"RESERVED", "CLAIMED"}:
                recovery = payment_store.recover_operation(
                    record.operation_id,
                    record.gateway_fingerprint or "",
                    stale_before=now,
                )
                if recovery.outcome == "NOT_STALE":
                    raise HTTPException(
                        status_code=status.HTTP_202_ACCEPTED,
                        detail={
                            "status": "IN_PROGRESS",
                            "operation_id": record.operation_id,
                            "intent_id": record.intent_id,
                            "trace_id": record.trace_id,
                        },
                    )
                if recovery.outcome == "STORE_UNAVAILABLE":
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GATEWAY_STATE_UNAVAILABLE")
                if recovery.outcome == "INVALID_STATE":
                    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="INVALID_GATEWAY_STATE")
                if recovery.outcome == "FINGERPRINT_MISMATCH":
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="gateway fingerprint mismatch")
                if recovery.outcome == "TRANSITIONED" and recovery.result is not None:
                    recovered_response = PaymentProposalResponse(
                        operation_id=recovery.result.operation_id,
                        intent_id=recovery_record.intent_id,
                        trace_id=recovery_record.trace_id,
                        decision=(recovery.result.decision.outcome if recovery.result.decision is not None else "NO_DECISION"),
                        gateway_status=recovery.result.status,
                        provider_mode=recovery.result.provider_mode,
                        reason_codes=recovery.result.reason_codes,
                        approval_id=(recovery.result.decision.audit_metadata.approval_id if recovery.result.decision is not None else None),
                    )
                    recovered_state = "UNCERTAIN" if recovery.result.status == "UNCERTAIN" else "REJECTED"
                    completed = idempotency_store.complete(
                        key_digest=digest,
                        owner_token=owner_token,
                        state=recovered_state,
                        response_json=recovered_response.model_dump_json(),
                        now=datetime.now(timezone.utc),
                    )
                    if not completed:
                        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API_PERSISTENCE_UNAVAILABLE")
                    recovered_status = status.HTTP_202_ACCEPTED if recovery.result.status == "UNCERTAIN" else status.HTTP_200_OK
                    if recovered_status == status.HTTP_202_ACCEPTED:
                        return JSONResponse(status_code=recovered_status, content=recovered_response.model_dump(mode="json"))
                    return recovered_response

            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GATEWAY_STATE_UNAVAILABLE")
        if reservation.state == "TERMINAL":
            record = reservation.record
            if record is None or record.response_json is None:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment API unavailable")
            if record.state == "SERVICE_FAILURE":
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment proposal was not admitted")
            response = PaymentProposalResponse.model_validate_json(record.response_json)
            if record.state in {"IN_PROGRESS", "UNCERTAIN", "REVIEW_REQUIRED"}:
                return JSONResponse(
                    status_code=status.HTTP_202_ACCEPTED,
                    content=response.model_dump(mode="json"),
                )
            return response

        try:
            intent = PaymentIntent(
                intent_id=intent_id,
                operation_id=operation_id,
                trace_id=trace_id,
                scope_id=scope_id,
                money=Money(amount=proposal.amount, currency=proposal.currency),
                merchant_id=proposal.merchant_id,
                purpose=unicodedata.normalize("NFC", proposal.purpose),
                action=proposal.action,
                target_order_id=proposal.target_order_id,
                requested_at=now,
            )
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid payment proposal") from None

        try:
            result = entrypoint.submit_or_request_approval(intent, getattr(request.app.state, "approval_store"))
        except Exception:
            idempotency_store.complete(
                key_digest=digest,
                owner_token=reservation.record.lease_owner if reservation.record else "",
                state="SERVICE_FAILURE",
                response_json="{}",
                now=datetime.now(timezone.utc),
            )
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="payment service unavailable") from None

        if isinstance(result, ApprovalRequired):
            response = PaymentProposalResponse(
                operation_id=result.decision.operation_id,
                intent_id=intent_id,
                trace_id=trace_id,
                decision="REVIEW",
                gateway_status="REVIEW_REQUIRED",
                provider_mode=result.decision.provider_mode,
                reason_codes=result.decision.reason_codes,
                approval_id=result.approval_id,
            )
            state: IdempotencyState = "REVIEW_REQUIRED"
            http_status = status.HTTP_202_ACCEPTED
        else:
            decision = result.decision.outcome if result.decision is not None else "NO_DECISION"
            reason_codes = (
                tuple(result.decision.reason_codes)
                if result.decision is not None
                else tuple(result.reason_codes)
            )
            response = PaymentProposalResponse(
                operation_id=result.operation_id,
                intent_id=intent_id,
                trace_id=trace_id,
                decision=decision,
                gateway_status=result.status,
                provider_mode=result.provider_mode,
                reason_codes=reason_codes,
                approval_id=(result.decision.audit_metadata.approval_id if result.decision is not None else None),
            )
            state = (
                "UNCERTAIN" if result.status == "UNCERTAIN"
                else "COMPLETED" if result.status == "COMPLETED"
                else "IN_PROGRESS" if result.status == "IN_PROGRESS"
                else "REVIEW_REQUIRED" if result.status == "REVIEW_REQUIRED"
                else "REJECTED"
            )
            if result.status in {"UNCERTAIN", "IN_PROGRESS"}:
                http_status = status.HTTP_202_ACCEPTED
            else:
                http_status = status.HTTP_200_OK

        persisted = idempotency_store.complete(
            key_digest=digest,
            owner_token=reservation.record.lease_owner if reservation.record else "",
            state=state,
            response_json=response.model_dump_json(),
            now=datetime.now(timezone.utc),
        )
        if not persisted:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API_PERSISTENCE_UNAVAILABLE")
        if http_status == status.HTTP_202_ACCEPTED:
            return JSONResponse(status_code=http_status, content=response.model_dump(mode="json"))
        return response

    return router
