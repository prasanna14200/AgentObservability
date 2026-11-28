# Week 1 Repository Audit

**Audit date:** 2026-11-28
**Scope:** read-only repository audit plus local test and configuration verification
**Implementation status:** no source code or product behavior was changed

## A. Existing Architecture

AgentSentinel is currently a local, payment-focused prototype with two related but distinct surfaces:

1. **Offline agent telemetry and detection** - synthetic trace schemas, preprocessing, contextual features, rules, Isolation Forest, and evaluation.
2. **Trusted payment gateway** - exact-bound `PaymentIntent`, authenticated application scope, deterministic policy, SQLite operation/authorization state, approval queue, kill switch, audit chain, fake and explicit Sandbox adapters, and reconciliation.

The payment workflow is:

```text
Agent proposal
  -> PaymentIntent validation
  -> trusted application constructs AuthenticatedScope
  -> TrustedGatewayEntryPoint
  -> operation reservation and conflict/idempotency checks
  -> deterministic policy and trusted authorization lookup
  -> BLOCK / REVIEW / ALLOW
  -> REVIEW creates a durable approval request
  -> human approval creates an exact-bound authorization
  -> gateway rechecks policy, scope, lifecycle, provider mode, and kill switch
  -> authorization is atomically consumed
  -> dispatch marker is durably recorded
  -> mock or explicit Sandbox adapter is invoked
  -> sanitized result is reconciled or marked uncertain
  -> operation state and audit events are persisted
```

The repository does **not** currently have a general external `/v1/payments/*` integration API. It has a localhost approval/dashboard FastAPI app, dashboard JSON routes, a public fixed-scenario evaluator, and approval/audit JSON routes.

## B. Verified Implementation Inventory

### Implementation Matrix

| Feature | Existing implementation | Verified files | Tests | Classification | Missing work |
|---|---|---|---|---|---|
| Payment proposal schema | Frozen Pydantic proposal and authorization contracts; extra fields forbidden | `src/agentsentinel/schema/payment.py` | `tests/unit/test_payment_schema.py` | IMPLEMENTED AND VERIFIED | General external API mapping and public request DTOs |
| Trusted application context | `AuthenticatedScope` is separate from agent proposal | `src/agentsentinel/payment_policy.py`, `src/agentsentinel/purchase_gateway_bridge.py` | `test_payment_policy.py`, `test_purchase_agent.py` | IMPLEMENTED AND VERIFIED | Production identity/session-to-scope provider |
| Deterministic payment policy | Merchant, amount, currency, action, scope, authorization, expiry, kill switch and approval checks | `src/agentsentinel/payment_policy.py` | `tests/unit/test_payment_policy.py` | IMPLEMENTED AND VERIFIED | Refund/cancel policy and broader operation inventory |
| Trusted gateway | Pre-execution proposal routing, reservation, policy, claim, dispatch marker, uncertain outcome handling | `src/agentsentinel/payment_gateway.py` | `tests/unit/test_payment_gateway.py`, `tests/unit/test_payment_recovery.py` | IMPLEMENTED AND VERIFIED | General HTTP-facing service boundary |
| SQLite operation state | Durable operations, authorizations, events, attempts, budgets and idempotency keys | `src/agentsentinel/payment_sqlite.py` | `tests/unit/test_payment_sqlite.py` | IMPLEMENTED AND VERIFIED | Production PostgreSQL, backup/restore, distributed coordination |
| Database-enforced idempotency | Operation fingerprint and stable idempotency association | `src/agentsentinel/payment_sqlite.py`, `src/agentsentinel/paypal_sandbox.py` | `test_payment_sqlite.py`, `test_payment_sandbox_gateway.py` | IMPLEMENTED AND VERIFIED | Public idempotency-key API contract and cross-service semantics |
| Human approval | Durable approval lifecycle, exact fingerprint, expiry, atomic authorization issuance | `src/agentsentinel/approval_service.py` | `tests/unit/test_approval_service.py`, `tests/integration/test_day15_approval_execution.py` | IMPLEMENTED AND VERIFIED | External identity provider, approval notification/recovery workflow |
| Kill switch | Persisted switch blocks new admissions and dispatch | `src/agentsentinel/approval_service.py`, `src/agentsentinel/payment_gateway.py` | approval, gateway and reliability tests | IMPLEMENTED AND VERIFIED | Operational incident procedures and independently administered state |
| In-flight payment handling | Dispatch marker and uncertain result handling; no blind retry | `src/agentsentinel/payment_sqlite.py`, `src/agentsentinel/payment_gateway.py` | `tests/unit/test_payment_recovery.py` | IMPLEMENTED AND VERIFIED | Real provider truth verification and incident tooling |
| Mock provider adapter | Fake at-most-one execution and cached repeat result | `src/agentsentinel/payment_gateway.py` | gateway and attack-suite tests | IMPLEMENTED AND VERIFIED | A real hosted customer-safe provider integration |
| PayPal Sandbox REST adapter | OAuth, create order, capture order and read-only lookup implementation | `src/agentsentinel/paypal_sandbox.py`, `src/agentsentinel/payment_sandbox_adapter.py` | `tests/unit/test_paypal_sandbox.py`, `tests/unit/test_payment_sandbox_gateway.py` | PARTIALLY IMPLEMENTED | Broad reconciliation evidence and automatic hosted execution |
| PayPal LIVE mode | Recognized and always disabled | `src/agentsentinel/payment_provider.py`, `src/agentsentinel/paypal_live.py` | `tests/unit/test_payment_provider_modes.py`, `test_paypal_live_offline.py` | IMPLEMENTED AND VERIFIED AS DISABLED | Any actual LIVE payment capability is intentionally out of scope |
| Refund support | Only create/capture actions are admitted by the payment schema and policy | `src/agentsentinel/schema/payment.py`, `src/agentsentinel/payment_policy.py` | Invalid refund cases in schema/policy tests | NOT IMPLEMENTED | Refund intent, authorization, policy, provider path and reconciliation |
| Cancellation support | No order-cancellation payment action or workflow | repository search and source inventory | no dedicated implementation tests | NOT IMPLEMENTED | Cancellation contract and provider reconciliation |
| Approval FastAPI routes | JSON bearer routes and dashboard/browser routes | `src/agentsentinel/approval_service.py`, `src/agentsentinel/dashboard.py` | `test_approval_service.py`, `test_dashboard.py` | IMPLEMENTED AND VERIFIED | `/v1/payments/*` general integration contract |
| Public proposal API | No route accepting external purchase proposals | no implementation route found | no proposal API integration tests | NOT IMPLEMENTED | `POST /v1/payments/propose` and status/audit API |
| Payment status API | Dashboard and approval data exist, but no public operation status contract | `src/agentsentinel/dashboard.py`, `approval_service.py` | dashboard tests | PARTIALLY IMPLEMENTED | `GET /v1/payments/{operation_id}` |
| Audit API | `/audit` returns approval store events with bearer auth | `src/agentsentinel/approval_service.py` | `test_approval_service.py` | PARTIALLY IMPLEMENTED | Filterable versioned audit contract and tamper verification API |
| Health/readiness | `/health` and `/ready` exist; `/ready` checks approver secret and persisted kill-switch state | `src/agentsentinel/approval_service.py` | `test_approval_service.py` | IMPLEMENTED AND VERIFIED AS LOCAL PROTOTYPE | Telemetry, database and provider dependency readiness semantics |
| Dashboard/API separation | Dashboard presentation routes are separate router; approval API is in app module | `src/agentsentinel/dashboard.py`, `src/agentsentinel/approval_service.py` | dashboard separation tests | NEEDS REFACTORING | Move general `/v1` API to a separate module and keep presentation isolated |
| Authentication | Shared approver secret, signed browser session, optional viewer secret, CSRF checks | `run.py`, `approval_service.py`, `dashboard.py` | authentication/CSRF tests | PARTIALLY IMPLEMENTED | Production identity provider, role model and credential rotation |
| Trace redaction | Trace and payment telemetry allowlists/redaction | `src/agentsentinel/schema/redaction.py`, `src/agentsentinel/observability/collector.py` | trace and payment observability tests | IMPLEMENTED AND VERIFIED | Central production log/redaction policy audit |
| Audit-chain implementation | SQLite hash chain and local checkpoint verification | `src/agentsentinel/observability/payment_audit.py` | audit and dashboard tests | PARTIALLY IMPLEMENTED | External anchor, key rotation and independent verification |
| Rules and Isolation Forest | Offline rules and Isolation Forest, synthetic-only evaluation | `src/agentsentinel/detectors/rules.py`, `src/agentsentinel/detectors/isoforest.py`, `detectors/payment.py` | detector and ML split tests | IMPLEMENTED BUT GATE C FAILED | Production-quality calibration and a valid comparison |
| LangGraph integration | Scripted and optional local Ollama purchase-agent prototype | `src/agentsentinel/purchase_agent/graph.py`, `ollama_client.py` | `tests/unit/test_purchase_agent.py` | PARTIALLY IMPLEMENTED | General framework integration and hosted model boundary |
| MCP integration | Discovery/spike only | `docs/paypal_hackathon/03_mcp_feasibility.md`, scripts | discovery tests | DOCUMENTED BUT NOT IMPLEMENTED | Governed MCP tool execution |
| PostgreSQL | Migration plan only | `docs/POSTGRESQL_MIGRATION_PLAN.md` | Docker/Compose syntax only | DOCUMENTED BUT NOT IMPLEMENTED | Migration, persistence adapter and backup/restore |
| Docker | Pinned local container and loopback Compose profile | `Dockerfile`, `compose.yaml`, `render.yaml` | Compose config verified; image/runtime not verified | PARTIALLY IMPLEMENTED | Production build/security/runtime proof |
| MLflow | No implementation or registry configuration found | repository search | none | NOT IMPLEMENTED | Model registry and experiment lifecycle |
| Redis/Kafka/Prometheus/Grafana | No implementation found; not required by current architecture | repository and configuration search | none | NOT IMPLEMENTED | Only add with demonstrated need |

## C. Current Test Results

The current checkout was tested in a fresh `.audit-venv` using Python 3.12.12.

- **Offline evaluation:** ran successfully; 496 train traces, 124 test traces, 351 test events.
- **Isolation Forest:** PR-AUC 0.6933, FPR 58.0% on the current output.
- **Rules:** PR-AUC 0.4632, FPR 0.0%, recall 28.1%.
- **Registered Gate C:** not passed. The learned detector is unsuitable for autonomous payment authorization.
- **Full pytest:** 574 passed, 1 failed, 1 skipped.
- **Failure:** `tests/unit/test_payment_sqlite.py::test_database_lock_and_missing_database_fail_closed` reproducibly fails only while deleting its SQLite temp file on Windows (`WinError 32`, file is still in use). The preceding gateway fail-closed assertions passed.
- **Offline attack suite:** 22/22 passed, zero PayPal calls.
- **Compileall:** passed.
- **Docker Compose syntax:** `docker compose config --quiet` passed.
- **Secret scan:** exit 1 with candidates. Synthetic and test credential assignments and files in the temporary `.audit-venv` produced candidates. It also reported the known test module, so the result is not a clean security certificate.
- **Current worktree:** clean after restoring only audit-generated tracked evaluation data. A local `.audit-venv` remains ignored by Git.

These numbers are current audit observations, not historical claims.

## D. Missing Capabilities

1. General-purpose versioned external REST payment API.
2. Authenticated payment proposal submission and operation status endpoints.
3. Public idempotency key contract and normalized API error schema.
4. Service-owned principal/scope authentication from a real identity context.
5. Refund and cancellation workflows.
6. Provider reconciliation API and operational status model.
7. PostgreSQL payment/audit persistence and migration tooling.
8. Production secret management and approver identity.
9. Shared rate limiting and hostile-public-service protections.
10. Independent audit checkpoint or external immutable trust anchor.
11. Production process/OS isolation between agent code and payment credentials.
12. Production backup/restore and disaster-recovery evidence.
13. Delivered OpenAPI contract for a general integration API.

## E. Security and Reliability Gaps

- The general dashboard/approval app is prototype authentication backed by shared secrets, not a production identity provider.
- The dashboard and approval API listen only locally by default, and public hosted mode exposes only the mock evaluator.
- SQLite is a local durable store, not a distributed or production payment datastore.
- The hash chain is locally anchored; an attacker able to modify database and checkpoint together is out of scope of the stated protection.
- Real provider exactly-once execution is not implemented or claimed.
- A timeout remains uncertain and can require reconciliation, not automatic retry.
- The kill switch cannot cancel an operation already admitted or sent.
- ML detections are advisory and the current Isolation Forest does not meet Gate C.
- No shared authentication throttling or deployment-level resource rate limit is implemented.
- Arbitrary Python in the same process is not sandboxed from gateway internals.
- The `.audit-venv` secret-scan candidates show that the scanner must include and exclude environments explicitly; it is not a proof of no secrets.
- The failing Windows SQLite cleanup test is a test/platform issue and should be corrected before relying on a green suite.

## F. Exact Files That Need Modification

The first implementation task should likely touch only:

- `src/agentsentinel/approval_service.py` - add a separate `/v1` API router and app-level structured errors.
- `src/agentsentinel/payment_gateway.py` - reuse the existing trusted gateway entry point; do not bypass it.
- `src/agentsentinel/schema/payment.py` - reuse `PaymentIntent`, `Money`, and exact-bound authorization models.
- `src/agentsentinel/purchase_gateway_bridge.py` - or a small new service adapter - translate an external proposal to a trusted `PaymentIntent` and authenticated scope.
- `src/agentsentinel/payment_provider.py` - keep mock/Sandbox mode selection explicit.
- `tests/unit/test_payment_api.py` - new proposal/status/authorization contract tests.
- `tests/integration/test_payment_api.py` - end-to-end BLOCK/REVIEW/ALLOW/idempotency tests.
- `docs/API_CONTRACT_V1.md` - versioned contract deliverable.
- `docs/PRODUCT_REQUIREMENTS_V1.md` - target-customer and workflow deliverable.
- `docs/WEEK1_REPOSITORY_AUDIT.md` - this file.
- `README.md` - integration and known-limitations update after implementation.

## G. Week 1 Task Breakdown and Dependencies

1. **Repository audit** - complete; no implementation dependency.
2. **Product requirements** - depends on audit; no code yet.
3. **API contract** - depends on product requirements and a review of existing schemas/routes.
4. **Fix or classify Windows SQLite cleanup test** - independent quick hardening task.
5. **API foundation** - depends on approved contract and authenticated principal/scope design.
6. **Proposal endpoint** - depends on API foundation and gateway reuse.
7. **Operation status endpoint** - depends on proposal endpoint and SQLite operation DTO.
8. **Approval/audit list endpoints** - depends on authentication and route separation.
9. **Integration tests** - after endpoints, cover validation, duplicate, BLOCK, REVIEW, ALLOW and failure cases.
10. **Security review and documentation** - after implementation; verify no direct adapter or authorization path was exposed.

## H. Risks and Decisions Requiring Approval

1. Authentication model for B2B API customers: bearer API service credentials and an external identity provider are both a security and architecture decision.
2. Scope model: whether scope is represented as one tenant customer, merchant account, principal and operation policy bundle.
3. Public API idempotency header/key semantics.
4. Whether SQLite remains the store for the first integration foundation or PostgreSQL becomes a Week 1 prerequisite.
5. Whether approval endpoints accept a separate operator credential from proposal API credentials.
6. Whether refund support is introduced later, because it is not safe to imply it exists today.
7. Whether the Windows SQLite test should be repaired before API work or as a separate hardening prerequisite.

## I. Estimated Development Effort

- Product requirements and API contract: 1-2 working days.
- Route/schema foundation and structured errors: 1-2 working days.
- Trusted proposal/status integration: 2-3 working days.
- Approval/audit API hardening and tests: 1-2 working days.
- Security review and documentation: 1-2 working days.

These estimates assume reuse of existing gateway, approval and SQLite components and no production identity or PostgreSQL migration in the first foundation.

## J. Recommended First Coding Task

The safest first coding task is to create a dedicated payment proposal API adapter that submits a Pydantic `PaymentIntent` through `TrustedGatewayEntryPoint` and exposes only a versioned, structured proposal response. It must:

- Use a separate FastAPI router from dashboard presentation routes.
- Derive `AuthenticatedScope` only from a trusted application/API credential boundary, never from untrusted proposal fields.
- Reuse `PaymentGateway`, `PaymentPolicy`, `SQLitePaymentStore`, approval and kill-switch components.
- Add request validation and normalized 400/401/403/409/503 responses.
- Return operation ID, status, reason codes, and approval ID only; never tokens or provider payloads.
- Preserve duplicate/fingerprint behavior and the existing at-most-one dispatch guarantee.
- Add integration tests for valid, malformed, unauthorized, BLOCK, REVIEW, ALLOW, duplicate and gateway-failure cases.

A separate prerequisite or paired task should fix the Windows SQLite temp-file cleanup test before CI is called fully green.

## Proposed Change Format for Future Tasks

For each implementation change:

- **File path**
- **Current behavior**
- **Required behavior**
- **Reason**
- **Acceptance criteria**
- **Test cases**
