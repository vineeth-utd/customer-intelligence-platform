# Apache Airflow — Infrastructure & Deterministic Pipeline Migration Plan

## 1. Purpose and scope

Introduce Apache Airflow progressively into the Customer Intelligence Platform (CIP), beginning with existing deterministic workloads before adopting it for AI knowledge orchestration.

This is a proposed, standalone migration workstream after Phase 2 Milestone 5 Unit 5.6 and before Unit 5.7. It supplements the existing implementation plans; it does not authorize implementation until the architecture amendment and individual unit plans are approved.

The objective is to learn and validate Airflow on established business workflows, then reuse the resulting infrastructure for more complex AI pipelines. No AI knowledge discovery, generation scheduling, corpus bootstrap, or re-indexing is implemented in this workstream; those remain Units 5.7–5.9.

## 2. Current baseline

Inspection in AF.1 confirmed that `backend/app/scheduler/main.py` registers seven `AsyncIOScheduler` jobs inside the FastAPI lifespan (`enable_background_scheduler=True`, `max_instances=1`, `coalesce=True`):

- `analytics_job` (`run_analytics_job`): hourly `CronTrigger(minute="15")` UTC with `analytics_job_lookback_days=1`; commits each `metric_date` independently before refreshing materialized views via an `AUTOCOMMIT` connection (`REFRESH MATERIALIZED VIEW CONCURRENTLY` for `campaign_analytics` and `feature_metrics`; non-concurrent refresh for `platform_metrics`).
- Six `IntervalTrigger(minutes=15)` incremental jobs reusing `app.scheduler.incremental.process_incremental_target` (`batch_size=100`): `merchant_profile_job`, `shopper_profile_job`, `shopper_journey_job`, `merchant_journey_job`, `shopper_segment_membership_job`, and `merchant_health_job`. Each isolates per-entity transactions and records `FAILED` state without advancing `last_generated_at`.

Two code-level baseline findings must be addressed during the relevant migration units:
- `app/services/bootstrap.py` currently imports `run_analytics_job` from `app.scheduler.analytics_job` (to be decoupled into scheduler-independent service/job logic).
- `run_shopper_journey_job` and `run_merchant_journey_job` currently catch and log job-level exceptions without re-raising (unlike the other five jobs); job-level failures must propagate so Airflow detects task failures.

Historical bootstrap (`app.services.bootstrap.run_historical_bootstrap`) verifies drained queues, initializes segments, backfills daily metrics and materialized views, generates derived products as of `as_of`, and sets `EntityProcessingState` watermarks.

## 3. Proposed architecture and rationale

| Responsibility | Owner |
|---|---|
| Continuous ingestion and event processing | Kafka and existing consumers |
| Scheduled deterministic data workflows | Airflow, progressively migrated |
| Not-yet-migrated jobs (retired after AF.5/AF.7) | APScheduler (transitional) |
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

### Finalized AF.1 architecture & deployment decisions

- **Airflow version & executor:** Apache Airflow 3.x with `LocalExecutor` (exact compatible version pinned in AF.2). No Celery, Redis Airflow broker, or KubernetesExecutor.
- **Execution model:** Because the backend requires Python `>=3.14`, Airflow containers embed an isolated `uv`-managed Python 3.14 backend environment invoked via thin, scheduler-independent CLI job adapters (`ENABLE_BACKGROUND_SCHEDULER=false`).
- **Docker & metadata DB:** Optional Docker Compose profile reusing the existing PostgreSQL instance with a dedicated `airflow_db` database and restricted database user.
- **DAG topology:**
  - `cip_daily_analytics`: Hourly at `:15` UTC; metrics generation -> materialized view refresh.
  - `cip_shopper_intelligence`: Every 15 minutes; Shopper Profile + Shopper Journey -> Shopper Segment Membership.
  - `cip_merchant_intelligence`: Every 15 minutes; Merchant Profile + Merchant Journey -> Merchant Health.
  - `cip_historical_bootstrap`: Manual, parameterized, exclusive execution.
- **Cross-DAG coordination:** Independent schedules relying on PostgreSQL `EntityDomainActivity` / `EntityProcessingState` eventual consistency and explicit intra-DAG task dependencies (no cross-DAG sensors or asset-aware scheduling initially).
- **Concurrency, retries & historical runs:** Scheduled DAGs use `catchup=False` and `max_active_runs=1`. Airflow owns task-level retries and DAG concurrency; backend retains entity-level failure isolation/watermarks and adds targeted PostgreSQL advisory locks against overlapping bootstrap, scheduled, and manual runs.
- **APScheduler decommissioning:** Progressively migrate all seven jobs (using per-job enable flags during cutover), then remove APScheduler and obsolete scheduler configuration/dependencies in AF.5/AF.7 while relocating reusable analytics/incremental execution logic.

## 4. Implementation units

Use independent AF numbering so existing Milestone 5 unit numbers remain unchanged. Each substantial unit follows `/implementation-task`: inspect, plan, approve, implement, verify, report and commit separately.

### AF.1 — Repository Inventory & Architecture Amendment

**Goal:** Establish the actual migration baseline and approve Airflow as a technology decision.

**Scope:** Inventory all scheduler jobs, schedules, callbacks, dependencies, session boundaries, failure behavior, manual triggers, historical bootstrap and Docker configuration. Check Python/dependency compatibility and choose the Airflow deployment/execution model. Define cutover/rollback, scheduling ownership and candidate DAG boundaries. Identify any high-frequency workloads that should remain on APScheduler.

Update the affected authoritative documents after approval, particularly `09_Technology_Decisions.md` (currently selects APScheduler, including AI knowledge execution), `10_Backend_Design.md`, and relevant system/data architecture sections. Update `Implementation_Plan.md`, the Milestone 5 companion plan and specification routing as needed; preserve completed milestone history.

**Status:** **COMPLETED** — Repository inventory completed, architecture/deployment decisions approved, and authoritative design/plan documents amended. Ready for AF.2.

### AF.2 — Airflow Infrastructure & First Verification DAG

**Goal:** Establish a reproducible local Airflow environment and understand its fundamentals.

**Scope:** Add version-pinned Docker Compose infrastructure, isolated metadata database, required Airflow services, configuration/secrets, health checks and task execution environment. Ensure tasks can reach required CIP services and invoke a minimal execution adapter without starting duplicate application schedulers. Add a small verification DAG with dependent tasks; document startup, UI, manual triggers, logs and retry behavior.

**Done when:** Airflow starts reproducibly, parses the DAG, runs dependent tasks successfully and demonstrates a controlled failure/retry. Existing CIP services and APScheduler jobs remain unchanged.

**Status:** **COMPLETED** — Pinned Airflow `3.1.8` (`LocalExecutor`, `SimpleAuthManager`, localhost-bound UI, isolated `airflow_db`/`airflow_user`) and isolated Python `3.14.3` backend runtime (`uv 0.12.7`) running under Docker Compose `airflow` profile; `app.jobs.cli` and `cip_verification` DAG verified across normal and controlled-retry runs. Ready for AF.3.

### AF.3 — Daily Analytics Migration

**Goal:** Migrate the first real deterministic business workflow.

**Scope:** Extract scheduler-independent analytics execution from `app/scheduler/analytics_job.py` and wrap it in the `cip_daily_analytics` DAG (`generate_daily_metrics` -> `refresh_aggregate_views`, hourly at `:15` UTC, `catchup=False`). Preserve merchant/platform/campaign calculations, materialized-view refresh ordering, domain activity and transaction semantics. Expose explicit `start_date`/`end_date` parameters for safe targeted reruns. Compare outputs with the existing execution path on fixed fixtures. Validate scheduling, add per-job APScheduler disablement, and turn off APScheduler `analytics_job` at cutover.

**Done when:** Scheduled and manual analytics runs produce equivalent deterministic results; repeated runs are idempotent; failure/retry and historical date execution are verified; only Airflow schedules the migrated workload.

**Status:** **COMPLETED** — Extracted scheduler-independent analytics execution (`app.services.analytics.run_daily_metrics_range`, `run_refresh_aggregate_views`, `run_analytics_pipeline`) protected by non-blocking PostgreSQL advisory locks (`app.db.locks.try_advisory_lock`); decoupled `bootstrap.py` and `scripts/run_analytics_job.py`; added `analytics-metrics` and `analytics-refresh-views` CLI subcommands; deployed `cip_daily_analytics` DAG (`15 * * * *`, `catchup=False`, stable `dag_run.run_after` reference timestamp, explicit `start_date`/`end_date` overrides); disabled APScheduler `analytics_job` via `enable_analytics_scheduler_job=False`; verified output equivalence, idempotency, advisory-lock isolation, and live Airflow runs. Ready for AF.4.

### AF.4 — Incremental Profiles & Journeys Migration

**Goal:** Introduce Airflow-driven incremental entity processing without changing derived-product behavior.

**Scope:** Introduce `cip_shopper_intelligence` (Shopper Profile + Shopper Journey) and `cip_merchant_intelligence` (Merchant Profile + Merchant Journey) running every 15 minutes (`catchup=False`) via scheduler-independent CLI adapters reusing `process_incremental_target` and generator callbacks. Propagate job-level exceptions in Journey jobs so Airflow detects task failures while preserving entity-level failure isolation, source-watermark/per-entity transactions, stable Journey IDs and 7-day journey expiration. Disable the four migrated APScheduler jobs at cutover.

**Done when:** Changed entities regenerate correctly, unchanged entities are skipped, failed entities remain retryable, journey lifecycle/identity regressions pass and scheduling ownership is unambiguous.

**Status:** **COMPLETED** — Relocated `process_incremental_target` to `app.services.incremental` with `INCREMENTAL_TARGET_REGISTRY` and lock-enforced `run_incremental_target` using per-target advisory locks (`LOCK_TARGET_*`); propagated job-level exceptions in `journey_job.py` and `merchant_journey_job.py`; added unified `incremental-run --target` CLI subcommand; deployed `cip_shopper_intelligence` and `cip_merchant_intelligence` (`*/15 * * * *`, `catchup=False`, parallel Profile + Journey tasks); disabled the four migrated APScheduler jobs via per-job flags while keeping `shopper_segment_membership_job` and `merchant_health_job` active; verified regressions and live Airflow runs. Ready for AF.5.

### AF.5 — Segment Membership & Merchant Health Migration

**Goal:** Coordinate downstream deterministic products after their prerequisites are ready.

**Scope:** Extend `cip_shopper_intelligence` (`[shopper_profile, shopper_journey]` -> `shopper_segment_membership`) and `cip_merchant_intelligence` (`[merchant_profile, merchant_journey]` -> `merchant_health`), preserving downstream `segment` and `health` activity signals. Verify entity-level prerequisite readiness and ensure a job-level upstream failure blocks downstream tasks in the same run. Cut over the remaining two APScheduler jobs and decommission APScheduler registration/dependencies once verified.

**Done when:** Downstream products are generated from ready prerequisites, failure handling and watermark behavior remain correct, APScheduler is retired cleanly, and existing segmentation/health/API regressions pass.

### AF.6 — Deterministic Historical Bootstrap DAG

**Goal:** Make historical deterministic initialization/backfill observable and repeatable through Airflow.

**Scope:** Add the manually triggered, parameterized `cip_historical_bootstrap` DAG invoking `run_historical_bootstrap` (decoupled from `app.scheduler`). Preserve queue-drain checks, segment initialization, chronological analytics, view refresh, derived products and final watermarks, keeping the bootstrap service intact rather than splitting its transaction across tasks. Enforce exclusive execution via Airflow concurrency controls and targeted PostgreSQL advisory locks against concurrent incremental/analytics/manual runs. Document restart, rerun and historical-window behavior; keep `catchup=False` distinct from application-level backfill.

**Done when:** A controlled historical dataset can be bootstrapped via Airflow with equivalent outputs and processing state, safe reruns and no AI dependencies.

**Status:** **COMPLETED** — Added scheduler-independent `historical-bootstrap` CLI adapter (`app.jobs.cli`) and single-task, manually triggered `cip_historical_bootstrap` DAG (`schedule=None`, `catchup=False`, `max_active_runs=1`, `retries=0`); wrapped `run_historical_bootstrap` in exclusive `LOCK_HISTORICAL_BOOTSTRAP` (with internal `run_analytics_pipeline(..., acquire_lock=False)` only while guarded by the outer bootstrap lock); verified mutual exclusion in both directions, lock release after failure, identical-window rerun idempotency, ingestion/API quiescence requirements, older-`as_of` watermark/snapshot overwrite semantics, and live Airflow execution. Ready for AF.7.

### AF.7 — Migration Hardening & Handoff

**Goal:** Verify the migrated deterministic platform and prepare reusable Airflow infrastructure for Milestone 5.

**Scope:** Verify DAG parsing, scheduling, dependency failures, retries, duplicate-run prevention, PostgreSQL advisory locks, date semantics, state consistency, logging, resource cleanup and rollback. Run focused tests and the relevant existing deterministic/API regression suites. Keep ordinary tests independent of a running Airflow deployment; perform explicit live Docker integration checks. Verify complete removal of APScheduler and obsolete configuration/dependencies, and update README and operational instructions to reflect actual implementation.

**Done when:** Migrated workflows are operational, verified and documented; APScheduler is removed and no duplicate scheduling owners remain; the deterministic platform works independently of AI; the approved Airflow execution pattern is ready for Unit 5.7.

**Status:** **COMPLETED** — Hardened `BashOperator` parameter passing via `env`/`append_env=True` across parameterized DAGs; hardened `app.db.locks.try_advisory_lock` with pooled connection invalidation on unlock failure/cancellation and explicit original-exception preservation; added `engine.dispose()` cleanup to standalone scripts; removed remaining stale APScheduler wording in `docs/09_Technology_Decisions.md`, `docs/10_Backend_Design.md`, and `tests/conftest.py`; documented operational commands and reusable orchestration patterns for Units 5.7–5.9 (keeping the pre-5.7 silent-shopper `OPEN` Journey expiration follow-up explicitly tracked); verified full backend regression (`566` tests), DB credential isolation, scheduled cron runs, controlled retries, and live `upstream_failed` downstream gating. Ready to resume Phase 2 Milestone 5, Unit 5.7.

## 5. Execution sequence

```text
AF.1  Inventory & architecture amendment  [COMPLETE]
  -> AF.2  Infrastructure & verification DAG  [COMPLETE]
  -> AF.3  Daily Analytics migration (cip_daily_analytics)  [COMPLETE]
  -> AF.4  Incremental Profiles & Journeys (cip_shopper_intelligence, cip_merchant_intelligence)  [COMPLETE]
  -> AF.5  Segment Membership & Merchant Health (+ APScheduler retirement)  [COMPLETE]
  -> AF.6  Historical Bootstrap DAG (cip_historical_bootstrap)  [COMPLETE]
  -> AF.7  Hardening & handoff  [COMPLETE]
  -> Resume Phase 2 Milestone 5, Unit 5.7
```

## 6. Milestone 5 handoff (not migration scope)

After AF.7, revise the remaining Milestone 5 units to use the approved Airflow infrastructure:

- **5.7:** Incremental knowledge discovery and scheduled processing, bounded task mapping, rate limits, retry ownership and source-watermark safety.
  - *Required pre-5.7 follow-up (identified in AF.4) — **COMPLETED**:* Extended `get_eligible_entities_for_target` / `get_eligible_entities` (`TARGET_SHOPPER_JOURNEY`) to include silent shoppers with expired `OPEN` `ShopperJourney` rows (`started_at < eval_time - timedelta(days=settings.journey_max_window_days)`) and gated `TARGET_SEGMENT_MEMBERSHIP` prerequisite readiness on expired `OPEN` `ShopperJourney` absence. Reuses `cip_shopper_intelligence` (`refresh_shopper_journeys`), preserves deterministic UUIDv5 IDs, watermarks, transaction boundaries, and downstream `"journey"` activity signals, and avoids repeated regeneration after transition to `NON_CONVERTING`.
- **5.8:** Historical AI knowledge bootstrap and targeted backfills using the same Unit 5.6 generator.
- **5.9:** Explicit re-indexing, integration verification and hardening, including safe collection migration where required.

Keep `KnowledgeProcessingState` authoritative for knowledge processing outcomes. Airflow task status does not replace it. Prevent concurrent workflows from writing conflicting versions of the same knowledge point.

### Reusable Airflow orchestration pattern for Units 5.7–5.9

- **Execution adapter & runtime isolation:** Add scheduler-independent subcommands to `app.jobs.cli` executed via `BashOperator` against `/opt/cip-backend/.venv/bin/python` (Python `3.14.3`, `cwd=/opt/cip-backend`) rather than running AI/backend code directly in the Airflow Python 3.12 process.
- **Safe parameter passing:** Pass Jinja-templated `params.*` and run metadata via `BashOperator(..., env={...}, append_env=True)` and quote static `"${ENV_VAR}"` CLI arguments while keeping explicit CLI validation (`start_date <= end_date`, non-empty required parameters, and resource cleanup via `engine.dispose()` in `finally`).
- **Concurrency, retries & locking:** Scheduled DAGs should use `catchup=False` and `max_active_runs=1`; Airflow owns task-level retries (`retries`, `retry_delay`) and coarse task timeouts, while service-layer PostgreSQL advisory locks (`app.db.locks.try_advisory_lock` with `LOCK_HISTORICAL_BOOTSTRAP` / workload-specific shared and exclusive locks) guard against overlapping scheduled, bootstrap, and manual runs.
- **AI-specific decisions deferred to Units 5.7–5.9:** AI DAG topology, batch sizes, LLM rate limiting, Qdrant/embedding execution boundaries, and knowledge bootstrap/re-index task granularity remain scoped to Units 5.7–5.9 and `Phase2_Milestone5_Implementation_Plan.md`.

## 7. Source documents

- `09_Technology_Decisions.md` — Scheduled Processing; container infrastructure.
- `10_Backend_Design.md` — Sections 7.2–7.5: scheduled jobs, incremental maintenance, historical bootstrap and processing principles.
- `Implementation_Plan.md` — completed deterministic foundation and Milestone 5 scope.
- `06_Data_Architecture.md`, `05_System_Architecture.md` — relevant processing and source-of-truth boundaries.
- `Phase2_Milestone5_Implementation_Plan.md` — approved knowledge pipeline decisions and remaining units (as established in the design discussion; verify the repository copy in AF.1).
- `AGENTS.md`, `specs.md`, implementation-task skill — implementation workflow and specification routing.
