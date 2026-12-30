# Phase 2, Milestone 6 — AI Gateway & Controlled Business Tools

**Status:** Planned — implementation not started  
**Prerequisite:** Milestone 5 implementation complete; full knowledge corpus population is a separate operational activity.  
**Execution:** Seven sequential implementation units, each following `/implementation-task`.

## 1. Goal and scope

Establish the controlled backend boundary through which AI-assisted investigations access authoritative business capabilities. Implement the AI Gateway, controlled Tool Layer and deterministic Exact Entity Retrieval. The milestone must support native LLM tool calling without giving the model direct access to databases or unrestricted platform operations.

Authoritative references: `AGENTS.md`, `specs.md`, `docs/Implementation_Plan.md` (Milestone 6), `docs/07_AI_Architecture.md` (sections 3–5), `docs/10_Backend_Design.md`, `docs/08_API_Design.md`, `docs/09_Technology_Decisions.md`, and `docs/11_Database_Design.md`. Inspect the current repository before implementation; existing services and approved specifications take precedence over illustrative names in this plan. Raise genuine conflicts for approval.

### Out of scope

- Semantic/vector search, hybrid retrieval and fuzzy entity matching (Milestone 7 or later).
- LangGraph investigation orchestration, multi-step reasoning, full evidence synthesis, persistent investigation history and final investigation APIs/UI unless separately required by the approved milestone scope.
- Write-capable business tools, arbitrary SQL/code execution, external web access and new infrastructure.
- Reworking the Milestone 5 knowledge pipeline or requiring full historical corpus population.

## 2. Architecture and approved decisions

```text
Future Investigation Engine (LangGraph)
                |
                v
AI Gateway (trusted context, policies, model interaction)
       |                         |
       v                         v
LLM Provider              Controlled Tool Executor
Groq + Redis RPM/TPM      Registry + typed contracts
                                 |
                         Exact Entity Resolver (when needed)
                                 |
                         Existing Business Services
                                 |
                         DAL / PostgreSQL
```

### 2.1 AI Gateway

- Modular component within the existing FastAPI backend; not a separate microservice.
- Centralize investigation-related model communication, context construction, authorization, masking, guardrails, tool execution coordination and response validation.
- Keep the Gateway provider-independent and LangGraph-independent. The future investigation engine owns planning and reasoning; the Gateway enforces policy and executes approved interactions.
- Extend existing LLM abstractions for native tool definitions, structured tool calls and correlated tool responses. Preserve existing summarization contracts, fake providers, transient retries and shared Redis RPM/TPM budgeting. Account for tool schemas and messages in token estimates.
- Milestone 5 background summarization remains independent of the investigation Gateway, sharing only lower-level provider infrastructure.

### 2.2 Authorization and privacy

- Construct trusted investigation context from the existing authenticated principal and server-side permissions: user identity, role, authorized merchant scope and investigation/correlation ID. Do not accept authorization scope from model-generated arguments.
- Reuse existing authentication and access-control dependencies and service policies. Internal access remains permission-dependent; merchant users are restricted to their authorized merchant scope.
- Enforce authorization before every tool execution and entity lookup; apply tenant constraints during data access. Canonical IDs do not confer authorization. Unauthorized and nonexistent entity lookups must not reveal cross-tenant existence.
- Explicit AI-safe output schemas are the primary minimization boundary. Centralized masking and sensitive-data checks provide defense in depth. Exclude shopper names, emails, phone numbers, addresses, payment details and unnecessary identifiers by default; never expose secrets or credentials.
- Apply minimization to user/model messages, tool results, errors, evidence metadata and logs. Sensitive lookup identifiers may be resolved internally but should not be unnecessarily transmitted to the model.

### 2.3 Guardrails

- Use lightweight deterministic policy checks, Pydantic validation and investigation-specific grounding instructions; no additional guardrail framework initially.
- Treat user input, retrieved content and model-generated tool arguments as untrusted. Separate trusted system instructions from untrusted data. Prompt instructions alone are not a security boundary.
- Expose only explicitly registered, authorized, read-only tools. No arbitrary SQL, code execution, unrestricted database access or business mutations.
- Validate response structure, sensitive-data leakage and evidence references against actual authorized tool results. Instruct the model to acknowledge insufficient evidence; do not claim deterministic validation proves factual correctness.
- Define configurable input/output token, tool-call, LLM-call and execution-time budgets. Enforce applicable per-call limits now; investigation-wide loop budgets are integrated with future orchestration.

### 2.4 Controlled Tool Layer

- Centralized registry: unique name, description, typed input/output schemas, permissions, execution handler and model-compatible definition.
- Async execution with bounded concurrency, independent short-lived database sessions, validated pagination/filter limits and sanitized per-tool errors. No database session held during external LLM calls.
- Tools delegate to existing Business Services, not internal HTTP calls or direct DAL access that bypasses business policies. Do not duplicate calculations.
- Execution order: resolve registered tool → validate arguments → authorize trusted context and entity scope → execute service → validate/minimize output → return structured result.
- Common result envelope: `tool_call_id`, `tool_name`, `status`, typed `data`, application-generated `source_references`, `execution_time_ms`, sanitized `error`. Exact schema names may follow repository conventions. Capture metadata suitable for later investigation persistence; do not build that persistence now.
- Design canonical entity-ID and resolution contracts before implementing business tools.

### 2.5 Exact Entity Retrieval

- PostgreSQL-backed deterministic resolution through authorized Business Services and DAL methods. No Qdrant/OpenSearch dependency for exact retrieval.
- Support exact UUIDs, authoritative business identifiers and normalized case-insensitive exact names where appropriate. Validate identifiers against actual schema and uniqueness rules.
- Business tools primarily accept canonical IDs. A reusable resolver maps business identifiers to those IDs and returns bounded, AI-safe candidates when ambiguous.
- Single authorized match: resolve; multiple authorized matches: report ambiguity; no authorized match: not found. Never arbitrarily choose a candidate or disclose unauthorized matches.

## 3. Proposed business tool inventory

The following 18 tools are a proposed inventory, not a commitment to invent missing services. Audit actual service contracts, permissions, source references, filters and output granularity before implementing Units 6.5–6.6. Expose only capabilities needed for MVP investigations; document any necessary consolidation or omissions.

| Domain | Proposed tools | Unit |
|---|---|---|
| Merchant intelligence | `get_merchant_profile`, `get_merchant_health`, `get_merchant_journey` | 6.5 |
| Shopper intelligence | `get_shopper_profile`, `get_shopper_journeys`, `get_shopper_segments` | 6.5 |
| Analytics | `get_merchant_metrics`, `get_platform_metrics`, `get_feature_metrics` | 6.6 |
| Campaign intelligence | `get_campaign_summary`, `get_campaign_analytics`, `get_campaign_attribution`, `get_campaign_audience` | 6.6 |
| Commerce and segmentation | `get_order_details`, `get_shopper_orders`, `get_product_details`, `get_segment_summary`, `get_segment_members` | 6.6 |

Use focused business-oriented tools rather than generic database queries. Support relevant date ranges, entity IDs, metric filters, sorting and bounded pagination. Return deterministic aggregates rather than raw datasets for the LLM to calculate. Platform metrics are internal-only subject to permissions; merchant-specific capabilities enforce tenant scope regardless of tool visibility.

### Candidate entity identifiers

| Entity | Candidate identifiers (subject to schema validation) |
|---|---|
| Merchant | UUID, store name, store domain |
| Shopper | UUID, email (secure internal resolution) |
| Campaign | UUID, campaign name |
| Product | UUID, product name |
| Product variant | UUID, SKU |
| Order | UUID, order number |
| Journey | Journey UUID |
| Segment | UUID, segment name |

## 4. Implementation units

### 6.1 — AI Gateway Foundation & Native LLM Tool Calling

**Status:** Not started

- Inspect existing provider contracts, Groq implementation, fake provider and Redis limiter.
- Define Gateway interfaces and request/response/error contracts; establish the provider-independent model interaction boundary.
- Extend native tool calling support, including tool definitions, assistant tool-call messages, correlated tool-result messages and model responses. Validate malformed responses and preserve provider provenance where applicable.
- Preserve summarization behavior and provider retry/rate-limit semantics; support dependency injection.

**Verification:** Fake-provider contract tests, mocked HTTP serialization/parsing, tool-call correlation, malformed response handling, token budgeting and existing summarization regressions. Small real-provider native tool-call probe when credentials are available.

**Outcome:** Reusable Gateway model interaction foundation; no unrestricted tool execution or investigation loop.

### 6.2 — Investigation Context, Authorization & Data Minimization

**Status:** Not started

- Define trusted investigation context and integrate existing principal/permission contracts.
- Establish reusable role and merchant-scope authorization policies and context assembly.
- Define AI-safe data boundaries and centralized masking; ensure model arguments cannot override authorization.

**Verification:** Internal/merchant permission cases, forged scope rejection, cross-tenant access denial, sensitive-field exclusion and sanitized errors/logs.

**Outcome:** Trusted context and privacy policies available to Gateway and future tool executor.

### 6.3 — AI Guardrails & Response Validation

**Status:** Not started

- Implement investigation-specific grounding instructions and deterministic input/output validation.
- Define approved capability boundaries and configurable execution-budget contracts; enforce applicable per-call limits.
- Establish structured response and evidence-reference validation against application-provided evidence.

**Verification:** Malformed/oversized inputs, untrusted content, unsupported tool requests, sensitive output, fabricated evidence references, timeouts and budget violations. Do not claim prompt-injection immunity.

**Outcome:** Reusable policy boundary; full reasoning and investigation-wide orchestration remain deferred.

### 6.4 — Controlled Tool Registry & Execution Framework

**Status:** Not started

- Implement registry, typed tool definitions, model-compatible schema generation and validated dispatch.
- Enforce trusted authorization, read-only execution, bounded concurrency, session isolation, output minimization and structured result/error envelopes.
- Define canonical entity-ID and resolver interfaces for subsequent tools; defer full resolver implementation to 6.7.

**Verification:** Duplicate/unknown tools, malformed arguments, permission denial before service invocation, output validation, independent failures, timeouts, source-reference integrity and parallel execution bounds.

**Outcome:** Extensible framework tested with controlled test tools; adding business tools does not require Gateway changes.

### 6.5 — Merchant & Shopper Intelligence Tools

**Status:** Not started

- Audit and finalize the proposed merchant/shopper tool inventory against existing Business Services.
- Implement typed read-only adapters for profiles, health, journeys and shopper segment information where supported.
- Apply entity ownership, bounded results, privacy policies and application-generated evidence references.

**Verification:** PostgreSQL-backed output equivalence with services, authorized/unauthorized entity IDs, empty results, pagination and PII exclusion.

**Outcome:** Controlled access to authoritative merchant and shopper intelligence.

### 6.6 — Analytics, Campaign, Segment & Commerce Tools

**Status:** Not started

- Audit and finalize remaining tool inventory and supported analytical parameters.
- Implement adapters for business/feature metrics, campaign performance/attribution/audience, segment information and commerce retrieval where supported.
- Preserve existing metric definitions, time semantics, aggregation and role/tenant restrictions.

**Verification:** Service equivalence, date/filter validation, bounded results, platform-only permission checks, cross-tenant denial and evidence lineage.

**Outcome:** Controlled access to deterministic analytical and transactional information.

### 6.7 — Exact Entity Retrieval & Milestone Hardening

**Status:** Not started

- Implement deterministic resolver using the contracts from 6.4; integrate with controlled tools without bypassing authorization.
- Validate supported identifiers, ambiguity handling, normalization and bounded candidate results.
- Verify complete Gateway → native tool call → executor → Business Service → AI-safe evidence flow.
- Complete security, regression and bounded real-provider verification; update milestone and operational documentation.

**Verification:** Exact and normalized lookup, ambiguous names, nonexistent/unauthorized entities, sensitive identifier handling, cross-tenant isolation, end-to-end tool-call correlation and full backend regression.

**Outcome:** Authorized exact business retrieval ready for Milestone 7 semantic/hybrid retrieval integration.

## 5. Verification and definition of done

Run focused tests first, then relevant integration/regression suites after each unit. Use fake LLM providers and mocked HTTP for repeatable tests; use the isolated test PostgreSQL database for business and authorization integration tests. Perform small real-provider probes without requiring external LLM availability for automated tests. Run the full backend suite at milestone closure; report skipped tests and any unverified live paths explicitly.

- [ ] All investigation-related LLM interactions route through the Gateway; existing knowledge summarization remains compatible.
- [ ] Native tool calls and responses are correctly represented and correlated.
- [ ] Trusted principal context and authorization are enforced before data access, including entity resolution.
- [ ] Merchant users cannot retrieve another merchant's data or discover unauthorized entities.
- [ ] AI-facing tools expose validated read-only business capabilities through existing services.
- [ ] Data minimization, masking, guardrails and applicable execution limits are enforced.
- [ ] Exact entity retrieval returns authoritative information and handles ambiguity safely.
- [ ] Tool execution metadata and application-generated source references support later investigation auditability.
- [ ] Existing Milestone 5 and deterministic processing behavior is preserved.
- [ ] Focused, integration, security and full regression verification completed; documentation updated.

## 6. Implementation workflow and handoff

For each unit, invoke `/implementation-task`, inspect the relevant specifications and repository code, produce a concise planning-only pass, identify genuine decisions, and wait for approval before substantial changes. Implement only the approved unit, verify, report files changed and unresolved issues, update this plan's status and commit independently. Use Conventional Commits with the first word after the colon capitalized.

No new infrastructure or dependencies are assumed. Exact module paths, service signatures, tool inventory, permission mappings and any schema/API changes must be confirmed during codebase inspection. The proposed architecture and seven-unit split are the agreed direction; do not silently expand scope.

Milestone 7 will consume the Gateway and Tool Layer for semantic/hybrid retrieval. Future investigation orchestration will use these controlled interfaces rather than bypassing them.
