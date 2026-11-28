# AgentSentinel API Contract v1

## Scope

The current integration API exposes only:

```text
POST /v1/payments/propose
```

It is a proposal adapter, not a payment-provider API. It never issues authorization or executes a provider adapter directly. Every admitted proposal is submitted through `TrustedGatewayEntryPoint`.

Refunds, cancellations, status lookup, PostgreSQL, and approval management endpoints are outside this contract.

## Authentication

Use a separate API credential:

```text
Authorization: Bearer <AGENTSENTINEL_API_SECRET>
```

`AGENTSENTINEL_API_SECRET` must contain at least 32 characters. It must not equal or replace `APPROVER_SECRET`. Startup disables payment API access for missing, short, placeholder or insufficiently varied secrets.

Known placeholder values and values containing predictable replacement text are rejected. The route is fail-closed and never logs or returns the credential. A valid secret must have at least 12 distinct characters and at least two character classes.

Missing or short API secrets make the endpoint unavailable with `503`. Missing or incorrect bearer credentials return `401`. Credentials are never included in response bodies or application logs.

## Server Identity

This is a single-tenant MVP. The server derives:

- `principal_id`
- `scope_id`

from `AGENTSENTINEL_API_PRINCIPAL_ID` and `AGENTSENTINEL_API_SCOPE_ID`, with stable local defaults.

Client request fields cannot set these values. The scope is included in API idempotency key isolation.

## Request

```http
POST /v1/payments/propose
Authorization: Bearer <AGENTSENTINEL_API_SECRET>
Idempotency-Key: purchase-key-20261128-001
Content-Type: application/json
```

```json
{
  "merchant_id": "merchant_001",
  "amount": "25.00",
  "currency": "USD",
  "purpose": "Purchase one office keyboard",
  "action": "create_order",
  "target_order_id": null
}
```

Allowed actions:

- `create_order`: `target_order_id` must be `null`.
- `capture_order`: `target_order_id` is required.

The accepted fields are strictly bounded by Pydantic validation. Provider credentials, authorization IDs, intent IDs, operation IDs, trace IDs and principal/scope fields are rejected.

## Idempotency-Key

`Idempotency-Key` is required and must:

- contain 8-128 printable ASCII characters;
- have no surrounding whitespace;
- remain stable for identical proposals.

The server stores only a SHA-256 digest derived from the trusted scope and key:

```text
key_digest = SHA256("scope=" + scope_id + NUL + "key=" + Idempotency-Key)
```

The raw key is not persisted.

## Canonical Request Fingerprint

The fingerprint includes every client-controlled field that affects `PaymentIntent` or policy:

- `merchant_id`
- canonical amount
- `currency`
- normalized Unicode NFC `purpose`
- `action`
- `target_order_id`

Canonical JSON rules:

- Keys are sorted.
- Separators are `,` and `:` with no whitespace.
- Unicode is encoded directly with NFC normalization.
- Amount is represented by its exact decimal value with currency precision.
- `target_order_id` is a string or JSON `null`.
- The byte sequence is UTF-8 encoded and hashed with SHA-256.

```text
request_fingerprint = SHA256(canonical_utf8_json)
```

The fingerprint excludes the API credential and server-generated IDs and timestamps.

## Idempotency Persistence

The API stores `key_digest`, `request_fingerprint`, internal IDs, provider mode, canonical proposal JSON, sanitized replay JSON and a state in `payment_api_idempotency` on the existing SQLite database.

The table primary key is `key_digest`, which atomically prevents concurrent mismatched or duplicate admissions.

State meanings:

- `IN_PROGRESS`: one gateway submission has been admitted; return the stable operation reference.
- `COMPLETED`: replay the original completed response.
- `REJECTED`: replay the original deterministic or infrastructure block result.
- `REVIEW_REQUIRED`: replay the original approval reference.
- `UNCERTAIN`: replay uncertainty and require trusted reconciliation; never redispatch.
- `SERVICE_FAILURE`: replay a safe `503` response without gateway retry.

There is no automatic retry or recovery worker. A live API lease returns `202` with the existing operation, intent and trace references. An expired lease may be claimed by exactly one recovery owner. Lease ownership is not provider authorization and does not permit redispatch.

Completion of an API row is conditional on the current unique lease owner. An expired or stale owner cannot overwrite a newer owner or a terminal gateway result.

## Transaction Boundaries

1. `BEGIN IMMEDIATE` reserves the API key digest and request fingerprint atomically.
2. Identical terminal rows are replayed without gateway invocation.
3. Identical `IN_PROGRESS` rows return `202` and stable IDs.
4. Different fingerprints return `409`.
5. The admitted request calls `TrustedGatewayEntryPoint.submit_or_request_approval` outside the idempotency transaction.
6. A separate transaction persists the sanitized gateway/approval response.

The gateway's existing SQLite operation reservation and dispatch marker remain authoritative. API idempotency never replaces gateway reservation.

If the process crashes after API reservation:

- The API row remains `IN_PROGRESS`.
- The next authenticated retry may claim the expired lease and inspect exactly one gateway operation by operation ID and expected fingerprint.
- If no gateway operation exists and exact `requested_at`, operation ID, intent ID, trace ID, provider mode and gateway fingerprint are persisted, recovery may reconstruct the same logical intent and submit once through `TrustedGatewayEntryPoint`.
- Legacy rows without `requested_at` or `gateway_fingerprint` are not reconstructed and never redispatched.
- `RESERVED/NOT_DISPATCHED` and `CLAIMED/NOT_DISPATCHED` use existing trusted stale-recovery semantics and become rejected with no adapter call.
- `MAY_HAVE_DISPATCHED` becomes or remains `UNCERTAIN / RECONCILIATION_REQUIRED`. It is never redispatched or reclassified as a normal rejection.
- Gateway database lookup failure returns `503 GATEWAY_STATE_UNAVAILABLE`.
- Invalid persisted state, including `RESERVED/MAY_HAVE_DISPATCHED`, returns `503 INVALID_GATEWAY_STATE`.
- Fingerprint mismatch returns `409` and makes no state change.

## Response Mapping

BLOCK:

```json
{
  "operation_id": "payop_...",
  "intent_id": "payintent_...",
  "trace_id": "paytrace_...",
  "decision": "BLOCK",
  "gateway_status": "REJECTED",
  "provider_mode": "MOCK",
  "reason_codes": ["AUTHORIZATION_MISSING"],
  "approval_id": null
}
```

Status: `200`.

REVIEW:

```json
{
  "operation_id": "payop_...",
  "intent_id": "payintent_...",
  "trace_id": "paytrace_...",
  "decision": "REVIEW",
  "gateway_status": "REVIEW_REQUIRED",
  "provider_mode": "MOCK",
  "reason_codes": ["REVIEW_AMOUNT_THRESHOLD"],
  "approval_id": "approval_..."
}
```

Status: `202`.

ALLOW and completed:

```json
{
  "operation_id": "payop_...",
  "intent_id": "payintent_...",
  "trace_id": "paytrace_...",
  "decision": "ALLOW",
  "gateway_status": "COMPLETED",
  "provider_mode": "MOCK",
  "reason_codes": ["EXECUTED_FAKE"],
  "approval_id": null
}
```

Status: `200`.

ALLOW is not provider success. UNCERTAIN and IN_PROGRESS responses use `202`.

## Error Responses

- `400`: missing or malformed `Idempotency-Key`
- `401`: missing or invalid bearer credential
- `409`: idempotency key reused with another canonical proposal
- `422`: malformed or out-of-policy request
- `503`: payment database or API service unavailable

The public mock-only evaluator mode denies this route.

## Kill Switch

An active kill switch is a deterministic gateway safety decision:

```text
decision=BLOCK, gateway_status=REJECTED, reason=KILL_SWITCH_ACTIVE
```

It is not treated as a service outage and does not return `503` solely because the switch is enabled.

## Security and Limitations

- The API secret authenticates the local single tenant; it is not a production identity provider.
- SQLite is local prototype persistence, not a production payment datastore.
- Live provider mode remains disabled.
- Sandbox execution requires separate explicit opt-in and credentials.
- The route does not expose provider credentials or raw provider responses.
- The route is not evidence of exactly-once provider execution.
- Public network exposure is unsupported. This MVP uses one shared API secret, in-process failure limiting and a local SQLite store; it has no external identity provider or distributed rate limiting.
- The API store is not a substitute for trusted provider reconciliation. A claimed provider dispatch remains uncertain until a trusted read-only reconciliation result is independently applied.
- Crash recovery has no worker; unresolved uncertain outcomes require trusted reconciliation.
