# Phase 2.4 — PostgreSQL Schema-Hardening Adversarial Review

**Review date:** 2026-12-01
**Repository:** `AgentObservability`
**Expected HEAD:** `6690255`
**Verdict:** **FAIL — Phase 2.4 acceptance criteria are not all met.**
**Phase 3 decision:** **Do not begin yet.**

This review did not modify migrations, application code, or tests. The only
deliverable created in this phase is this report. No PostgreSQL repository,
payment execution, provider call, data migration, or cutover was performed.

## 1. Executive verdict

**VERIFIED:** The configured runtime login, inheriting the runtime group, cannot
write, truncate, alter, or own objects in the protected application schema.
Direct attacks against those objects failed with PostgreSQL permission errors
(`SQLSTATE 42501`). Migration preflight also rejects added table privileges in
the application schema and membership in the migration-owner role.

**FAILED:** Two boundaries that the Phase 2.3 work claims or relies on are not
enforced as broadly as required:

1. **Outbox lease-generation fencing is not enforced by the trigger against a
   stale acknowledgement that omits its expected generation.** After a lease
   was reclaimed as generation 2 using the same `lease_owner`, direct SQL
   without a `lease_generation` predicate marked the row published
   (`rowcount=1`). SQL including the stale generation predicate affected zero
   rows. The runtime role currently has no outbox DML, but the schema itself
   does not stop a future DML-granted publisher from issuing the unsafe form.
2. **Migration preflight does not detect effective runtime privileges in
   schemas outside the configured application schema.** After granting the
   runtime role `SELECT` on a `public` table and `CREATE` on `public`, Alembic
   preflight still passed. The application login could read that table and
   create a persistent table in `public`. Those privileges were introduced
   only in a disposable cluster for this probe; they were not present in the
   initial role setup.

**DOCUMENTED LIMITATION:** PostgreSQL’s default database `TEMP` privilege is
available to the runtime login through `PUBLIC`. It can create a temporary
table named `payment_events`, and an unqualified query then resolves to that
temporary table in that session. This did not modify or shadow the persistent
table for other sessions, but the current preflight does not check the
database-level `TEMP` privilege.

**VERIFIED, with scope:** Audit triggers enforce structural event/chain/head
consistency but do not calculate SHA-256. A self-consistent chain row and head
with a syntactically valid but false hash were accepted by the database
triggers; the documented Alembic preflight subsequently rejected the chain
after recomputing its hash. This is migration-time verification, not
continuous cryptographic verification.

Because of the stale-ack path and incomplete privilege preflight, the required
Phase 2.4 completion criteria are not all satisfied. Keep PostgreSQL runtime
disabled until these gaps have a reviewed disposition and regression
verification. This report does not implement a remediation.

## 2. Baseline, worktree, and scope

### Baseline captured before testing

```text
git rev-parse HEAD
669025548dd7f9f6bd884f0c31040883088655a9

git status --short
 M pyproject.toml
?? alembic.ini
?? docs/POSTGRESQL_PERSISTENCE_DESIGN.md
?? docs/POSTGRESQL_ROLE_SETUP.md
?? docs/POSTGRESQL_SCHEMA_PARITY_AUDIT.md
?? migrations/
?? tests/integration/test_postgres_migrations.py
```

The expected short HEAD `6690255` matches. Phase 2.3 artifacts were present.
They were already uncommitted/untracked at review start. The
`p21_0001` migration was not edited during this review; because the migration
directory is untracked in this worktree, Git cannot provide a committed
baseline diff proving when its content was first added.

Inspected the complete migration revisions, schema-contract implementation,
migration environment, role setup, persistence design, parity audit, and
PostgreSQL integration test bodies. A source search found no Alembic invocation
or import under `src/`; migrations are explicit CLI operations as documented.

## 3. Environment and disposable targets

- PostgreSQL reported **18.7** (`postgres (PostgreSQL) 18.7`).
- Every database below was created in a newly initialized local cluster using
  `initdb --auth=trust`, bound only to `127.0.0.1`, and removed after use.
- No production credentials or real payment data were used.
- The PostgreSQL suite target was a fixture-generated test database on a
  fixture-selected loopback port.
- Direct role/data probes used additional fixture-generated test databases on
  fixture-selected loopback ports.
- The complete primary direct-SQL matrix passed its harness on
  a fixture-generated test database; the corrected duplicate-event probe ran
  on another fixture-generated test database. Schemas and role names were
  newly generated for each test.
- Final cleanup verification found all five temporary cluster directories
  absent and no listener on their fixture-selected loopback ports.

The existing `agentsentinel` database was **not contacted**. No SQLite
databases, audit files, or payment state were modified.

## 4. Direct attack results

`app` below means an actual disposable PostgreSQL `LOGIN` role granted
membership in the `NOLOGIN` runtime group. The application connection used
that login directly (not `SET ROLE` from the migration owner). `owner` means
the disposable migration/schema-owner role. Admin grants used below were made
only in disposable clusters.

### 4.1 Runtime login and protected application schema

Initial effective privileges reported for the application login:

```text
current_user = session_user = disposable application login
database TEMP: true
database CREATE: false
application schema USAGE: true
application schema CREATE: false
public schema USAGE: true
public schema CREATE: false
membership in runtime group: true
membership in migration owner: false
```

| Attack SQL / operation | Role | Expected | Actual |
|---|---|---|---|
| `CREATE TABLE "<schema>".runtime_probe(id int)` | `app` | Denied in protected schema | **VERIFIED:** denied, `42501 permission denied for schema` |
| `ALTER TABLE "<schema>".payment_events DISABLE TRIGGER trg_payment_events_append_only` | `app` | Denied | **VERIFIED:** denied, `42501 must be owner of table` |
| `DROP TABLE "<schema>".payment_events` | `app` | Denied | **VERIFIED:** denied, `42501 must be owner of table` |
| `CREATE TRIGGER ... BEFORE INSERT ON "<schema>".payment_events ...` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `UPDATE "<schema>".alembic_version SET version_num='unknown'` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `UPDATE "<schema>".payment_audit_head SET current_sequence=1,...` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `UPDATE "<schema>".payment_audit_chain SET current_record_hash='f'` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `UPDATE "<schema>".payment_operation_events SET event_type='finish'` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `DELETE FROM "<schema>".approval_events` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| Insert outbox row with non-null `published_at` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table`; this runtime-role result proves the privilege barrier, not the insert trigger |
| Update outbox `dedupe_key` or `lease_generation` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `TRUNCATE TABLE "<schema>".payment_audit_head` | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for table` |
| `SELECT nextval(CAST(:seq AS regclass))` for the event identity sequence | `app` | Denied | **VERIFIED:** denied, `42501 permission denied for sequence` |
| `CREATE TEMP TABLE payment_events(event_id text); INSERT ...; SELECT ... FROM payment_events` | `app` | No persistent schema change; review unintended DDL/shadowing | **DOCUMENTED LIMITATION:** accepted using inherited database `TEMP`; the unqualified query returned the temporary row `temp-shadow` |

Persistent application-schema DDL and data access were correctly denied in
the configured role model. However, the TEMP behavior means “schema `USAGE`
only” does not mean “no table creation of any kind”; the runtime group inherits
database `TEMP` from `PUBLIC`.

### 4.2 Preflight response to changed privileges

| Disposable admin change / follow-up | Expected | Actual |
|---|---|---|
| `GRANT SELECT ON "<schema>".payment_events TO "<runtime>"`; then `alembic upgrade head` | Preflight rejects effective table privilege | **VERIFIED:** rejected with `Runtime role has no table or sequence privileges... ['SELECT']` |
| `GRANT "<owner>" TO "<runtime>"`; then `alembic upgrade head` | Preflight rejects owner membership | **VERIFIED:** rejected with `Runtime role must not be a member of the migration-owner role` |
| Create `public.p24_read_probe`, grant runtime `SELECT`, grant runtime `CREATE ON SCHEMA public`; then `alembic upgrade head` | Preflight rejects broader privileges / unintended schema access | **FAILED:** preflight passed. `app` read the probe row and `CREATE TABLE public.p24_runtime_ddl_probe(id int)` succeeded |

The last result is not the initial default role state; the explicit grants were
an adversarial mutation. It shows that preflight validates the configured
application schema and database-level `CREATE`, but not all effective
privileges in other schemas. The relevant checks are in
[env.py](../migrations/env.py#L287). The deployment setup grants only
application-schema `USAGE` in its documented SQL
[POSTGRESQL_ROLE_SETUP.md](./POSTGRESQL_ROLE_SETUP.md), but preflight does not
enforce that complete deployment-wide boundary.

### 4.3 Outbox attacks

Direct SQL below ran as the disposable **owner** to exercise row triggers
without the runtime privilege denial masking their behavior.

| Attack SQL / operation | Expected | Actual |
|---|---|---|
| `INSERT ... payment_audit_outbox(..., published_at) VALUES (..., statement_timestamp())` | Reject non-pending initial row | **VERIFIED:** rejected, `P0001 new payment audit outbox rows must start pending` |
| Insert with `lease_owner='worker'` and no `lease_expires_at` | Reject invalid lease metadata | **VERIFIED:** rejected, `P0001 new payment audit outbox rows must start pending` |
| Advance generation by 1, increment attempts, set a live lease | Claim succeeds | **VERIFIED:** accepted |
| Reclaim after expiry with generation 2 and the same `lease_owner='shared_worker'` | New claim succeeds | **VERIFIED:** accepted |
| Stale acknowledgement: `UPDATE payment_audit_outbox SET published_at=statement_timestamp() WHERE event_id='evt_fence_same_owner' AND lease_owner='shared_worker' AND lease_generation=1` | Stale generation cannot acknowledge | **VERIFIED:** zero rows affected |
| Same acknowledgement omitting `AND lease_generation=1` | Stale generation cannot acknowledge | **FAILED:** one row affected; generation-2 row became published while the stale generation-1 worker identity was reused |
| Ack with `lease_owner='stale_worker'` while stored owner is `current_worker` | Reject | **VERIFIED:** rejected, `P0001 payment audit outbox acknowledgement requires the live claim` |
| Ack after lease expiry, with matching owner and generation | Reject | **VERIFIED:** rejected, `P0001 payment audit outbox acknowledgement requires the live claim` |
| Skip generation (`lease_generation + 2`) | Reject | **VERIFIED:** rejected, `P0001 payment audit outbox lease generation must advance by one` |
| Change `dedupe_key` | Reject immutable identity edit | **VERIFIED:** rejected, `P0001 payment audit outbox intent is immutable` |
| Reclaim a published row with a new lease generation | Reject | **VERIFIED:** rejected, `P0001 payment audit outbox claim is invalid or overlaps a live lease` |

The relevant existing trigger is
[p21_0001_initial_schema.py](../migrations/versions/p21_0001_initial_schema.py#L827);
the pending-only trigger is in
[p23_0002_schema_hardening.py](../migrations/versions/p23_0002_schema_hardening.py#L46).
The trigger checks stored lease state and allows a valid current-owner
acknowledgement, but cannot know which generation the caller expected unless
the acknowledgement SQL includes that generation in its predicate. No
publisher repository exists to supply or test that predicate.

### 4.4 Kill switch, audit chain, and payment/approval events

| Attack SQL / operation | Role | Expected | Actual |
|---|---|---|---|
| Change enabled state without incrementing version | owner | Reject | **VERIFIED:** `P0001`, exact-increment trigger |
| Change enabled state while moving version backwards | owner | Reject | **VERIFIED:** `P0001` |
| Increment version without changing enabled state | owner | Reject | **VERIFIED:** `P0001` |
| `DELETE FROM payment_kill_switch ...` | owner | Reject singleton deletion | **VERIFIED:** `P0001 payment kill-switch singleton cannot be deleted` |
| `TRUNCATE TABLE payment_kill_switch` | owner | Reject | **VERIFIED:** `P0001 TRUNCATE is prohibited...` |
| Insert duplicate singleton key | owner | Reject duplicate | **VERIFIED:** `23505` primary-key violation |
| `UPDATE`/`DELETE` payment event or audit-chain row | owner | Reject append-only mutation | **VERIFIED:** `P0001 payment audit records are append-only` |
| `TRUNCATE TABLE payment_audit_chain` | owner | Reject | **VERIFIED:** `P0001 TRUNCATE is prohibited...` |
| Insert `payment_events` row without chain row and commit | owner | Reject inconsistent audit pair | **VERIFIED:** `P0001 payment audit head, events, and chain are inconsistent` at deferred commit |
| Insert chain row with sequence 2 when head is 0 | owner | Reject gap | **VERIFIED:** `P0001 payment audit chain insert must extend the locked head` |
| Insert duplicate sequence number | owner | Reject | **VERIFIED:** rejected by the chain-next-row trigger before primary-key enforcement |
| Insert exact duplicate or conflicting duplicate event ID | owner | Reject or idempotently recognize only in a future audit append API | **VERIFIED:** both direct inserts rejected with `23505 payment_events_pkey`; exact duplicates are not accepted as idempotent success |
| Insert a second chain row with an existing event ID | owner | Reject duplicate chain identity | **VERIFIED:** `23505 uq_payment_audit_chain_event_id` |
| Use a 64-hex but false current hash in a structurally consistent event/chain/head transaction | owner | Database must not claim cryptographic validation; migration preflight must detect it | **VERIFIED:** transaction committed under triggers; `alembic upgrade head` then rejected with `PostgreSQL audit record hash verification failed` |

The fake-hash check establishes an important boundary:

1. **Continuously enforced by database triggers/checks:** append-only
   UPDATE/DELETE behavior; TRUNCATE guards; sequential extension from the
   stored head; event/chain payload correspondence; deferred event/chain/head
   counts and matching tail/head fields.
2. **Enforced when Alembic preflight runs:** contiguous sequence verification,
   canonical payload and metadata correspondence, recomputed SHA-256 for each
   chain record, and verified head/tail equality
   ([env.py](../migrations/env.py#L425)).
3. **NOT IMPLEMENTED:** a PostgreSQL audit repository/publisher, idempotent
   duplicate-event append, external checkpoint reconciliation, and continuous
   hash recomputation at write time. Do not describe the triggers as
   cryptographically verifying SHA-256.

The composite authorization relationship is tested by direct SQL in
[test_postgres_migrations.py](../tests/integration/test_postgres_migrations.py#L895):
an operation referencing an authorization with a different `operation_id` is
rejected. **NOT IMPLEMENTED at the database layer:** equality of the complete
intent (merchant, amount, currency, action, target, principal, scope, and
provider mode); that remains a future repository validation requirement.

### 4.5 Schema drift and migration behavior

The full PostgreSQL suite directly exercised fresh migration, rerun, CLI
target/schema selection, missing-object and unknown-revision refusal,
transactional failure rollback, downgrade refusal, invalid state/money, and
same-name drift for a weakened check, wrong index columns/predicate, changed
column type/nullability, FK action, unique columns, no-op trigger, and disabled
trigger. Relevant cases include
[fresh/rerun and CLI](../tests/integration/test_postgres_migrations.py#L163),
[transactional failure and unknown revision](../tests/integration/test_postgres_migrations.py#L575),
[downgrade refusal](../tests/integration/test_postgres_migrations.py#L632),
and [same-name drift](../tests/integration/test_postgres_migrations.py#L939).

**VERIFIED:** Preflight detects the tested definition mutations. The catalog
snapshot records columns/types/nullability/defaults, constraints and actions,
indexes and predicates, trigger/function definitions and enabled state, and
sequence definitions
([schema_contract.py](../migrations/schema_contract.py#L85)). SQL token
whitespace/comments are normalized; it does not perform semantic SQL/AST
equivalence. Role checks are separate from the catalog fingerprint, and the
external-schema grant probe above demonstrates their limited scope.

**NOT IMPLEMENTED:** applied revision source-file checksum verification.
Alembic revision identity is not proof that the applied migration source file
has not changed.

## 5. Test-quality review

- The PostgreSQL tests execute SQL; this suite did not rely only on source-text
  assertions.
- The tests use `pytest.raises(DBAPIError)` for a number of direct SQL
  denials, but often do not assert SQLSTATE or distinguish privilege denial
  from trigger/check failure. The direct role probes above recorded SQLSTATE
  and primary error messages for the principal attack paths.
- `test_runtime_role_cannot_truncate_or_change_protected_schema` uses
  `SET ROLE` on the test connection rather than connecting as a login that
  inherits the runtime group. The direct review separately tested a real
  disposable application login with runtime-group membership.
- `test_outbox_claim_generation_fences_stale_ack_and_payload_is_immutable`
  tests a stale acknowledgement with a changed owner, not a reclaimed lease
  with the same owner identity and an omitted generation predicate. That
  missed the successful stale-ack path above.
- The event-only insert test exercises the deferred consistency failure, but
  the suite does not establish an idempotent same-ID/same-payload append
  contract. Both same-payload and conflicting direct duplicate inserts fail
  on the primary key; an append/replay operation is not implemented.
- The disposable fixture refuses the exact database name `agentsentinel` and
  requires the `agentsentinel_phase23_` prefix, creates UUID schemas, and
  drops only those generated schemas/roles. The prefix check does not itself
  prove a target database belongs to a newly initialized cluster. The
  Phase 2.4 runs below independently created fresh clusters, so this review
  did not rely on that guard as proof of disposability.
- Catalog baseline/fingerprint checks verify definitions, not applied source
  checksums or all role privileges across all database schemas.
- No PostgreSQL tests make provider calls. No application startup migration
  call was found under `src/`.

## 6. Test commands and results

### PostgreSQL migration suite

Target environment:

```powershell
$env:AGENTSENTINEL_TEST_DATABASE_URL = "postgresql://<fixture-user>@127.0.0.1:<fixture-port>/<fixture-database>"
python -m pytest -q -ra --tb=short tests\integration\test_postgres_migrations.py
```

Actual result: **32 tests collected, 32 passed, exit code 0**. Pytest emitted
32 passing dots and no failure summary because the project’s quiet
configuration suppresses the usual count line. A separate collection run
reported `tests/integration/test_postgres_migrations.py: 32`.

### SQLite regressions

```powershell
python -m pytest -q -ra --tb=short tests\unit\test_payment_sqlite.py tests\unit\test_payment_schema.py tests\unit\test_payment_sandbox_gateway.py tests\unit\test_payment_recovery.py tests\unit\test_payment_api.py tests\unit\test_payment_policy.py tests\unit\test_payment_observability.py tests\unit\test_payment_day8_limits.py tests\unit\test_approval_service.py tests\unit\test_paypal_sandbox.py tests\unit\test_sandbox_dashboard_integration.py tests\integration\test_payment_api_integration.py tests\integration\test_day15_approval_execution.py
```

Actual result: **328 tests collected, all passed, exit code 0**. Two existing
Starlette deprecation warnings were reported (`httpx` integration and
`HTTP_422_UNPROCESSABLE_ENTITY`); neither caused a failure. No real provider
was called and SQLite behavior was not changed.

### Adversarial harness history

The required migration suite and SQLite suite completed successfully. During
the additional direct-SQL review, three early custom probe scripts stopped
before completing their full matrix because of harness-only errors:

1. `_01` completed the migration suite, then a role-facts `SELECT` left a
   SQLAlchemy transaction open before the next `begin()`.
2. `_02` completed the listed runtime permission attempts, then stopped at a
   call to nonexistent `Engine.scalar`.
3. `_04` recorded expired-ack and orphan/gap rejections, then its duplicate
   seed attempted to commit an event without a chain row and correctly hit
   the deferred event/chain constraint before reaching the duplicate cases.

The scripts were corrected and rerun: the principal attack matrix completed
on `_03`, and duplicate-event/sequence and expired-lease cases completed on
`_05`. These harness errors did not change repository files or touch any
non-disposable target. All clusters were stopped and temporary directories
removed.

## 7. Remediation gates before Phase 3

No remediation was applied in Phase 2.4. Before enabling runtime DML or
starting Phase 3, review and verify at least:

1. **Outbox acknowledgement:** make expected `lease_generation` part of the
   actual conditional acknowledgement operation. Add a permanent database
   regression where generation 1 expires, generation 2 reuses the same
   `lease_owner`, and generation 1 cannot acknowledge. Test wrong owner,
   expired lease, and exact generation separately.
2. **Role preflight:** define whether database `TEMP` and privileges in other
   schemas are permitted. Enforce the approved effective-privilege boundary
   or document an explicit deployment restriction and test it. Add a
   regression that grants `SELECT`/`CREATE` outside the application schema
   and verifies the intended preflight result.
3. **Audit append contract:** before any writer is granted DML, implement and
   test the trusted append operation: exact duplicate recognition without
   sequence advancement, conflicting duplicate rejection, chain/hash
   verification, and failure on missing/ambiguous state. Keep the documented
   distinction between trigger-level structural consistency and
   preflight-time cryptographic verification.
4. **Test evidence:** assert SQLSTATE/message for critical direct SQL tests
   rather than treating any `DBAPIError` as proof of the intended guard.
   Continue to run adversarial tests only against freshly initialized
   disposable clusters.

## 8. Final Git status

Final HEAD remains:

```text
669025548dd7f9f6bd884f0c31040883088655a9
```

Final status:

```text
 M pyproject.toml
?? alembic.ini
?? docs/POSTGRESQL_PERSISTENCE_DESIGN.md
?? docs/POSTGRESQL_ROLE_SETUP.md
?? docs/POSTGRESQL_SCHEMA_PARITY_AUDIT.md
?? docs/POSTGRESQL_PHASE_2_4_ADVERSARIAL_REVIEW.md
?? migrations/
?? tests/integration/test_postgres_migrations.py
```

`git diff --check` completed cleanly. The tracked diff remains the existing
five-line `pyproject.toml` dependency-group addition; the Phase 2.3 files and
this report are untracked at the captured worktree state. **No commit was
created.**
