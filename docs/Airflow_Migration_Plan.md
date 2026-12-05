# Apache Airflow — Infrastructure & Deterministic Pipeline Migration Plan

## 1. Purpose and scope

Introduce Apache Airflow progressively into the Customer Intelligence Platform (CIP), beginning with existing deterministic workloads before adopting it for AI knowledge orchestration.

This is a proposed, standalone migration workstream after Phase 2 Milestone 5 Unit 5.6 and before Unit 5.7. It supplements the existing implementation plans; it does not authorize implementation until the architecture amendment and individual unit plans are approved.

The objective is to learn and validate Airflow on established business workflows, then reuse the resulting infrastructure for more complex AI pipelines. No AI knowledge discovery, generation scheduling, corpus bootstrap, or re-indexing is implemented in this workstream; those remain Units 5.7–5.9.

## 2. Current baseline

The documented backend registers seven APScheduler jobs in `app/scheduler/main.py`:

- Daily Analytics (`run_daily_analytics_job`).
- Merchant Profile and Shopper Profile.
- Merchant Journey and Shopper Journey.
- Shopper Segment Membership.
- Merchant Health.

The six incremental targets reuse `app.scheduler.incremental.process_incremental_target`, entity-domain activity and processing watermarks. Daily analytics computes merchant, platform and campaign metrics. Historical bootstrap (`app.services.bootstrap.run_historical_bootstrap`) verifies ingestion completion, initializes segments, backfills metrics and materialized views, generates derived products and establishes processing watermarks.

These are the documented baseline, not a fresh inspection of the live repository. Exact schedules, transaction boundaries, dependencies and deployment configuration must be confirmed in AF.1.

## 3. Proposed architecture and rationale

| Responsibility | Owner |
|---|---|
| Continuous ingestion and event processing | Kafka and existing consumers |
| Scheduled deterministic data workflows | Airflow, progressively migrated |
| Not-yet-migrated or genuinely application-local jobs | APScheduler |
| Business calculations and derived-product generation | Existing Business Services and DAL |
| Business eligibility, watermarks and processing outcomes | PostgreSQL (`EntityDomainActivity`, `EntityProcessingState`) |
| DAG scheduling, task dependencies, execution history and task retries | Airflow |
| AI knowledge generation and state | Existing Unit 5.6 generator, `KnowledgeProcessingState`, Qdrant; unchanged in this workstream |

Airflow provides explicit dependency coordination, task-level monitoring, retries and parameterized historical runs. Daily Analytics is the first real workload because its established calculations and tests provide a baseline against which to verify orchestration changes.

### Migration principles

- Reuse existing services; DAGs are thin orchestration adapters, not a second business-logic layer.
- Preserve existing API contracts, event ingestion, derived-product semantics, lineage, deterministic IDs and transactional guarantees.
- Preserve incremental eligibility, per-entity failure isolation and watermark advancement only on successful processing.
- Each migrated workload has exactly one active scheduling owner. Disable its APScheduler registration before enabling Airflow scheduling; retain a documented rollback path.
- Prevent overlapping runs and unsafe concurrent writes, including manual invocations and bootstrap. Airflow DAG-level limits alone do not protect across different DAGs or external callers.
- Keep Airflow metadata logically separate from CIP business data. Use isolated database credentials, secrets and test resources.
- Pass only small execution parameters/references through XCom; do not transfer business datasets, PII or credentials.
- Distinguish logical run dates, business evaluation times, source watermarks and wall-clock completion times. Preserve existing timezone and date-window semantics.
- Keep deterministic processing independent of Groq, BGE and Qdrant availability.

### Decisions to finalize during repository inspection

Airflow version, executor and container topology; compatibility with the backend Python runtime; how tasks invoke backend services (shared compatible runtime or isolated execution adapter); metadata database provisioning; DAG boundaries and cadence; exact cross-product dependency graph; catchup/backfill policy; retry ownership and concurrency controls. Prefer the simplest supported local deployment; do not introduce Celery, Kubernetes or additional brokers without a demonstrated need.

## 4. Implementation units

Use independent AF numbering so existing Milestone 5 unit numbers remain unchanged. Each substantial unit follows `/implementation-task`: inspect, plan, approve, implement, verify, report and commit separately.

### AF.1 — Repository Inventory & Architecture Amendment

**Goal:** Establish the actual migration baseline and approve Airflow as a technology decision.

**Scope:** Inventory all scheduler jobs, schedules, callbacks, dependencies, session boundaries, failure behavior, manual triggers, historical bootstrap and Docker configuration. Check Python/dependency compatibility and choose the Airflow deployment/execution model. Define cutover/rollback, scheduling ownership and candidate DAG boundaries. Identify any high-frequency workloads that should remain on APScheduler.

Update the affected authoritative documents after approval, particularly `09_Technology_Decisions.md` (currently selects APScheduler, including AI knowledge execution), `10_Backend_Design.md`, and relevant system/data architecture sections. Update `Implementation_Plan.md`, the Milestone 5 companion plan and specification routing as needed; preserve completed milestone history.

**Done when:** Repository-grounded inventory and deployment/migration decisions are approved, documentation conflicts resolved, and the remaining units are adjusted if necessary. No runtime migration yet.

### AF.2 — Airflow Infrastructure & First Verification DAG

**Goal:** Establish a reproducible local Airflow environment and understand its fundamentals.

**Scope:** Add version-pinned Docker Compose infrastructure, isolated metadata database, required Airflow services, configuration/secrets, health checks and task execution environment. Ensure tasks can reach required CIP services and invoke a minimal execution adapter without starting duplicate application schedulers. Add a small verification DAG with dependent tasks; document startup, UI, manual triggers, logs and retry behavior.

**Done when:** Airflow starts reproducibly, parses the DAG, runs dependent tasks successfully and demonstrates a controlled failure/retry. Existing CIP services and APScheduler jobs remain unchanged.

### AF.3 — Daily Analytics Migration

**Goal:** Migrate the first real deterministic business workflow.

**Scope:** Wrap the existing daily analytics service in an Airflow DAG. Preserve merchant/platform/campaign calculations, materialized-view refresh ordering, domain activity and transaction semantics. Expose explicit date parameters and safe targeted reruns. Separate analytics and view refresh into tasks only if existing transactional semantics permit. Compare outputs with the existing execution path on fixed fixtures. Validate scheduling and disable the migrated APScheduler job at cutover.

**Done when:** Scheduled and manual analytics runs produce equivalent deterministic results; repeated runs are idempotent; failure/retry and historical date execution are verified; only Airflow schedules the migrated workload.

### AF.4 — Incremental Profiles & Journeys Migration

**Goal:** Introduce Airflow-driven incremental entity processing without changing derived-product behavior.

**Scope:** Migrate appropriate Merchant/Shopper Profile and Journey jobs using the existing incremental runner and generator callbacks. Preserve existing eligibility, source-watermark and per-entity transaction behavior, stable Journey IDs and time-based journey expiration. Choose DAG/task boundaries and cadence based on AF.1 findings. Validate dependency ordering and bounded concurrency where useful. Disable only the APScheduler jobs successfully migrated.

**Done when:** Changed entities regenerate correctly, unchanged entities are skipped, failed entities remain retryable, journey lifecycle/identity regressions pass and scheduling ownership is unambiguous.

### AF.5 — Segment Membership & Merchant Health Migration

**Goal:** Coordinate downstream deterministic products after their prerequisites are ready.

**Scope:** Migrate appropriate Segment Membership and Merchant Health jobs. Use the repository-validated dependency graph for analytics, profiles and journeys; preserve downstream `segment` and `health` activity signals. Ensure a partial upstream failure does not falsely mark dependent products ready. Preserve existing business rules and incremental processing state. Evaluate whether any APScheduler responsibilities remain and remove unused scheduler infrastructure only after verification.

**Done when:** Downstream products are generated from ready prerequisites, failure handling and watermark behavior remain correct, and existing segmentation/health/API regressions pass.

### AF.6 — Deterministic Historical Bootstrap DAG

**Goal:** Make historical deterministic initialization/backfill observable and repeatable through Airflow.

**Scope:** Add a manually triggered, parameterized DAG that invokes the existing authoritative historical bootstrap capability. Preserve queue-drain checks, segment initialization, chronological analytics, view refresh, derived products and final watermarks. Initially keep the bootstrap service intact rather than splitting its transaction across tasks. Prevent concurrent incremental jobs from interfering with bootstrap. Document restart, rerun and historical-window behavior; distinguish Airflow catchup from application-level backfill.

**Done when:** A controlled historical dataset can be bootstrapped via Airflow with equivalent outputs and processing state, safe reruns and no AI dependencies.

### AF.7 — Migration Hardening & Handoff

**Goal:** Verify the migrated deterministic platform and prepare reusable Airflow infrastructure for Milestone 5.

**Scope:** Verify DAG parsing, scheduling, dependency failures, retries, duplicate-run prevention, date semantics, state consistency, logging, resource cleanup and rollback. Run focused tests and the relevant existing deterministic/API regression suites. Keep ordinary tests independent of a running Airflow deployment; perform explicit live Docker integration checks. Update README, operational instructions and final architecture/technology documentation to reflect actual implementation. Record remaining APScheduler responsibilities, if any.

**Done when:** Migrated workflows are operational, verified and documented; no duplicate scheduling owners remain; the deterministic platform works independently of AI; the approved Airflow execution pattern is ready for Unit 5.7.

## 5. Execution sequence

```text
AF.1  Inventory & architecture amendment
  -> AF.2  Infrastructure & verification DAG
  -> AF.3  Daily Analytics migration
  -> AF.4  Incremental Profiles & Journeys
  -> AF.5  Segment Membership & Merchant Health
  -> AF.6  Historical Bootstrap DAG
  -> AF.7  Hardening & handoff
  -> Resume Phase 2 Milestone 5, Unit 5.7
```

AF.4 and AF.5 are conditional on the suitability assessment in AF.1; do not force latency-sensitive jobs into Airflow solely to eliminate APScheduler.

## 6. Milestone 5 handoff (not migration scope)

After AF.7, revise the remaining Milestone 5 units to use the approved Airflow infrastructure:

- **5.7:** Incremental knowledge discovery and scheduled processing, bounded task mapping, rate limits, retry ownership and source-watermark safety.
- **5.8:** Historical AI knowledge bootstrap and targeted backfills using the same Unit 5.6 generator.
- **5.9:** Explicit re-indexing, integration verification and hardening, including safe collection migration where required.

Keep `KnowledgeProcessingState` authoritative for knowledge processing outcomes. Airflow task status does not replace it. Prevent concurrent workflows from writing conflicting versions of the same knowledge point.

## 7. Source documents

- `09_Technology_Decisions.md` — Scheduled Processing; container infrastructure.
- `10_Backend_Design.md` — Sections 7.2–7.5: scheduled jobs, incremental maintenance, historical bootstrap and processing principles.
- `Implementation_Plan.md` — completed deterministic foundation and Milestone 5 scope.
- `06_Data_Architecture.md`, `05_System_Architecture.md` — relevant processing and source-of-truth boundaries.
- `Phase2_Milestone5_Implementation_Plan.md` — approved knowledge pipeline decisions and remaining units (as established in the design discussion; verify the repository copy in AF.1).
- `AGENTS.md`, `specs.md`, implementation-task skill — implementation workflow and specification routing.
