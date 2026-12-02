# Phase 2.4.1 — PostgreSQL Hardening Remediation

## Scope and outcome

This phase remediates the three findings recorded in
[`POSTGRESQL_PHASE_2_4_ADVERSARIAL_REVIEW.md`](./POSTGRESQL_PHASE_2_4_ADVERSARIAL_REVIEW.md).
The result is a follow-up Alembic revision, `p241_0003`, plus stricter runtime
privilege preflight and regression coverage. `p21_0001` and `p23_0002` were not
rewritten. Existing migration history is preserved; a database already at
`p23_0002` must apply the new forward revision.

| Finding | Status | Evidence |
|---|---|---|
| An acknowledgement could omit the expected lease generation and publish a reclaimed event under a reused worker name. | **VERIFIED — remediated** | Runtime acknowledgement is exposed through a function requiring event ID, owner, and generation; PostgreSQL tests exercise stale, wrong-owner, expired, repeated, and successful acknowledgements. |
| Preflight missed effective runtime privileges outside the application schema. | **VERIFIED — remediated** | Preflight checks runtime group/login memberships, role attributes, database/schema/object ownership, and effective privileges across non-system schemas; privilege-escalation cases fail against disposable PostgreSQL. |
| Runtime `TEMP` allowed temporary-table shadowing of an application table. | **VERIFIED — remediated, subject to deployment setup** | Provisioning revokes `TEMP` from `PUBLIC` and runtime roles; preflight rejects effective `TEMP`; the runtime login cannot create a temporary shadow and resolves the intended application relation. |

No PostgreSQL repositories, payment execution, gateway integration, dual
writes, data migration, or cutover were added. SQLite remains the default and
authoritative backend.

## 1. Outbox acknowledgement fencing

### Root cause

The Phase 2.4 probe demonstrated that a row-level trigger could validate the
stored lease but could not know which generation a stale worker intended to
acknowledge when the SQL omitted that generation predicate. After reclaiming
generation 1 as generation 2 using the same owner name, an acknowledgement
without a generation condition updated one row.

### Changes

[`p241_0003_outbox_role_hardening.py`](../migrations/versions/p241_0003_outbox_role_hardening.py#L43)
adds `claim_payment_audit_outbox` and
[`acknowledge_payment_audit_outbox`](../migrations/versions/p241_0003_outbox_role_hardening.py#L137).
Both functions are `SECURITY DEFINER`, owned by the non-login schema owner,
use `search_path = pg_catalog`, and reference application objects with a
qualified schema name.

The claim function uses a bounded `FOR UPDATE SKIP LOCKED` selection and
atomically assigns the owner and expiry, increments the generation and attempt
count, and returns the claimed event including its generation. The
acknowledgement function updates only when event ID, owner, generation,
unpublished state, and an unexpired lease all match. A stale or invalid claim
returns `FALSE` without changing the row.

The migration revokes function execution from `PUBLIC`, then grants the
configured runtime group `EXECUTE` on these two functions only
([migration grants](../migrations/versions/p241_0003_outbox_role_hardening.py#L172)).
Runtime receives no direct outbox table DML. Existing rows and constraints are
preserved. Destructive downgrade is refused.

### Attack results

The actual runtime login was used. In
[`test_runtime_outbox_functions_enforce_generation_owner_and_expiry`](../tests/integration/test_postgres_migrations.py#L762):

- Correct generation 3, owner, event ID, and live lease acknowledged
  successfully.
- Wrong generation, wrong owner, nonexistent event ID, stale generation 1
  after generation 2 reused the same owner name, expired generation 2, and a
  repeated acknowledgement all returned `FALSE`.
- The repeated acknowledgement left the stored `published_at` unchanged.
- Direct runtime `UPDATE` of the outbox failed with SQLSTATE `42501`.

The earlier direct-owner trigger regression remains in
[`test_outbox_claim_generation_fences_stale_ack_and_payload_is_immutable`](../tests/integration/test_postgres_migrations.py#L584);
the function test establishes the runtime interface that addresses its stale
worker identity gap.

**Remaining limitation:** these controls restrict the configured runtime
roles. A trusted database owner, migration owner, or superuser can alter
ownership, grants, or functions and remains outside this protection boundary.
No publisher or audit-store interaction is implemented.

## 2. Runtime effective-privilege preflight

### Root cause

Prior preflight examined application-schema grants but did not reject
effective privileges elsewhere. The Phase 2.4 probe granted the runtime role
`CREATE` on `public` and `SELECT` on a `public` table; migration preflight
accepted both.

### Changes

[`_validate_runtime_permissions`](../migrations/env.py#L306) now discovers the
configured runtime group and its inheriting login principals, including
transitive role membership. It rejects unexpected memberships and prohibited
role attributes (`SUPERUSER`, `CREATEDB`, `CREATEROLE`, `REPLICATION`, and
`BYPASSRLS`), database ownership, unexpected database privileges, schema
ownership, effective schema privileges, relation/sequence ownership and
privileges, column-level privileges on every non-dropped column, and effective
function execution privileges across every non-system schema. It validates the
owner, fixed search path, and ACL of the two allowed runtime functions.
Failures identify the principal, object, and privilege without printing
connection credentials. The p23 preflight path is also explicitly validated
when applying a later revision.

The explicit allowlist is documented in
[`POSTGRESQL_ROLE_SETUP.md`](./POSTGRESQL_ROLE_SETUP.md#L78):

| Resource | Allowed to runtime group/login | Not allowed |
|---|---|---|
| Current database | `CONNECT` | `CREATE`, `TEMPORARY` |
| Configured application schema | `USAGE` | `CREATE` |
| Other non-system schemas | None | `USAGE`, `CREATE`, ownership |
| Tables and views | None | All table DML, `TRUNCATE`, `TRIGGER`, ownership |
| Columns | None | `SELECT`, `INSERT`, `UPDATE`, `REFERENCES` |
| Sequences | None | `USAGE`, `SELECT`, `UPDATE`, ownership |
| Functions | `EXECUTE` on the two named outbox functions only | All other execution grants and ownership |
| Roles | Runtime login inherits the designated no-login runtime group | Other memberships, migration/schema-owner membership, privileged attributes |

The runtime group gets no speculative repository DML grants. Any future
repository permissions remain provisional until separately designed and
tested. Database and `public` revocations are provisioning-administrator
actions, not Alembic DDL.

### Attack results

[`test_runtime_preflight_rejects_effective_privilege_escalation`](../tests/integration/test_postgres_migrations.py#L960)
and its parameterized cases directly grant privileges on `public`, database
`CREATE`/`TEMP`, membership in the migration owner and a temporary-capable
role, ownership of a protected table, and a `PUBLIC` TEMP grant. Preflight
rejects each unexpected effective privilege. Cases include a `PUBLIC` table
grant, testing inherited access rather than only direct runtime grants.

[`test_preflight_accepts_only_the_configured_runtime_allowlist`](../tests/integration/test_postgres_migrations.py#L1081)
confirms a correctly provisioned runtime login/group and the two function
grants are accepted. Role-attribute regressions are covered separately.

**Remaining limitation:** preflight establishes the checked state when
migrations run; it is not a continuous privilege monitor. Deployment
administrators must preserve the documented grants and rerun preflight after
privilege changes.

### Column-level ACL follow-up

The relation-level allowlist is not sufficient on its own: PostgreSQL permits
column ACLs that do not grant the corresponding relation-level privilege.
Preflight now calls `pg_catalog.has_column_privilege` for the configured
runtime group and application login across every non-system table-like
relation and each non-dropped column. It rejects effective `SELECT`, `INSERT`,
`UPDATE`, and `REFERENCES`; PostgreSQL's effective check includes PUBLIC and
role memberships. This is a migration-time check, not a continuous monitor.
It does not grant PostgreSQL runtime repository access.

The adversarial regression
[`test_preflight_rejects_effective_column_privileges`](../tests/integration/test_postgres_migrations.py)
establishes a successful migration/preflight baseline, separately grants
column `SELECT` to the application login, inherited runtime group, and PUBLIC,
and grants `UPDATE`, `INSERT`, and `REFERENCES` through the runtime group. Each
case verifies that the application login has no relation-level privilege but
does have the specific effective column privilege, asserts rejection naming
that column privilege, then revokes the grant and verifies preflight succeeds
again. The test evidence is limited to this migration/preflight behavior; it
does not establish application-level PostgreSQL persistence.

[`test_preflight_rejects_transitive_column_privilege_membership`](../tests/integration/test_postgres_migrations.py)
adds a transitive application-login → intermediate NOLOGIN role → runtime
group path. It confirms the login has column `SELECT` without relation-level
`SELECT`, then verifies preflight rejects the unexpected intermediate-role
membership before the column-privilege check. Cleanup revokes the column grant
and both memberships, drops only the test-created role, and reruns the valid
baseline. This covers the disallowed transitive path; it does not claim that
arbitrary transitive memberships are permitted.

### Validation evidence for the column-level ACL follow-up

Source inspection verifies the effective-column check and the focused test's
mutation/revocation sequence. The following execution results were observed:

| Scope | Command | Result |
|---|---|---|
| Column ACL regressions | `python -m pytest -o addopts= -q -ra --tb=short tests\integration\test_postgres_migrations.py -k effective_column_privileges` | 6 passed, exit 0 |
| PostgreSQL migration suite | `python -m pytest -o addopts= -q -ra --tb=short tests\integration\test_postgres_migrations.py` | 73 passed, exit 0; PostgreSQL 18.7 |
| SQLite payment/approval regressions | `python -m pytest -o addopts= -q -ra --tb=short tests\unit\test_payment_api.py tests\unit\test_payment_day8_limits.py tests\unit\test_payment_observability.py tests\unit\test_payment_policy.py tests\unit\test_payment_provider_modes.py tests\unit\test_payment_recovery.py tests\unit\test_payment_sandbox_gateway.py tests\unit\test_payment_sqlite.py tests\unit\test_approval_service.py tests\unit\test_issue_authorization.py tests\unit\test_persistence_contracts.py tests\integration\test_payment_api_integration.py tests\integration\test_day15_approval_execution.py` | 312 passed, 2 deprecation warnings, exit 0 |

The 73-test PostgreSQL result predates the transitive-membership regression
below; the full suite was not rerun after adding that test. The additional
focused run was:

| Scope | Command | Result |
|---|---|---|
| Transitive membership regression | `python -m pytest -o addopts= -q -ra --tb=short tests\integration\test_postgres_migrations.py -k transitive_column_privilege_membership` | 1 passed, 73 deselected, exit 0 |

Each PostgreSQL invocation used a separate cluster created by the test
fixture with its configured PostgreSQL binaries, started by that cluster's
`pg_ctl` on a fixture-selected loopback port, and addressed by a fixture-built
DSN. The focused runs' generated directories were not captured. During the
full suite, the owned cluster was observed under a fixture-owned temporary
directory. The external test DSN variables were set to an unusable
`127.0.0.1:1/agentsentinel` endpoint; the fixture still used its owned
cluster. After the full suite, the observed temporary directory was absent
and no PostgreSQL process referenced its data directory.

An additional attempt to collect all of `tests\unit` plus the two integration
files exited 2 before running tests because unrelated
`tests\unit\test_purchase_agent.py` could not import the missing `langgraph`
package. That collection failure is not counted as test evidence; the
explicitly scoped SQLite payment/approval suite above passed. The SQLite
regressions used temporary per-test paths and a temporary `APPROVAL_DB_PATH`;
the temporary shared-path database did not need creation and was cleaned up.

## 3. Temporary-table shadowing

### Root cause

The runtime login inherited PostgreSQL's database `TEMPORARY` privilege from
`PUBLIC`. Omitting `pg_temp` from `search_path` did not stop PostgreSQL from
resolving a same-named temporary relation ahead of the persistent application
table.

### Changes and attack results

[`POSTGRESQL_ROLE_SETUP.md`](./POSTGRESQL_ROLE_SETUP.md#L34) now revokes
database `TEMPORARY` from `PUBLIC` and runtime roles, revokes unneeded
`public` access, and configures the runtime login's search path as
`pg_catalog, agentsentinel`. The preflight checks effective TEMP privileges
from direct grants, `PUBLIC`, and role membership. The search path is defense
in depth, not the primary control.

[`test_runtime_login_cannot_create_temp_shadow_and_resolves_application_table`](../tests/integration/test_postgres_migrations.py#L895)
uses the application login, verifies its search path, confirms
`CREATE TEMP TABLE payment_events` fails with SQLSTATE `42501`, and compares
the OID resolved from the unqualified name with the schema-qualified
application table's OID. Preflight separately rejects TEMP inherited from
`PUBLIC` and through another role.

**Deployment requirement:** apply the documented database-level TEMP and
`public` revokes as a provisioning administrator before migration. Merely
omitting `pg_temp` from `search_path` is not sufficient. Database owners and
superusers remain trusted.

## Migration compatibility and schema contract

The new forward migration is based on `p23_0002`. Existing databases at that
revision are preflighted before upgrade; no prior migration file was rewritten.
`test_p23_database_upgrades_without_losing_existing_rows` applies `p23_0002`
first, records existing operation and outbox rows, upgrades to head, and
verifies both rows remain. Fresh migration and rerun coverage also pass.
`downgrade()` refuses to remove the function interface or schema data.

Function definitions are included in the catalog fingerprint for `p241_0003`.
The function snapshot is limited to ordinary functions and procedures because
PostgreSQL's `pg_get_functiondef` does not describe aggregate objects. Earlier
revisions retain their existing fingerprint format. This is catalog drift
detection, not semantic SQL equivalence or migration-source-file checksum
verification.

## Validation evidence

All PostgreSQL tests ran against a freshly initialized disposable cluster
(`initdb --auth=trust`) using PostgreSQL **18.7**. The final complete run used
a fixture-generated database name and loopback port; the fixture-owned
cluster directory was stopped and removed after the run. The test target was
not the existing `agentsentinel` database.

PostgreSQL command:

```powershell
python -m pytest -o addopts= -q -ra --tb=short tests\integration\test_postgres_migrations.py
```

Result: **51 passed in 93.82s (0:01:33)**; exit code **0**.

SQLite regression command:

```powershell
python -m pytest -o addopts= -q -ra --tb=short tests\unit\test_payment_sqlite.py tests\unit\test_payment_schema.py tests\unit\test_payment_sandbox_gateway.py tests\unit\test_payment_recovery.py tests\unit\test_payment_api.py tests\unit\test_payment_policy.py tests\unit\test_payment_observability.py tests\unit\test_payment_day8_limits.py tests\unit\test_approval_service.py tests\unit\test_paypal_sandbox.py tests\unit\test_sandbox_dashboard_integration.py tests\integration\test_payment_api_integration.py tests\integration\test_day15_approval_execution.py
```

Result: **328 passed, 2 warnings in 85.44s (0:01:25)**; exit code **0**.
The warnings are existing Starlette deprecations for `httpx` in
`TestClient` and `HTTP_422_UNPROCESSABLE_ENTITY`.

During validation, the p23-to-p241 test exposed a Python f-string escaping
error in the contract fingerprint regex; it was corrected by escaping the
quantifier braces. A full-suite run also exposed a stale test assertion
referencing an out-of-scope exception variable; the test now asserts the
initial claim update affected one row. Both issues were corrected before the
final complete run above.

## Final safety and repository state

- The existing `agentsentinel` database was not contacted, modified, reset, or
  migrated. No existing SQLite application data was accessed or changed; the
  SQLite tests used their normal isolated test fixtures.
- `p21_0001` was not modified. The historical Phase 2.4 review was not
  rewritten.
- No commit was created. HEAD remains
  `669025548dd7f9f6bd884f0c31040883088655a9`.
- Exact final `git status --short`:

  ```text
   M pyproject.toml
  ?? alembic.ini
  ?? docs/POSTGRESQL_PERSISTENCE_DESIGN.md
  ?? docs/POSTGRESQL_PHASE_2_4_1_REMEDIATION.md
  ?? docs/POSTGRESQL_PHASE_2_4_ADVERSARIAL_REVIEW.md
  ?? docs/POSTGRESQL_ROLE_SETUP.md
  ?? docs/POSTGRESQL_SCHEMA_PARITY_AUDIT.md
  ?? migrations/
  ?? tests/integration/test_postgres_migrations.py
  ```

- `git diff --stat`: `pyproject.toml | 5 +++++` (one tracked file, 5
  insertions). This tracked change and the Phase 2.3 untracked migration,
  test, and documentation files were present before this remediation; the
  new remediation report is also untracked. No files were staged or removed.
- `git diff --check` exited **0** with no whitespace errors in the tracked
  diff.

## Remaining boundaries

- Runtime repositories, audit publisher, audit repository, provider calls,
  payment execution, dual writes, SQLite-to-PostgreSQL data migration, and
  cutover are not implemented.
- Function/trigger protections do not defend against the trusted database
  owner, migration owner, or superuser.
- TEMP and `public` ACL setup must be performed by a provisioning
  administrator. Future PostgreSQL repository permissions require a separate
  reviewed design and actual-runtime-login tests.

## Independent-audit follow-up (2026-12-01)

The independent Phase 2.4.1 audit identified two issues and a coverage gap:

1. The test fixture accepted any database with a matching name prefix and
   changed database-wide ACLs without restoring them.
2. A standalone Alembic CLI upgrade closed its connection before persisting
   the schema-contract bootstrap update, leaving the contract uninitialized
   and causing the next CLI preflight to fail closed.
3. There were no focused regressions proving that revoking the runtime
   acknowledgement grant or replacing its same-signature body is detected.

The fixture now requires an administrator DSN to `postgres` on a fresh
cluster whose data directory is under the system temporary directory and
which contains no other non-system databases or roles. It creates a unique
`agentsentinel_phase23_<uuid>` database from `template0` for the test session
and drops it at teardown. Database-wide ACL changes are confined to this
fixture-created database. The test verifies the guard rejects a cluster
outside the temporary directory and rejects existing databases/roles.

Post-upgrade validation now commits the schema-contract bootstrap update
before the CLI connection closes. The CLI regression uses the separate
migration login, checks the initialized contract, and runs `upgrade head`
again. Added regressions revoke the acknowledgement function's runtime grant
and replace its body without changing the signature; preflight rejects both.

Final post-audit validation:

- PostgreSQL 18.7: **56 passed in 46.74s**, exit code **0**, using a newly
  initialized cluster under a fixture-owned temporary directory.
  The fixture-created database was dropped at teardown.
- Relevant SQLite regressions: **328 passed, 2 existing warnings**, exit
  code **0**. No SQLite application data was accessed or changed.
- Pylance syntax checks reported no syntax errors in `migrations/env.py` or
  `tests/integration/test_postgres_migrations.py`.
- No existing `agentsentinel` database was contacted. No commit was created;
  Phase 3 was not started.

## Fixture and function-drift hardening (2026-12-01)

The final fixture hardening removes caller-supplied DSNs as a source of
PostgreSQL targets. Each PostgreSQL migration-test session locates PostgreSQL
binaries, initializes a fresh cluster in a unique system-temporary directory,
starts that cluster on a dynamically selected port bound to `127.0.0.1`, and
constructs its own connection URL. It verifies the connected server's data
directory against the fixture-owned path. Caller-provided PostgreSQL DSN
environment variables do not select or replace the test target.

Database cleanup state is set only after `CREATE DATABASE` succeeds. Failure
regressions cover initialization failure, startup failure before a server is
running, startup failure after a server has started, and database-creation
failure against a pre-existing test-owned database. Cleanup stops and removes
only the temporary cluster created by the fixture and drops only a database
whose creation succeeded.

For both outbox claim and acknowledgement functions, metadata mutation tests
first establish a successful migration/preflight baseline, then change the
owner, remove `SECURITY DEFINER`, or weaken the fixed `search_path`, and assert
that preflight rejects the mutated contract.

Final validation used PostgreSQL 18.7 from the configured PostgreSQL binaries:

- Focused fixture, cleanup, and function-metadata tests: **23 passed,
  44 deselected**, exit code **0**.
- Full PostgreSQL migration suite: **67 passed**, exit code **0**, on the
  fixture-owned cluster under a temporary directory. The fixture binds only
  to loopback and selects an available port at runtime.
- SQLite regression command:
  `python -m pytest -o addopts= -q -ra --tb=short tests\unit\test_payment_sqlite.py tests\unit\test_payment_schema.py tests\unit\test_payment_sandbox_gateway.py tests\unit\test_payment_recovery.py tests\unit\test_payment_api.py tests\unit\test_payment_policy.py tests\unit\test_payment_observability.py tests\unit\test_payment_day8_limits.py tests\unit\test_approval_service.py tests\unit\test_paypal_sandbox.py tests\unit\test_sandbox_dashboard_integration.py tests\integration\test_payment_api_integration.py tests\integration\test_day15_approval_execution.py`
  completed with **328 passed, 2 existing warnings**, exit code **0**.
- The two PostgreSQL DSN environment overrides were set to an unusable
  loopback port during both PostgreSQL runs; the fixture still used its own
  cluster. The temporary clusters were stopped and removed. No existing
  `agentsentinel` database or SQLite application data was accessed or changed.

These are migration and security-preflight tests only. PostgreSQL runtime
repositories, audit append/publisher APIs, payment execution, data migration,
dual writes, and production cutover remain unimplemented; Phase 3 is not
authorized by these results.

## Phase 2.4.1 Closure — Migration Baseline Decision

**Decision date:** 2026-12-01

**Selected policy:** A — retain the current `p21_0001` as the intended initial
baseline.

### Operator confirmation and migration history

The operator confirms that they have never manually run `alembic upgrade head`
or an equivalent migration command against any persistent AgentSentinel
database. They have only supplied prompts to the coding agent and followed its
instructions. PostgreSQL migration tests used disposable, fixture-owned
clusters. The persistent `agentsentinel` database was created for future
application use and must remain untouched.

Based on that confirmation, treat the earlier `p21_0001` checkpoint snapshot
as superseded before deployment. Retain the current migration chain:

```text
p21_0001 → p23_0002 → p241_0003
```

The current `p21_0001` is the intended initial baseline and must be frozen by a
future reviewed Git commit before any deployment. Subsequent schema changes
must use new forward-only migrations. This records the operator's deployment
history; it does not claim that the current chain has been applied to any
persistent database.

The earlier `2b70e76` and later `f2812e6` `p21_0001` versions, and the later
`3e22a6b` and `12d3c45` migration snapshots, are available in local agent
checkpoint refs for source comparison. Read-only Git object comparison
confirmed that the current files match the later snapshots: `p21_0001` matches
`f2812e6`, `p23_0002` matches `3e22a6b`, and `p241_0003` matches `12d3c45`.
The earlier `2b70e76` `p21_0001` snapshot differs substantively (121 insertions
and 4 deletions in the comparison). These agent checkpoint refs are Git commit
snapshots, but they are not commits on the current `main` branch. At the time
of this decision, `git ls-files migrations` returned no tracked migration
files; checkpoint snapshots establish source history, not database
application history.

This decision does not claim an exhaustive inventory of every possible
untracked or local database copy. The historical status of any such
untracked database that was not inventoried remains unknown.

### Reported prior-task verification

The following results were reported by the prior verification task and were
not rerun or independently reproduced for this closure decision:

- PostgreSQL 18.7 migration suite: **77 passed, exit 0**, against a
  fixture-owned disposable cluster with a generated database name, a
  fixture-selected loopback port, and a fixture-owned temporary directory.
  The external `AGENTSENTINEL_TEST_DATABASE_URL` and
  `AGENTSENTINEL_POSTGRES_DSN` overrides pointed to the deliberately unusable
  `127.0.0.1:1` endpoint and did not select the test target. The server-reported
  data directory was under the fixture directory; shutdown and temporary
  directory cleanup were confirmed.
- Scoped SQLite payment/approval regression suite: **312 passed, exit 0**, with
  **two deprecation warnings**. This is the scoped suite recorded earlier in
  this document; it is distinct from other historical SQLite suite scopes and
  counts below.

These are additional reported results, not replacements for earlier historical
reports or evidence that any persistent database was migrated.

### Closure boundary

Phase 3 remains blocked until the baseline and remaining security and recovery
requirements are formally reviewed. No persistent database migration,
PostgreSQL runtime repository, audit append API, or outbox publisher is claimed
by this decision.
