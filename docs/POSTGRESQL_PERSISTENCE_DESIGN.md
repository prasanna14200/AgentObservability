# PostgreSQL Persistence Design

**Status:** Alembic revisions `p21_0001`, `p23_0002`, and `p241_0003` establish the PostgreSQL schema and restricted outbox-delivery function contract. PostgreSQL runtime repositories, payment execution, data migration, and cutover are not implemented; SQLite remains authoritative.
**Classification key:**

- **VERIFIED** — directly supported by inspected source or existing tests.
- **PROPOSED** — recommended design that is not implemented.
- **OPEN QUESTION** — requires a decision or evidence before implementation.

## 1. Current persistence architecture

The current application uses SQLite as the authoritative local persistence implementation. It does not have one central repository abstraction yet: separate stores own separate tables and may share the same SQLite file.

### 1.1 Current stores and files

| Store | SQLite file/source | Responsibility |
|---|---|---|
| `SQLitePaymentStore` | `APPROVAL_DB_PATH` by default | Operations, authorizations, operation events, attempt counts, dispatch markers, provider IDs and reconciliable state |
| `ApprovalStore` | Same application SQLite file as `SQLitePaymentStore` | Approvals, exact intent snapshots, authorization issuance, approval events and kill switch |
| `SQLitePaymentIdempotencyStore` | Same application SQLite file | API key digest, request fingerprint, replay response, recovery lease and exact operation identity |
| `PaymentAuditChain` | `data/collected/payment_telemetry.sqlite` | Separate append-only payment-event chain and sidecar checkpoint |
| `EvaluatorExecutionStore` | Separate optional evaluator SQLite file | Ephemeral public-demo execution and audit evidence |
| `SandboxEvidenceStore` | Application SQLite file | Manual Sandbox reconciliation evidence |
| `TraceCollector` | JSONL under `data/collected/` | Trace/rejection persistence and payment-audit publication input |

**VERIFIED:** [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py), [approval_service.py](../src/agentsentinel/approval_service.py), [payment_api.py](../src/agentsentinel/payment_api.py), [observability/payment_audit.py](../src/agentsentinel/observability/payment_audit.py), [evaluator.py](../src/agentsentinel/evaluator.py), and [sandbox_evidence.py](../src/agentsentinel/sandbox_evidence.py) implement these stores.

The existing `PersistenceIdentity` protocol records only a stable backend/path identity. It does not create or prove shared active transaction participation. This is a compatibility signal, not a Unit of Work.

**VERIFIED:** [persistence.py](../src/agentsentinel/persistence.py) defines `PersistenceIdentity`, payment operation, authorization/consumer and kill-switch protocols. The repository design audit previously removed a misleading shared-transaction protocol.

## 2. Existing transaction boundaries

### 2.1 Operation reservation

`SQLitePaymentStore.reserve_intent()` opens `_write()` and executes `BEGIN IMMEDIATE`.

It atomically updates:

- `operation_attempts`
- loop-limit counters
- daily/merchant budget observations
- `operations`
- `operation_events`

For an existing operation, it compares the request fingerprint and provider mode and replays existing state instead of inserting another row.

**VERIFIED:** [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L397-L477)

### 2.2 Authorization claim and operation claim

`SQLitePaymentStore.claim()` opens a separate `_write()` transaction.

Within that transaction it:

1. Re-reads the operation.
2. Verifies operation fingerprint, provider mode and `RESERVED` state.
3. Re-reads kill-switch state when required.
4. Re-reads and revalidates the exact authorization.
5. Changes authorization `issued -> consumed`.
6. Changes operation `RESERVED -> CLAIMED`.
7. Sets `attempt_id`, provider idempotency key and `dispatch_state=NOT_DISPATCHED`.
8. Inserts a `claim` operation event.

The authorization and operation claim changes commit together. One transaction failure rolls all these writes back.

**VERIFIED:** [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L520-L612)

### 2.3 Dispatch marker

`mark_dispatch_intent()` opens another `_write()` transaction.

It re-reads the operation fingerprint and kill-switch state, then conditionally changes `dispatch_state` from `NOT_DISPATCHED` to `MAY_HAVE_DISPATCHED` and inserts a dispatch event.

The gateway calls this method before adapter invocation. Provider I/O occurs after the marker transaction commits.

**VERIFIED:** [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L614-L650), [payment_gateway.py](../src/agentsentinel/payment_gateway.py#L422-L445)

### 2.4 Operation finalization

`finish()` opens a `_write()` transaction and:

- Re-reads state, fingerprint, provider mode, dispatch state and attempt mode.
- Rejects invalid transitions.
- Updates state, `result_json`, provider IDs and `updated_at`.
- Inserts a terminal operation event.

Terminal-state result JSON is stored and replayed rather than recalculated.

**VERIFIED:** [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L668-L704)

**VERIFIED publication gap:** the gateway publishes payment telemetry after operation processing/finalization [payment_gateway.py](../src/agentsentinel/payment_gateway.py#L260-L320). A process crash after the aggregate commit and before publication can leave committed payment state without its corresponding audit event.

**PROPOSED:** for PostgreSQL, every audit event representing an aggregate mutation is inserted into `payment_audit_outbox` in that same aggregate transaction. The independent publisher described in section 4.7 drains it later.

### 2.5 Approval and authorization issuance

`ApprovalStore.approve_approval()` opens `_write()` and atomically:

- Rechecks approval fingerprint and expiry.
- Rechecks kill-switch state.
- Revalidates the approval record.
- Inserts or validates the exact-bound authorization.
- Marks the approval `APPROVED`.
- Inserts an approval event.

A repeated approval sees the existing approved record and does not insert a second usable authorization.

**VERIFIED:** [approval_service.py](../src/agentsentinel/approval_service.py#L681-L820)

### 2.6 API idempotency

The API idempotency store uses `BEGIN IMMEDIATE` to serialize the `key_digest` row and fingerprint check.

Completion is a separate `BEGIN IMMEDIATE` transaction conditional on:

- `state=IN_PROGRESS`
- matching `lease_owner`

The API transaction and gateway operation transaction are separate. A crash can leave API `IN_PROGRESS` while gateway state is absent, reserved, claimed or uncertain.

**VERIFIED:** [payment_api.py](../src/agentsentinel/payment_api.py#L176-L374)

### 2.7 Audit append

The audit chain uses `BEGIN IMMEDIATE`, verifies checkpoint/head state, assigns one sequence number, persists a pending sidecar checkpoint, inserts `payment_events` and `payment_audit_chain`, commits, and then finalizes the sidecar checkpoint.

The sidecar is separate from the database transaction; crash recovery reconciles its current/pending checkpoint state against the durable database head.

**VERIFIED:** [payment_audit.py](../src/agentsentinel/observability/payment_audit.py#L440-L516)

**VERIFIED SQLite behavior:** append verifies the hash chain and checkpoint, then requires a one-to-one match between `payment_events` and chain records, including unique embedded event IDs and exact stored canonical-payload equality. A matching existing event ID returns `"duplicate"` only after this pair validation; incoming retries may still differ in `timestamp` and `duration_ms`, which are ignored when comparing the request with its stored event. Missing, orphaned, duplicated, or mismatched records fail closed. See [payment_audit.py](../src/agentsentinel/observability/payment_audit.py#L319-L545).

**PROPOSED PostgreSQL runtime behavior (not implemented):** preserve stable-ID idempotency and fail closed on partial or conflicting event/chain records using the locked-head protocol in section 3.8. The schema constraints and migration preflight do not implement a PostgreSQL runtime append repository.

## 3. PostgreSQL table design

### 3.1 `payment_operations`

**PROPOSED**

Purpose: authoritative payment operation lifecycle.

Suggested fields:

- `operation_id` — text, primary key
- `fingerprint` — text, exact gateway fingerprint
- `provider_mode` — enum/check: `MOCK`, `SANDBOX`, `LIVE`
- `principal_id` — text
- `scope_id` — text
- `intent_id` — text
- `merchant_id` — text
- `amount_minor` — integer minor-unit value
- `currency` — text
- `action` — enum/check
- `target_order_id` — nullable text
- `state` — check constraint
- `dispatch_state` — check constraint
- `result_json` — JSONB or normalized result columns
- `authorization_id` — nullable foreign key
- `attempt_id` — nullable text
- `attempt_provider_mode` — nullable enum
- `idempotency_key` — nullable text
- `provider_order_id` / `provider_capture_id` — nullable text
- `updated_at` — timestamptz

State constraints:

- `state IN ('RESERVED','CLAIMED','COMPLETED','REJECTED','REVIEW_REQUIRED','UNCERTAIN')`
- `dispatch_state IN ('NOT_DISPATCHED','MAY_HAVE_DISPATCHED')`

Indexes:

- primary key on `operation_id`
- `(state, dispatch_state, updated_at)` for recovery
- `(principal_id, scope_id, intent_id)` for audit lookup
- `(provider_mode, state)` if operationally useful

Foreign-key and creation-order design:

**VERIFIED:** SQLite declarations do not use a hard foreign key between `operations`, `approvals`, and `authorizations`; exact binding is enforced by composite unique constraints and application validation in [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L243-L274) and [approval_service.py](../src/agentsentinel/approval_service.py#L237-L276).

**PROPOSED:** PostgreSQL should avoid an impossible cycle or insertion-order dependency:

- `payment_operations.authorization_id` remains nullable and is not a required foreign key on operation creation.
- `payment_authorizations.operation_id` is a foreign key to `payment_operations(operation_id)` only if the implementation guarantees the operation row exists before authorization issuance. If this ordering is not maintained, use no foreign key for that relationship and retain the composite unique binding constraint.
- `payment_authorizations.approval_id` may reference `payment_approvals.approval_id` after approval exists; repeated approval must not create a second authorization.
- `payment_approvals.operation_id` should be unique and may use no FK initially, because `submit_or_request_approval` can create the approval before the gateway later reserves/creates the operation.
- The unique `(principal_id, scope_id, intent_id, operation_id)` constraint protects logical identity only. It does not prove equality of merchant, amount, currency, action, or target, and must not be described as enforcing those values.
- **PROPOSED:** on every reservation, replay, claim, approval, and authorization use, repository/application code must compare every exact-intent field (principal, scope, intent, operation, merchant, amount, currency, action, target, and provider mode where relevant) against the canonical trusted intent snapshot. Database uniqueness is an additional identity guard, not a substitute for these comparisons.

A one-way foreign key is only safe when the repository transaction creates the referenced operation first. It must not be combined with the current SQLite ordering without an explicit repository change.

**OPEN QUESTION:** Whether to add a new operation-row creation step during approval or issuance. That change is not required for the PostgreSQL design if composite unique constraints and application validation remain authoritative.

### 3.2 `payment_authorizations`

**PROPOSED**

Purpose: exact-bound, one-time authorization.

Fields:

- `authorization_id` — primary key
- `issuer_id`
- `principal_id`
- `scope_id`
- `intent_id`
- `operation_id`
- `merchant_id`
- `amount_minor` and `currency`, using the shared range and currency validation in section 6
- exact action/target
- `provider_mode`
- `issued_at`
- `expires_at`
- `status`: `issued`, `revoked`, `consumed`, `expired`
- `closed_at`
- `record_origin`
- `approval_id`
- `approval_reason_codes`

Constraints:

- unique `(principal_id, scope_id, intent_id, operation_id)` for logical identity only; it does not enforce equality of merchant, amount, currency, action, or target
- unique or otherwise controlled operation-to-authorization relationship
- expiration and amount consistency checked at application and database level
- status transition constraints in application/repository code

Indexes:

- operation lookup
- `(principal_id, scope_id, intent_id, operation_id)`
- `(status, expires_at)`

On any authorization uniqueness conflict, including the composite binding constraint or primary key, roll back, reconnect, and inspect rows by both the composite binding and candidate authorization ID. Fully revalidate the existing row against the trusted issuer, `record_origin`, issued lifecycle/expiry, approval association, provider mode, principal/scope/intent/operation identity, merchant, amount/currency, action, and target. Compare every exact-intent field with the canonical trusted intent snapshot; the unique constraint protects logical identity only and proves none of those field equalities. Matching only `authorization_id` or `operation_id` is never sufficient. If the row is absent, ambiguous, invalid, closed, expired, or differently bound, fail closed; do not mark the approval approved or dispatch.

**VERIFIED:** SQLite approval issuance validates an existing authorization against issuer, status, provider mode, approval association, and intent binding [approval_service.py](../src/agentsentinel/approval_service.py#L701-L801). **PROPOSED:** PostgreSQL must repeat full validation after a uniqueness conflict in a fresh transaction; a uniqueness violation is not success.

### 3.3 `payment_approvals`

**PROPOSED**

Purpose: durable human review and exact approval snapshot.

Fields:

- `approval_id` — primary key
- `operation_id` — unique
- `trace_id`
- `intent_id`
- principal/scope/merchant/action/`amount_minor`/currency/target, using section 6 validation
- provider mode
- `request_fingerprint`
- `intent_snapshot` as JSONB or canonical text
- created/expiry timestamps
- status
- reason codes
- decision reason

Indexes:

- `operation_id`
- `(status, expires_at)`
- `intent_id`

Unique constraint:

- one approval per operation ID

### 3.4 `payment_kill_switch`

**PROPOSED**

A table constrained to exactly one singleton row, identified by:

- `key` — primary key
- `enabled` — boolean
- `transition_version` — nonnegative monotonic `BIGINT`, initially `0`, incremented for each actual enabled-state change
- `updated_at`
- `reason_code`

Locking:

**PROPOSED mandatory serialization protocol:** every kill-switch activation, authorization-claim, and dispatch-marker transaction must acquire an exclusive row lock on the same singleton row (`key='payment_kill_switch'`) before reading or changing its `enabled` state. No cached or unlocked state read may decide these transitions.

Global lock order for payment lifecycle transactions is mandatory:

1. Kill-switch singleton row.
2. Operation row or approval row (the relevant lifecycle aggregate).
3. Authorization row, if applicable.
4. Related operation/approval event rows and the outbox row inserted for that same aggregate change, if applicable.

Audit lock behavior is deliberately outside that aggregate order. An aggregate transaction may insert its new outbox row after its aggregate/event writes, but it never locks `payment_audit_head`. An outbox-claim transaction locks only the outbox row and commits/releases it before audit append. The independent audit-append transaction locks only `payment_audit_head` and inserts audit rows; it never acquires an outbox, operation, or approval lock. The completion transaction later locks only the outbox row, after audit append has committed and released the head lock. Never retain an outbox or aggregate lock while acquiring the audit-head lock, or retain the audit-head lock while acquiring an outbox/aggregate lock.

Each transaction takes only the rows it needs but never reverses this order. A transaction that needs the kill-switch state must lock the singleton before reading it. Activation and deactivation both lock the singleton first; on an actual enabled-state change, each increments `transition_version`, updates the switch, inserts its corresponding aggregate event, and inserts an immutable outbox event in the same transaction. The outbox `dedupe_key` includes the singleton key and new transition version. If that commit response is lost, reconnect and inspect the singleton version/state and matching outbox row by `dedupe_key`; treat the transition as committed only when both durable records and payload agree, retry with the same stable identifiers only when neither committed, and fail closed on partial/mismatched evidence. Authorization claim locks singleton, operation, then authorization; it checks the switch and exact authorization, consumes authorization, changes `RESERVED -> CLAIMED`, and appends the claim event atomically. Dispatch-marker creation separately locks singleton then operation; it checks the switch and `CLAIMED/NOT_DISPATCHED`, then writes `MAY_HAVE_DISPATCHED` and its event atomically.

A successful authorization claim is not permission to invoke the provider. The committed `MAY_HAVE_DISPATCHED` marker is the dispatch-admission boundary; provider invocation is permitted only after the caller received confirmation of that commit.

Race outcomes:

- Kill switch commits before claim transaction: claim fails; authorization remains issued and operation stays reserved or pre-admission state.
- Claim commits before activation: only authorization consumption and operation claim succeeded; dispatch is not admitted. If activation then commits before marker creation, the marker transaction must fail and provider invocation is forbidden.
- Activation commits before marker creation: marker creation fails even if the authorization claim previously committed; operation remains `CLAIMED/NOT_DISPATCHED` and follows not-dispatched recovery.
- Marker commits before activation: dispatch admission has won the serialization order. Later activation cannot retract the marker or cancel a provider request already admitted; the operation may need reconciliation.

**VERIFIED:** SQLite serializes writers with `BEGIN IMMEDIATE` and checks kill-switch state during claim and marker creation [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L520-L650). Existing tests cover kill-switch behavior [test_day13_reliability.py](../tests/unit/test_day13_reliability.py). SQLite does not provide PostgreSQL row-lock evidence.

PostgreSQL must implement this single row-lock protocol and lock order; advisory-lock alternatives are not part of this design. Claim and marker remain separate transactions. A crash or lost marker-commit response never authorizes adapter invocation.

### 3.5 `payment_operation_events`

**PROPOSED**

Append-only state-transition history:

- event ID or bigserial primary key
- operation ID
- before/after state
- event type
- occurred timestamp
- provider mode
- actor role
- reason code

Indexes:

- `(operation_id, event_id)`
- `(occurred_at, operation_id)`

Foreign key:

- operation ID may be a foreign key once operation migration is complete.

### 3.6 `payment_operation_attempts`

**PROPOSED**

Fields:

- `(operation_id, trace_id)` composite primary key
- count
- check count positive

Indexes:

- trace ID index for loop limits
- operation primary key

The same table can preserve existing attempt limits.

### 3.7 `payment_api_idempotency`

**PROPOSED**

Fields:

- `key_digest` — primary key
- `request_fingerprint`
- `operation_id` — unique
- `intent_id` — unique
- `trace_id`
- canonical request JSON/text
- exact `requested_at`
- gateway fingerprint
- provider mode
- state
- serialized sanitized response
- `lease_owner`
- `lease_expires_at`
- created/completed timestamps

Indexes:

- `(state, lease_expires_at)`
- unique operation and intent IDs

This table remains separate from the payment operation table unless a future implementation demonstrates a necessary join optimization.

### 3.8 `payment_audit_events` and `payment_audit_chain`

**PROPOSED**

Two-table split:

- `payment_events`: event ID primary key, canonical event (money, when present, represented as `amount_minor` plus currency), insertion timestamp
- `payment_audit_chain`: `sequence_number BIGINT` primary key, unique `event_id`, previous/current hash, canonical event (same money representation), event timestamp, event type, actor role, record ID

Add a singleton `payment_audit_head` table:

- `head_key` — text primary key constrained to the stable value `payment_audit`
- `current_sequence` — nonnegative `BIGINT`, initially `0`
- `current_hash` — fixed-format hash value, initially the defined `ZERO_HASH`

Initialization and verification:

- During schema/bootstrap initialization for a new empty audit store, insert exactly one row with `head_key='payment_audit'`, sequence `0`, and `ZERO_HASH`, using conflict-safe insert semantics.
- Initialize the external sidecar checkpoint to the same `(0, ZERO_HASH)` only for a verified new empty store. Then read/lock the stable-key row and verify there is exactly one singleton row and that its sequence/hash agree with the chain tail and checkpoint. An empty chain must be exactly `(0, ZERO_HASH)`; a non-empty chain must match its verified final sequence/hash.
- For an imported existing chain, validate the full chain and independently verify the external checkpoint before creating the head row from the verified tail.
- If the head row is unexpectedly missing or inconsistent during normal operation, fail closed. Never recreate/reset it from an unverified chain during append.

Audit append protocol:

**PROPOSED:** audit append is an independent database transaction and acquires no operation or approval row locks. It must not be nested in, or called while retaining locks from, an aggregate transaction. The caller publishes only after that aggregate transaction commits.

1. Begin a database transaction and acquire `SELECT ... FOR UPDATE` on the single `payment_audit_head` row identified by `head_key='payment_audit'`. Missing, duplicate, or invalid head state is a hard failure. This lock serializes new appends and duplicate checks.
2. Read `current_sequence` and `current_hash` from the locked row and verify them against the current chain tail. Reconcile any pre-existing sidecar pending state against the durable database head using the exact crash rules below; do not begin another append while checkpoint state is unresolved.
3. Before allocating a sequence or writing a pending sidecar checkpoint, look up the stable `event_id` in both `payment_events` and `payment_audit_chain`.
   - If neither row exists, continue as a genuinely new event.
   - If both rows exist, require exact canonical payload equality, matching event IDs, consistent sequence and previous/current hashes, and a successful chain-integrity verification through the database head. On a verified match, return duplicate success without advancing the sequence, changing the audit head, or writing a new pending checkpoint.
   - If only one row exists, the payload differs, the chain row/hash is missing or inconsistent, or chain verification fails, roll back and fail closed. Never replace or repair an ambiguous event by allocating a new sequence.
4. For a genuinely new event only, calculate `next_sequence = current_sequence + 1`, then calculate `next_hash` from the sanitized canonical event and the existing chain-hash inputs.
5. Persist the sidecar's pending checkpoint for `(next_sequence, next_hash)` independently, before the database commit.
6. Insert the event row and corresponding chain row with that sequence, previous hash, and next hash. Update the same singleton row's sequence/hash to the new values, conditional on its previously read sequence/hash; require exactly one row to update.
7. Commit all three database changes together: event insertion, chain insertion, and head advancement. Any error rolls all three back.
8. After confirmed database commit, finalize the external sidecar checkpoint to `(next_sequence, next_hash)` and clear its pending state. If the commit response is lost, reconnect and inspect the durable database head and event/chain rows before deciding whether the sidecar should retain its old current checkpoint or finalize the pending one. A retry uses the same event ID and payload and follows the duplicate branch above.

Do not use PostgreSQL `nextval()` for the contiguous hash-chain sequence. Concurrent appenders serialize on the singleton head row; each calculates its next sequence/hash only after acquiring the lock.

Constraints:

- unique event ID
- unique chain `event_id` (not a foreign key unless referential semantics are separately established)
- unique current hash
- positive sequence values
- record ID/operation/approval references are correlation fields, not payment authority

**PROPOSED:** PostgreSQL sequence objects can leave gaps after rollbacks or failures and are not used for this hash-chain sequence. The locked audit head assigns each next `sequence_number` as the current value plus one, so chain numbering is contiguous.

Crash behavior:

- before database commit: the event row, chain row, and database-head advancement all roll back together. The external sidecar may already contain a pending checkpoint; recovery compares it with the unchanged database head and restores/retains the matching current checkpoint, discarding only the exact uncommitted pending advancement.
- after database commit but before the external sidecar checkpoint is finalized: the database event, chain, and head have advanced atomically; recovery compares database head, current checkpoint, and pending checkpoint, and advances the sidecar only when the pending checkpoint exactly matches the committed database head.
- if database and checkpoint states do not match one of those exact recoverable cases, fail closed for operator investigation; do not guess or independently advance either record.
- database head and external checkpoint are not one transaction and must never be treated as independently advancing authorities. Reconcile them after a crash using exact sequence/hash equality.
- concurrent appenders serialize on `payment_audit_head`; no two appenders can claim the same next sequence/hash.

**VERIFIED:** existing SQLite audit append serializes append under `BEGIN IMMEDIATE`, assigns `head + 1`, and maintains a pending sidecar checkpoint [payment_audit.py](../src/agentsentinel/observability/payment_audit.py#L440-L516). Existing audit tests verify edit/reorder detection [test_payment_observability.py](../tests/unit/test_payment_observability.py).

#### `payment_audit_outbox`

**PROPOSED** — place this table in the same PostgreSQL database and transactional boundary as payment operations and approvals.

Immutable publication intent fields:

- `event_id` — stable primary key assigned once and reused on transaction retry
- `dedupe_key` — unique logical aggregate-transition key, such as aggregate type/ID, transition version, and event ordinal; supports finding the same intent after an unknown aggregate-commit response
- `aggregate_type`, `aggregate_id`, `transition_version`, `event_ordinal`
- `event_type`
- `canonical_event` — immutable canonical payload, including the same `event_id`
- `created_at`

Delivery fields, the only mutable fields:

- `published_at` — nullable until audit append has been durably confirmed
- `lease_owner`, `lease_expires_at`
- `lease_generation` — nonnegative `BIGINT`, incremented atomically for every successful claim; the current value fences stale publishers
- `attempt_count`, bounded safe `last_error_code`

Indexes:

- partial pending-publication index on `(created_at, event_id)` where `published_at IS NULL AND lease_owner IS NULL`
- partial expired-lease index on `(lease_expires_at, created_at, event_id)` where `published_at IS NULL AND lease_owner IS NOT NULL`
- unique `event_id` and unique `dedupe_key`; active `lease_generation` is checked with the row's current owner and generation rather than used as a global event identity

Each claim assigns a new monotonically increasing `lease_generation`, sets `lease_owner` and `lease_expires_at`, and commits before publication. Acknowledgement must match `event_id`, exact current `lease_owner`, exact current `lease_generation`, `published_at IS NULL`, and an unexpired lease. A stale publisher may still retry the audit append using the stable event ID, but it cannot acknowledge with an expired or superseded generation. Stable event-ID deduplication remains authoritative for duplicate append attempts.

Unique constraints cover `event_id` and `dedupe_key`. Before persisting `canonical_event`, sanitize it using an explicit allowlist. Prohibit credentials, API keys, access tokens, authorization headers, payment credentials, and unnecessary sensitive payment/customer data; do not persist raw request bodies, raw provider responses, free-form customer text, or secrets in error details. Retain only fields required for audit meaning, such as stable event/aggregate IDs, event type, action, amount/currency where applicable, bounded reason codes, and provider outcome category. Error codes/details must be bounded and sanitized. The exact same sanitized canonical payload and canonical encoding must be used for outbox payload comparison, duplicate detection, and audit-chain hashing; never hash one representation and compare another. Event identity and payload are immutable; updates are limited to delivery metadata. Every mandatory audit-worthy aggregate transition inserts its outbox intent in the same database transaction as the aggregate and its operation/approval event. A retry finding the same `dedupe_key` must compare the complete immutable sanitized payload and fail closed on mismatch. The outbox is publication work only, never payment authority.

Delivery guarantee: **durable at-least-once publication attempts with idempotent audit append**, conditional on a live publisher retrying pending rows and durable storage being available. This is not exactly-once delivery. Duplicate attempts may occur; the stable event ID and matching-payload check prevent an identical event from being added to the audit chain twice.

Do not make the audit chain a foreign-key graph without first proving referential behavior for every event type.

### 3.9 `approval_events`

**PROPOSED**

Fields:

- approval event ID
- approval ID
- actor role
- action
- reason code
- timestamp
- safe details

Indexes:

- `(approval_id, event_id)` or `(approval_id, event_at)`

### 3.10 `sandbox_reconciliation_evidence`

**PROPOSED**

Retain only if manual Sandbox reconciliation remains a supported workflow.

**Intentional money exception:** the existing manual Sandbox validator accepts
only USD amounts from `$0.01` through `$10.00`. Its PostgreSQL constraint
therefore remains `amount_minor BETWEEN 1 AND 1000`, rather than the general
`Money` maximum. This preserves the existing SQLite Sandbox workflow limit;
it does not narrow or broaden SQLite behavior. Any change to that limit
requires an explicit design decision before changing either backend.

Fields:

- operation ID primary key
- source/provider mode
- merchant/amount/currency/order/capture IDs
- state and error code
- timestamps

### 3.11 Evaluator tables

**PROPOSED**

Keep evaluator tables separate from payment authority:

- `evaluator_executions(request_id primary key)`
- `evaluator_audit_events(request_id, ordinal composite primary key)`

This remains public-demo infrastructure, not the payment store.

## 4. Transaction boundaries

### 4.1 Operation reservation and API idempotency

**PROPOSED**

API idempotency reservation transaction:

1. Attempt insert by `key_digest`; on uniqueness conflict, lock and inspect the existing row.
2. If the fingerprint differs, return conflict.
3. If the key is terminal, return replay.
4. If `IN_PROGRESS` and lease live, return existing operation identity.
5. If lease expired, atomically claim recovery ownership.

Operation reservation transaction:

1. Attempt insert by operation primary key; on conflict, lock and inspect the existing row.
2. Insert or update the attempt-count row.
3. Validate fingerprint/provider mode.
4. Apply loop-limit and budget checks.
5. Insert `RESERVED` operation and reservation event.

PostgreSQL mechanisms:

- `INSERT ... ON CONFLICT` for idempotency identity
- operation-row lock for reservation; no advisory-lock alternative
- `SELECT ... FOR UPDATE` where the aggregate is read and rewritten
- unique constraints as the final authority
- `READ COMMITTED` with explicit conditional updates

Crash behavior:

- before operation insert: API remains recoverable
- after operation insert: gateway replay is available
- after commit: no retry bypasses operation fingerprint checks

Any transaction that also acquires kill-switch, approval, authorization, or event locks follows the global order in section 3.4. A reservation transaction may take the operation lock alone; it must not later acquire the kill-switch lock in that same transaction.

### 4.2 Authorization claim and kill switch

**PROPOSED**

One transaction should:

1. Lock the kill-switch singleton and read its state.
2. Lock the operation row.
3. Lock the exact authorization row.
4. Revalidate fingerprint, principal, scope, lifecycle and provider mode.
   Compare merchant, `amount_minor`/currency, action, target, principal, scope, intent, operation, and provider mode against the canonical trusted intent snapshot. Authorization identity uniqueness does not establish equality for these fields.
5. Conditionally consume authorization.
6. Transition operation `RESERVED -> CLAIMED`.
7. Set `NOT_DISPATCHED`, attempt ID and idempotency key.
8. Insert claim event.

Use:

- conditional update of authorization status to `consumed`
- `UPDATE ... WHERE status='issued' AND expires_at > now() RETURNING ...`
- operation conditional update from `RESERVED`
- mandatory singleton row lock first, as defined in section 3.4

Concurrent authorization attempts:

- exactly one conditional authorization update succeeds
- the second request sees consumed/operation state and does not dispatch

Crash behavior:

- before commit: both authorization and operation remain reserved/issued
- after commit: operation is claimed and authorization is consumed; dispatch marker is the next separate transaction

### 4.3 Dispatch marker

**PROPOSED**

Separate transaction:

1. Lock the kill-switch singleton and read its state.
2. Lock the operation row.
3. Verify operation is `CLAIMED` and dispatch marker is `NOT_DISPATCHED`.
4. Atomically set `MAY_HAVE_DISPATCHED` and insert dispatch event.
5. Commit; only a confirmed commit admits provider invocation.

Provider I/O occurs only after commit.

Concurrent marker attempts:

- exactly one row update succeeds
- the second sees terminal/uncertain or marker already committed and does not call the adapter

Crash after marker commit:

- operation remains `CLAIMED/MAY_HAVE_DISPATCHED` or `UNCERTAIN/MAY_HAVE_DISPATCHED`
- trusted reconciliation is required
- no automatic resubmission

### 4.4 Operation finish

**PROPOSED**

One transaction:

1. Lock operation row.
2. Revalidate fingerprint and provider mode.
3. Validate state/dispatch compatibility.
4. Store sanitized terminal result.
5. Insert finish event.

Invalid terminal transitions fail and leave the original row/result unchanged.

Provider I/O remains outside the transaction.

**VERIFIED SQLite transition matrix** (`finish()` guards in [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L668-L704)):

| Existing operation state / marker | Accepted finish result | Meaning |
|---|---|---|
| `RESERVED / NOT_DISPATCHED` | SQLite accepts `REJECTED` or `REVIEW_REQUIRED` based on state/status; gateway uses these for local pre-dispatch outcomes. | Source guard does not independently authenticate result provenance; PostgreSQL must reject provider-originated results here. |
| `RESERVED / MAY_HAVE_DISPATCHED` (inconsistent state) | SQLite's current guard also accepts `REJECTED` or `REVIEW_REQUIRED` because it does not inspect this marker for `RESERVED`; PostgreSQL must reject this combination. | **OPEN QUESTION:** source does not establish intended recovery/finalization for this impossible-by-protocol state. |
| `CLAIMED / NOT_DISPATCHED` | SQLite accepts `REJECTED` except when reason is `PROVIDER_CONFIRMED_FAILURE`; gateway uses this for local pre-dispatch failures. | Completion, uncertainty, review, and provider-confirmed rejection are forbidden. PostgreSQL must reject any provider-originated result before dispatch admission. |
| `CLAIMED / MAY_HAVE_DISPATCHED` | `COMPLETED` or `UNCERTAIN` | Provider/admission boundary crossed; result must be tied to the exact operation and provider mode. |
| `CLAIMED / MAY_HAVE_DISPATCHED` | `REJECTED` only with reason `PROVIDER_CONFIRMED_FAILURE` | Definitive provider rejection after dispatch admission. |
| Terminal state, `REVIEW_REQUIRED` as current state, missing row, or fingerprint/provider-mode mismatch | No transition | Existing result/state remains immutable; reservation lookup replays it where applicable. |

SQLite verifies state, marker, fingerprint, result identity, provider mode and attempt mode, and preserves terminal rows by rejecting another finish. In normal gateway control flow, the adapter is invoked only after a successful marker; thus provider outcomes follow the boundary [payment_gateway.py](../src/agentsentinel/payment_gateway.py#L422-L486). However, `SQLitePaymentStore.finish()` does not independently authenticate result provenance, and its `RESERVED` guard does not validate the dispatch marker. **OPEN QUESTION:** whether PostgreSQL should represent result provenance explicitly or expose separate trusted pre-dispatch and post-dispatch finish operations. Regardless, PostgreSQL must reject any provider-originated result unless the durable operation is `CLAIMED/MAY_HAVE_DISPATCHED`; it must never accept provider completion without crossing the marker boundary.

### 4.5 Approval and authorization issuance

**PROPOSED**

One transaction:

1. Lock kill-switch singleton and read its state.
2. Lock approval row.
3. Revalidate approval fingerprint and expiry.
4. Compare the approval's full intent snapshot to the trusted canonical intent, then insert or fully revalidate the authorization against every exact-intent field.
5. Mark approval approved.
6. Insert approval event.

Repeated approval:

- existing approved record is replayed
- no second authorization row is inserted

For concurrent approval requests, the uniqueness constraint on `(principal_id, scope_id, intent_id, operation_id)` detects a logical identity collision only; it does not validate the other intent fields. On conflict, roll back the failed transaction, reconnect, re-read the approval and authorization, and fully revalidate all binding/lifecycle fields against the trusted intent snapshot before deciding whether this is an idempotent replay. Never treat matching authorization ID or operation ID alone as success. Any mismatch or unverifiable state fails closed.

**VERIFIED:** SQLite issuance fully validates an existing authorization against the issuer, status, provider mode, approval association, and intent binding [approval_service.py](../src/agentsentinel/approval_service.py#L701-L801). **PROPOSED:** PostgreSQL must repeat full validation after a uniqueness conflict in a fresh transaction; a uniqueness violation is not success.

### 4.6 Recovery and reconciliation

**PROPOSED**

Targeted recovery transaction:

1. Lock one operation row.
2. Verify exact fingerprint and operation identity.
3. Read state and dispatch marker.
4. Apply only the verified transitions:
   - `RESERVED/NOT_DISPATCHED -> REJECTED/NOT_DISPATCHED`, with `RECOVERY_NOT_DISPATCHED`
   - `CLAIMED/NOT_DISPATCHED -> REJECTED/NOT_DISPATCHED`, with `RECOVERY_NOT_DISPATCHED`
   - `CLAIMED/MAY_HAVE_DISPATCHED -> UNCERTAIN/MAY_HAVE_DISPATCHED`, with `RECONCILIATION_REQUIRED`
5. Insert a recovery event and commit atomically.

Postgres must reject any other recovery combination. In particular, `RESERVED/MAY_HAVE_DISPATCHED` is inconsistent and must remain unchanged while a reason such as `RESERVED_MAY_HAVE_DISPATCHED` is reported. Terminal operations and review-required operations must replay/retain their existing state; they must not be forced into uncertain or rejected by targeted recovery.

**VERIFIED:** [test_payment_recovery.py](../tests/unit/test_payment_recovery.py#L178-L260) asserts the three allowed outcomes and the inconsistent-state rejection. [test_payment_recovery.py](../tests/unit/test_payment_recovery.py#L292-L345) asserts terminal/review replay behavior.

Trusted reconciliation is separate:

- reads provider evidence
- validates amount/merchant/order/capture binding
- atomically records completed, no-payment or still-uncertain
- never invokes the payment adapter

### 4.7 Audit outbox publication

**PROPOSED**

Aggregate transaction:

1. Apply the operation/approval state transition and insert its aggregate event.
2. Insert the immutable audit-publication intent into `payment_audit_outbox` using a stable `event_id` and `dedupe_key`.
3. Commit aggregate state, aggregate event, and outbox intent atomically. Do not call the audit store from inside this transaction.

Mandatory durable payment-audit scope is limited to these explicitly listed state transitions:

- operation reservation, authorization claim/consumption, dispatch-marker creation, terminal finish, targeted recovery, and trusted reconciliation
- approval request creation and approval state changes, plus authorization issue/revoke/expiry changes
- actual kill-switch activation and deactivation, as specified in section 3.4

For every listed transition, insert the matching outbox intent before commit in the same transaction as the aggregate/event mutation. If that aggregate commit response is lost, reconnect and inspect the aggregate plus outbox by the stable transition `dedupe_key`: if both are durable and the immutable payload matches, treat the commit as successful; if neither is present, retry using the same stable identifiers; if only one is present or payloads disagree, fail closed for investigation. The transaction must make partial aggregate/outbox commits impossible. Event construction and sanitization happen inside the owning repository transaction boundary.

Operational telemetry, proposal observations, policy-evaluation observations, diagnostics, and decision-only events without a committed state transition are optional and excluded from this mandatory outbox guarantee. They must not be silently promoted into payment authority. No complete audit-coverage claim is valid for these excluded events. **OPEN QUESTION:** whether product or regulatory requirements make any excluded event mandatory; if so, define a durable source/outbox boundary for it before claiming coverage.

Publisher protocol, with no distributed transaction:

**VERIFIED database interface, publisher still NOT IMPLEMENTED:** revision `p241_0003` adds `claim_payment_audit_outbox(text, integer, integer)` and `acknowledge_payment_audit_outbox(text, text, bigint)`. Both are owned by the non-login schema owner, use `SECURITY DEFINER` with fixed `search_path = pg_catalog`, and reference the application table by schema-qualified name. Runtime receives `EXECUTE` on these two functions only, not direct outbox table DML. The claim function uses a bounded `FOR UPDATE SKIP LOCKED` batch, atomically increments generation/attempt count, sets the owner/expiry, and returns each claimed generation and stored event. The acknowledgement function updates only the exact event ID, owner, and generation while unpublished and unexpired; stale, wrong-owner, expired, missing, or already-published claims return `FALSE` without changing the row. Reusing an owner string does not substitute for the generation token.

1. A future publisher calls the claim function in a short transaction. Commit the claim transaction and release all outbox row locks before contacting the audit store. Use the returned lease generation on acknowledgement; a documented SQL convention is not a substitute for this database-enforced interface.
2. Append the stored immutable event to the independent audit store using its stable `event_id`. The audit append transaction follows section 3.8 and locks `payment_audit_head` only; it does not read or lock aggregate/outbox rows.
3. Wait for durable append confirmation. For an unknown append-commit response, reconnect to the audit store and verify both the event and chain record by `event_id` and exact canonical payload. If both match and chain verification succeeds, treat the append as confirmed. If absent, retry the same event ID and payload. If conflicting, partial, or unverifiable, leave the outbox pending and fail closed for operator investigation.
4. Only after durable append confirmation, begin a separate transaction that locks the outbox row only and conditionally sets `published_at`, requiring the expected `event_id`, current `lease_owner`, current `lease_generation`, and an unexpired lease. Commit and release the outbox lock; do not hold the audit-head lock during this step. If the claim expired, acquire a new claim and use its new generation before acknowledging.

Unknown outbox-completion commit response:

- reconnect to the aggregate database and inspect the outbox row
- if `published_at` is set for the same event, completion succeeded
- if it remains pending, first confirm the exact event is durable in the audit chain, then acquire/verify a current unexpired claim and retry completion with that claim's exact owner and generation
- if the audit event cannot be confirmed, retry publication with the same stable ID/payload; never mark it published based only on the lost response
- if the outbox row or payload conflicts with the publisher's event, stop and fail closed

Crash/retry behavior:

- before the aggregate transaction commits: aggregate mutation and outbox intent both roll back; there is nothing to publish
- after aggregate commit but before publisher claim: pending intent remains durable and another publisher can claim it
- after claim but before audit append: lease expiry permits retry with the same identity
- after audit append commit but before outbox completion: retry appends the same ID/payload; audit deduplication returns the existing event, then the publisher marks it published
- during append commit with unknown outcome: use the audit-store inspection rule above; never infer rollback from connection loss
- after outbox completion commit with unknown outcome: inspect `published_at`; repeat completion only if it remains pending and the audit record is verified

Concurrent publishers may produce duplicate delivery attempts, especially around lease expiry or lost responses. A unique event ID plus exact canonical-payload comparison makes a matching retry idempotent; a same-ID/different-payload event is a hard conflict. This is durable at-least-once publication with idempotent append, not exactly-once delivery.

Authority boundary:

- publisher reads outbox payload and updates only its delivery metadata; audit append records evidence only
- neither a pending nor published outbox row grants authorization, consumes authorization, changes operation state, changes dispatch marker, or calls a payment adapter
- audit publication failure or acknowledgement must never trigger payment retry or redispatch
- payment execution continues to require the independent exact authorization, kill-switch checks, and committed dispatch marker

## 5. Concurrency and crash walkthroughs

### Two requests, one API idempotency key

**VERIFIED/PROPOSED**

- unique `key_digest` constraint determines one logical request
- second fingerprint mismatch gets conflict
- second same-fingerprint request replays or sees existing lease/result
- provider dispatch remains governed by operation reservation and marker

### Two authorization consumers

**PROPOSED**

- one conditional authorization update succeeds
- first request consumes and claims operation
- second request cannot consume again
- no second dispatch marker or adapter call is admitted

### Kill switch races with claim

**PROPOSED**

- activation, claim, and marker creation all lock the same singleton row, before any operation/approval, authorization, or event row, as defined in section 3.4
- enable-first: claim fails; authorization remains issued
- claim-first: claim alone does not admit dispatch; marker creation must reacquire the singleton lock and recheck the switch
- activation before marker: marker fails, even after claim; no provider call is allowed
- marker before activation: committed marker is the dispatch-admission boundary and later activation cannot retract it

### Crash after dispatch marker

**PROPOSED**

- operation remains `CLAIMED/MAY_HAVE_DISPATCHED` or becomes `UNCERTAIN/MAY_HAVE_DISPATCHED`
- no automatic redispatch
- trusted reconciliation is required

### Crash after provider acceptance

**PROPOSED**

- local operation remains uncertain if completion is lost
- no automatic provider POST/retry
- read-only reconciliation or operator-approved verifier can resolve it

### Database connection loss during commit

**PROPOSED**

A connection-loss response does not prove whether PostgreSQL committed or rolled back. No provider I/O or redispatch decision may rely on the lost response alone.

For every lost commit response, reconnect and inspect durable rows in a new transaction before retrying or taking another action. Never infer rollback from a connection exception.

- **Reservation:** inspect API idempotency and operation rows by their original keys and fingerprints. Replay the exact existing reservation/result if committed; retry reservation only after confirming matching rows are absent and no conflicting identity exists.
- **Authorization claim:** inspect operation and authorization together. If the exact `CLAIMED`/`consumed` pair is durable, do not claim again; continue only through a fresh marker transaction. If both remain `RESERVED`/`issued`, a claim retry may be considered after full revalidation. Any mixed or mismatched state fails closed for targeted recovery.
- **Dispatch marker:** a lost marker-commit response never authorizes adapter invocation, regardless of the caller's prior state. Reconnect and inspect. If `MAY_HAVE_DISPATCHED` is durable, prohibit redispatch and require trusted reconciliation. If it remains `NOT_DISPATCHED`, permit targeted recovery only when no provider invocation could have occurred; do not infer rollback from the exception.
- **Finish:** inspect the operation. If the exact terminal result is durable, replay it. If still nonterminal, retry the same finish only when the exact trusted result is still available and the state/marker matrix in section 4.4 permits it. Otherwise retain the marker state and reconcile; never invoke the adapter again.
- **Reconciliation:** inspect the operation and reconciliation evidence. If the exact terminal reconciliation is durable, replay it. If still uncertain, retry only the same trusted, fully bound evidence through an idempotent reconciliation transaction. Conflicting or incomplete evidence fails closed; reconciliation never invokes the payment adapter.

The marker is conservative: `MAY_HAVE_DISPATCHED` means provider I/O may have occurred or may never have occurred, so redispatch is forbidden. `NOT_DISPATCHED` permits recovery only if the system can establish that provider invocation was impossible.

### Recovery of already uncertain operation

**PROPOSED**

- recovery returns terminal uncertain and does not call adapter
- only trusted reconciliation updates terminal outcome

## 6. SQLite-to-PostgreSQL migration

### Schema migration

**IMPLEMENTED FOUNDATION; DATA MIGRATION REMAINS PROPOSED**

Use Alembic for PostgreSQL schema migrations. Its ordered revision graph and
PostgreSQL `alembic_version` table provide versioned, repeatable migration
history, while PostgreSQL transactional DDL allows the initial schema and its
revision record to commit or roll back together. The Alembic environment
requires an explicit `AGENTSENTINEL_POSTGRES_DSN` and rejects unknown
revisions or an incomplete schema already recorded at the current head.
Migrations run only through the separate Alembic CLI; application startup does
not apply schema changes. Applied revision files are immutable; later schema
changes require a new revision.

- freeze a migration version
- introduce PostgreSQL constraints matching SQLite semantics
- migrate with explicit data conversion
- keep migration tooling out of runtime application startup

Type mappings:

**PROPOSED money representation, bounded by VERIFIED source validation:** proposed payment tables and canonical events use `amount_minor BIGINT` plus an allowlisted currency. The Sandbox reconciliation evidence table is an intentional exception with a narrower USD $0.01–$10.00 limit because that is the existing manual Sandbox validator's contract. Where canonical request/event JSON is retained, normalize its monetary value to integer minor units; do not retain a second authoritative decimal amount.

- `Money.amount` is finite, positive, and at most `Decimal("999999999")`; string inputs must be plain decimal strings of at most 18 characters, and float inputs are rejected [schema/payment.py](../src/agentsentinel/schema/payment.py#L36-L55).
- Supported currencies and maximum fractional digits are USD=2, EUR=2, JPY=0. More fractional digits are rejected; do not round [schema/payment.py](../src/agentsentinel/schema/payment.py#L26-L66).
- Therefore USD/EUR `amount_minor` is in `[1, 99_999_999_900]`; JPY `amount_minor` is in `[1, 999_999_999]`. Apply the corresponding currency-aware database check and validate before every insert, update, and import.
- Both maxima fit signed PostgreSQL `BIGINT` (`9_223_372_036_854_775_807`). Still check conversion bounds before casting; reject overflow and out-of-range values rather than clamp, wrap, or round.
- Convert SQLite `amount_text` by exact `Decimal` parsing and integer scaling only after validating source currency precision and the `Money` maximum. Reject malformed, non-finite, non-positive, over-maximum, or over-precision values.
- API/display conversion divides the integer by `10^currency_exponent` and formats using that currency's scale; JPY has zero fractional digits.
- Never infer minor units from floating point or silently round migration data.

The Sandbox exception is limited to manual reconciliation evidence. It does not
change the generic `Money` range, other payment tables, or existing SQLite
validation.

### PostgreSQL role and migration boundary

The selected migration mechanism is versioned Alembic revisions with a
PostgreSQL `alembic_version` history. Migrations are explicit CLI operations,
transactional where PostgreSQL supports transactional DDL, and never run during
application startup. Applied revisions are immutable; hardening changes use a
new revision. Downgrade is refused rather than silently deleting application
data. Migration preflight rejects unknown revisions, schema-definition drift,
missing singleton rows, invalid audit-chain state, and an unverified runtime
permission model.

Migration owner and runtime application group are separate no-login roles.
The migration owner owns schema objects but has no superuser or
cluster-administration attributes. The runtime role has schema `USAGE` only
in this phase: no repositories exist, so no table DML or sequence privileges
are granted yet. `TRUNCATE` guards, append-only triggers, and ownership
separation do not protect against a trusted database owner or superuser.
Deployment SQL, required environment settings, and the ownership procedure
for an existing `p21_0001` schema are documented in
[POSTGRESQL_ROLE_SETUP.md](./POSTGRESQL_ROLE_SETUP.md).

Other mappings:

- SQLite text timestamps -> PostgreSQL `timestamptz`
- SQLite integer booleans -> PostgreSQL booleans
- JSON text -> JSONB only after validation
- result JSON fields should remain bounded and validated

**VERIFIED:** `Money` validates the supported currency allowlist, decimal precision, positivity, and application amount bounds using `Decimal` [schema/payment.py](../src/agentsentinel/schema/payment.py#L26-L66). SQLite amount-bearing tables retain `amount_text` and do not impose an independent SQL numeric range [payment_sqlite.py](../src/agentsentinel/payment_sqlite.py#L243-L275).

**IMPLEMENTED in `p21_0001`:** PostgreSQL stores payment amounts as integer `BIGINT amount_minor` values and applies database checks for supported currencies and currency-specific ranges. Canonical event money is also checked for integer minor units and valid currency [p21_0001_initial_schema.py](../migrations/versions/p21_0001_initial_schema.py#L20-L31).

**NOT IMPLEMENTED:** No PostgreSQL runtime repository currently converts application `Decimal` values to minor units or validates requests before persistence. That adapter must preserve exact precision, reject unsupported currencies and overflow, and never round; database checks do not replace application-level validation.

### Data migration

**PROPOSED**

- enable kill switch
- stop application writes and provider dispatch
- reconcile or record unresolved `CLAIMED/UNCERTAIN` operations
- take consistent backups of SQLite database, WAL, audit DB and sidecar checkpoints
- export in deterministic batches
- preserve operation/fingerprint/authorization/approval IDs
- write migration manifest with row counts, checksums and state counts

No migration should silently reclassify uncertain operations.

### Dual writes

**NOT RECOMMENDED**

Dual writes cannot provide atomic consistency across SQLite and PostgreSQL while approval, operation and audit state are split.

The recommended cutover is:

1. stop writes
2. validate/export source snapshot
3. import and verify PostgreSQL
4. cut application repositories over
5. keep SQLite read-only as migration evidence

### Rollback

**PROPOSED**

- stop dispatch before rollback
- do not switch back to stale SQLite after PostgreSQL accepted writes
- retain PostgreSQL as authoritative or perform a reviewed forward repair
- reverse migration is only allowed after a new snapshot and reconciliation

## 7. Audit migration

**PROPOSED**

- migrate event rows in sequence order
- recompute every hash chain
- preserve `previous_record_hash` and `current_record_hash`
- verify `record_id`, event type, timestamp and actor
- preserve or migrate the external checkpoint as independently administered evidence
- block cutover on sequence gaps or mismatch

**PROPOSED outbox migration and cutover:**

- create `payment_audit_outbox` in the same PostgreSQL database as the migrated payment aggregates
- stop source writes and publisher activity while taking the consistent source snapshot
- migrate existing audit events/chain/head/checkpoint and verify exact sequence/hash agreement before enabling publication
- migrate every outbox row, preserving its stable `event_id`, `dedupe_key`, immutable sanitized payload, attempt count, and publication state; do not generate replacement IDs
- for pending rows, preserve them as pending and publish after target verification
- for leased rows, stop/expire source leases, then inspect the migrated audit chain by stable event ID and exact payload: mark published only if the matching chain record verifies; otherwise clear `lease_owner` and `lease_expires_at`, preserve the generation, and return the row to pending
- for rows already marked published, verify the exact event ID and canonical payload in the migrated audit chain; if missing or mismatched, block cutover and investigate rather than silently accepting the published flag
- resume the publisher only after aggregate, outbox, audit chain, and external checkpoint verification succeeds
- reconcile legacy aggregate events against the source audit chain before cutover. The current SQLite flow has no transactional outbox, so an event missing from both audit storage and any durable source event record cannot be reconstructed from current aggregate state alone. Record such gaps as migration exceptions; do not fabricate historical events or claim complete audit coverage without evidence
- after cutover, use the outbox for all newly committed audit-worthy aggregate transitions; do not dual-write directly from the gateway and outbox publisher

PostgreSQL transaction serialization alone is not sufficient to guarantee tamper-evidence outside the database trust boundary.

## 8. Implementation sequence

### Stage 1: Read-only parity and schema

**PROPOSED**

- add PostgreSQL migration files
- add schema and constraint tests
- preserve SQLite as default

Acceptance:

- schema creates cleanly
- state/nullability matches SQLite behavior
- migration checksum report validates

### Stage 2: Repository adapter

**PROPOSED**

- add PostgreSQL operation/authorization/kill-switch repository implementations
- keep gateway policy and adapter sequencing unchanged
- preserve repository interfaces

Acceptance:

- same gateway tests pass through PostgreSQL adapter
- no adapter changes

### Stage 3: Concurrency and transaction tests

**PROPOSED**

- concurrent duplicate operation reservation
- concurrent authorization claim
- kill-switch race
- marker race
- crash/rollback injections

Acceptance:

- one claim winner
- one dispatch marker
- no uncertain redispatch

### Stage 4: API idempotency and approval migration

**PROPOSED**

- PostgreSQL API idempotency lease and completion
- approval/authorization issuance
- owner-conditional completion

Acceptance:

- stale owner cannot complete
- terminal replay works
- legacy rows remain non-reconstructable

### Stage 5: Audit migration and cutover

**PROPOSED**

- migrate/revalidate audit chain
- run backup/restore
- disable writes/cut over
- reconcile unresolved states

Acceptance:

- no lost events, sequence gaps or mismatched states
- kill switch and dispatch remain fail-safe

## 9. Required tests

### Concurrency

- two identical API idempotency requests
- two mismatched API fingerprints
- two authorization claim calls
- operation fingerprint conflict
- kill-switch race at claim and marker phases

### Crash and rollback

- crash after reservation
- crash after authorization claim
- crash after dispatch marker
- crash after provider acceptance simulation
- database connection loss during commit
- API completion failure after gateway completion

### State invariants

- authorization consumed exactly once
- marker only transitions `NOT_DISPATCHED -> MAY_HAVE_DISPATCHED`
- uncertain operations remain non-resubmittable
- terminal operations remain terminal
- audit event hashes and sequence references remain internally consistent; audit sequence numbers are contiguous because every append serializes on and advances the singleton audit head in the same transaction

### Migration parity

- row counts and checksums
- operation state distributions
- authorization status distributions
- approval state distributions
- kill-switch state
- audit sequence/hash verification
- legacy identity fields remain null or block recovery

## 10. Open questions

1. Will PostgreSQL be self-managed or managed?
2. What are RPO/RTO and backup retention requirements?
3. Which database roles and TLS/secret setup are required?
4. Should payment state and telemetry audit share one PostgreSQL database, or remain separate schemas/databases?
5. Where should externally administered audit checkpoints reside?
6. Who owns unresolved reconciliation operations?
7. What is the permitted provider reconciliation mechanism?
8. Will the application support read-only PostgreSQL during cutover recovery?
9. Which states require operator intervention instead of automatic migration resolution?
10. Can existing SQLite audit history be migrated without losing independently anchored evidence?

## 11. Existing migration plan comparison

The existing [POSTGRESQL_MIGRATION_PLAN.md](POSTGRESQL_MIGRATION_PLAN.md) already recommends:

- same schema and migration owner
- `BEGIN IMMEDIATE` replacement by PostgreSQL transactions/locks
- dispatch-marker uncertainty preservation
- audit checkpoint separation
- no dual-write
- kill switch enabled during cutover
- migration verification and rollback controls

This design preserves those recommendations and adds:

- API idempotency owner/lease state
- exact one-row targeted recovery
- repository-contract boundary
- explicit foreign key and index guidance
- concurrency/crash walkthroughs

## 12. Final verdict

**Implemented foundation:** Alembic revision `p21_0001` creates the initial PostgreSQL schema. The PostgreSQL payment repository, runtime execution, data migration, and cutover remain unimplemented; SQLite remains authoritative.

**Migration readiness:** the schema foundation was validated against PostgreSQL 18.7 in disposable test schemas. This does not establish PostgreSQL parity or production readiness, which remain OPEN due to hosting, backup, identity, audit placement/checkpoint, reconciliation, and operational ownership decisions.
