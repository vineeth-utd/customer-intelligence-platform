from datetime import date, datetime, timedelta, timezone
import logging
import time
from typing import Iterable, Literal, Optional
import uuid

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ai.embedding import EmbeddingProvider, get_embedding_provider
from app.ai.llm import LLMProvider
from app.config.settings import Settings, settings as global_settings
from app.data_access.knowledge import KnowledgeScopeStatusCounts, audit_knowledge_scope_status
from app.data_access.qdrant import KnowledgeRepository, get_qdrant_client
from app.db.locks import (
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_KNOWLEDGE_MAINTENANCE,
    try_advisory_lock,
)
import app.db.session as db_session_mod
from app.schemas.knowledge import KnowledgeType
from app.services.knowledge_incremental import (
    KNOWLEDGE_POLICY_REGISTRY,
    _build_batch_llm_provider,
    _normalize_eval_time,
    _run_knowledge_batch_impl,
    discover_knowledge_work_items,
    validate_active_knowledge_target_ready,
    validate_knowledge_execution_params,
)

logger = logging.getLogger(__name__)


class KnowledgeTypeStatusSummary(BaseModel):
    """Per-knowledge-type completion and remaining backlog counts for bootstrap visibility."""

    model_config = ConfigDict(extra="forbid")

    succeeded_current_count: int
    remaining_eligible_count: int
    deferred_retry_count: int
    exhausted_failed_count: int
    processing_count: int
    blocked_unready_count: int


class KnowledgeBootstrapExecutionSummary(BaseModel):
    """Structured telemetry distinguishing discovery exhaustion from full corpus completion."""

    model_config = ConfigDict(extra="forbid")

    knowledge_types: list[str]
    start_date: Optional[date]
    end_date: Optional[date]
    batches_executed: int
    total_dispatched: int
    succeeded: int
    failed: int
    skipped_stale_or_fresh: int
    skipped_locked: int
    discovery_exhausted: bool
    corpus_complete: bool
    stopped_reason: Literal[
        "discovery_exhausted",
        "max_batches_reached",
        "max_items_reached",
        "deferred_lock_contention",
    ]
    succeeded_current_count: int
    remaining_eligible_count: int
    deferred_retry_count: int
    exhausted_failed_count: int
    processing_count: int
    blocked_unready_count: int
    per_type_status: dict[str, KnowledgeTypeStatusSummary]
    duration_seconds: float


async def _collect_bootstrap_corpus_status(
    session: AsyncSession,
    *,
    resolved_types: tuple[KnowledgeType, ...],
    eval_time: datetime,
    active_settings: Settings,
    start_date: Optional[date],
    end_date: Optional[date],
) -> tuple[dict[str, KnowledgeTypeStatusSummary], dict[str, int]]:
    journey_exp_cutoff = eval_time - timedelta(days=active_settings.journey_max_window_days)
    stale_cutoff = eval_time - timedelta(
        minutes=active_settings.knowledge_processing_stale_timeout_minutes
    )
    cooldown_cutoff = eval_time - timedelta(
        minutes=active_settings.knowledge_failed_retry_cooldown_minutes
    )
    max_failures = active_settings.knowledge_max_consecutive_failures

    per_type: dict[str, KnowledgeTypeStatusSummary] = {}
    totals = {
        "succeeded_current_count": 0,
        "remaining_eligible_count": 0,
        "deferred_retry_count": 0,
        "exhausted_failed_count": 0,
        "processing_count": 0,
        "blocked_unready_count": 0,
    }

    for kt in resolved_types:
        policy = KNOWLEDGE_POLICY_REGISTRY[kt]
        counts: KnowledgeScopeStatusCounts = await audit_knowledge_scope_status(
            session,
            knowledge_type=kt,
            eval_time=eval_time,
            watched_domains=policy.watched_domains,
            prerequisite_targets=policy.prerequisite_targets,
            journey_expiration_cutoff=journey_exp_cutoff,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            start_date=start_date,
            end_date=end_date,
        )
        per_type[kt.value] = KnowledgeTypeStatusSummary(
            succeeded_current_count=counts.succeeded_current_count,
            remaining_eligible_count=counts.remaining_eligible_count,
            deferred_retry_count=counts.deferred_retry_count,
            exhausted_failed_count=counts.exhausted_failed_count,
            processing_count=counts.processing_count,
            blocked_unready_count=counts.blocked_unready_count,
        )
        totals["succeeded_current_count"] += counts.succeeded_current_count
        totals["remaining_eligible_count"] += counts.remaining_eligible_count
        totals["deferred_retry_count"] += counts.deferred_retry_count
        totals["exhausted_failed_count"] += counts.exhausted_failed_count
        totals["processing_count"] += counts.processing_count
        totals["blocked_unready_count"] += counts.blocked_unready_count

    return per_type, totals


async def run_ai_knowledge_bootstrap(
    *,
    knowledge_types: Optional[Iterable[str | KnowledgeType]] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    batch_size: Optional[int] = None,
    max_batches: Optional[int] = None,
    max_items: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    evaluation_time: Optional[datetime] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeBootstrapExecutionSummary:
    """Populate AI semantic knowledge from settled deterministic business state.

    Reuses Unit 5.7 discovery, readiness checks, shared providers, distributed rate limiting,
    and per-item generation while enforcing exclusive workflow locking against both
    deterministic Historical Bootstrap and incremental knowledge runs.
    """
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError(f"start_date ({start_date}) must not be greater than end_date ({end_date})")
    if max_batches is not None and max_batches < 1:
        raise ValueError(f"max_batches must be at least 1 when set, got {max_batches}")
    if max_items is not None and max_items < 1:
        raise ValueError(f"max_items must be at least 1 when set, got {max_items}")

    cfg = active_settings or global_settings
    resolved_types, resolved_batch_size, _, resolved_concurrency = validate_knowledge_execution_params(
        knowledge_types=knowledge_types,
        batch_size=batch_size,
        max_concurrency=max_concurrency,
        active_settings=cfg,
    )

    started_monotonic = time.monotonic()
    actual_run_started_at = datetime.now(timezone.utc)
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    owns_qdrant = qdrant_repo is None
    owns_llm = llm_provider is None
    http_client: Optional[httpx.AsyncClient] = None
    active_qdrant = qdrant_repo
    active_llm = llm_provider
    active_embedding = embedding_provider or get_embedding_provider(cfg)

    logger.info(
        "Starting AI knowledge bootstrap: types=%s start_date=%s end_date=%s batch_size=%d max_batches=%s max_items=%s max_concurrency=%d",
        [kt.value for kt in resolved_types],
        start_date,
        end_date,
        resolved_batch_size,
        max_batches,
        max_items,
        resolved_concurrency,
    )

    # Global lock acquisition order: LOCK_HISTORICAL_BOOTSTRAP (shared) -> LOCK_KNOWLEDGE_MAINTENANCE (exclusive).
    # Blocks incremental knowledge workflows via LOCK_KNOWLEDGE_MAINTENANCE and mutually excludes
    # deterministic run_historical_bootstrap in both directions via LOCK_HISTORICAL_BOOTSTRAP.
    async with try_advisory_lock(
        LOCK_KNOWLEDGE_MAINTENANCE,
        "ai_knowledge_bootstrap",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
        lock_engine=active_lock_engine,
    ):
        try:
            if active_qdrant is None:
                active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

            async with active_session_factory() as check_sess:
                await validate_active_knowledge_target_ready(
                    check_sess,
                    alias_name=active_qdrant.collection_name,
                    embedding_model_name=active_embedding.model_name,
                    qdrant_repo=active_qdrant,
                )

            if active_llm is None:
                http_client = httpx.AsyncClient(timeout=cfg.llm_request_timeout_seconds)
                active_llm = _build_batch_llm_provider(cfg, http_client)

            await active_qdrant.ensure_collection(vector_size=active_embedding.dimension)

            batches_executed = 0
            total_dispatched = 0
            succeeded = 0
            failed = 0
            skipped_stale_or_fresh = 0
            skipped_locked = 0
            discovery_exhausted = False
            stopped_reason: Literal[
                "discovery_exhausted",
                "max_batches_reached",
                "max_items_reached",
                "deferred_lock_contention",
            ] = "discovery_exhausted"

            # Prevent in-run infinite retry loops when cooldown=0 or runtime spans beyond cooldown
            # using O(1) SQL timestamp bound (no growing NOT IN exclusion lists).
            eval_base = _normalize_eval_time(evaluation_time)
            normal_cooldown = eval_base - timedelta(
                minutes=cfg.knowledge_failed_retry_cooldown_minutes
            )
            effective_cooldown_cutoff = min(
                normal_cooldown,
                actual_run_started_at - timedelta(microseconds=1),
            )
            contended_point_ids: set[uuid.UUID] = set()

            while True:
                if max_batches is not None and batches_executed >= max_batches:
                    stopped_reason = "max_batches_reached"
                    break
                if max_items is not None and total_dispatched >= max_items:
                    stopped_reason = "max_items_reached"
                    break

                remaining_items_budget = (
                    (max_items - total_dispatched)
                    if max_items is not None
                    else resolved_batch_size
                )
                target_batch_limit = min(resolved_batch_size, remaining_items_budget)
                fetch_limit = target_batch_limit + len(contended_point_ids)

                async with active_session_factory() as disc_session:
                    raw_candidates = await discover_knowledge_work_items(
                        disc_session,
                        knowledge_types=resolved_types,
                        as_of=evaluation_time,
                        start_date=start_date,
                        end_date=end_date,
                        failed_cooldown_cutoff_override=effective_cooldown_cutoff,
                        limit_override=fetch_limit,
                        active_settings=cfg,
                    )

                if not raw_candidates:
                    discovery_exhausted = True
                    stopped_reason = "discovery_exhausted"
                    break

                batch_items = [
                    item
                    for item in raw_candidates
                    if item.point_id not in contended_point_ids
                ][:target_batch_limit]

                if not batch_items:
                    discovery_exhausted = False
                    stopped_reason = "deferred_lock_contention"
                    break

                # Guard against outer self-deadlock on LOCK_KNOWLEDGE_BOOTSTRAP: internal batch workers
                # still acquire SHARED(LOCK_HISTORICAL_BOOTSTRAP) + per-point lock under outer lock protection.
                batch_summary = await _run_knowledge_batch_impl(
                    batch_items,
                    max_concurrency=resolved_concurrency,
                    session_factory=active_session_factory,
                    lock_engine=active_lock_engine,
                    qdrant_repo=active_qdrant,
                    llm_provider=active_llm,
                    embedding_provider=active_embedding,
                    active_settings=cfg,
                    shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
                    revalidation_start_date=start_date,
                    revalidation_end_date=end_date,
                    revalidation_eval_time=evaluation_time,
                    failed_cooldown_cutoff_override=effective_cooldown_cutoff,
                    preflight_qdrant=False,
                )

                batches_executed += 1
                total_dispatched += batch_summary.total_items
                succeeded += batch_summary.succeeded
                failed += batch_summary.failed
                skipped_stale_or_fresh += batch_summary.skipped_stale_or_fresh
                skipped_locked += batch_summary.skipped_locked

                if batch_summary.skipped_locked > 0 and batch_summary.succeeded == 0 and batch_summary.failed == 0 and batch_summary.skipped_stale_or_fresh == 0:
                    for pid_str in batch_summary.point_ids:
                        contended_point_ids.add(uuid.UUID(pid_str))

                logger.info(
                    "Bootstrap batch %d completed: dispatched=%d total_dispatched=%d succeeded=%d failed=%d skipped_fresh=%d skipped_locked=%d",
                    batches_executed,
                    batch_summary.total_items,
                    total_dispatched,
                    succeeded,
                    failed,
                    skipped_stale_or_fresh,
                    skipped_locked,
                )

            audit_eval_time = _normalize_eval_time(evaluation_time)
            async with active_session_factory() as audit_session:
                per_type_status, totals = await _collect_bootstrap_corpus_status(
                    audit_session,
                    resolved_types=resolved_types,
                    eval_time=audit_eval_time,
                    active_settings=cfg,
                    start_date=start_date,
                    end_date=end_date,
                )

            corpus_complete = (
                discovery_exhausted
                and totals["remaining_eligible_count"] == 0
                and totals["deferred_retry_count"] == 0
                and totals["exhausted_failed_count"] == 0
                and totals["processing_count"] == 0
                and totals["blocked_unready_count"] == 0
            )
            duration_s = round(time.monotonic() - started_monotonic, 3)

            summary = KnowledgeBootstrapExecutionSummary(
                knowledge_types=[kt.value for kt in resolved_types],
                start_date=start_date,
                end_date=end_date,
                batches_executed=batches_executed,
                total_dispatched=total_dispatched,
                succeeded=succeeded,
                failed=failed,
                skipped_stale_or_fresh=skipped_stale_or_fresh,
                skipped_locked=skipped_locked,
                discovery_exhausted=discovery_exhausted,
                corpus_complete=corpus_complete,
                stopped_reason=stopped_reason,
                succeeded_current_count=totals["succeeded_current_count"],
                remaining_eligible_count=totals["remaining_eligible_count"],
                deferred_retry_count=totals["deferred_retry_count"],
                exhausted_failed_count=totals["exhausted_failed_count"],
                processing_count=totals["processing_count"],
                blocked_unready_count=totals["blocked_unready_count"],
                per_type_status=per_type_status,
                duration_seconds=duration_s,
            )
            logger.info(
                "AI knowledge bootstrap finished: stopped_reason=%s discovery_exhausted=%s corpus_complete=%s batches=%d dispatched=%d succeeded=%d failed=%d remaining=%d deferred=%d exhausted_failed=%d processing=%d blocked=%d duration_s=%.3f",
                summary.stopped_reason,
                summary.discovery_exhausted,
                summary.corpus_complete,
                summary.batches_executed,
                summary.total_dispatched,
                summary.succeeded,
                summary.failed,
                summary.remaining_eligible_count,
                summary.deferred_retry_count,
                summary.exhausted_failed_count,
                summary.processing_count,
                summary.blocked_unready_count,
                summary.duration_seconds,
            )
            return summary

        finally:
            if owns_llm and active_llm is not None:
                try:
                    await active_llm.aclose()
                except Exception:
                    logger.warning("Failed closing bootstrap LLM provider.", exc_info=True)
            if http_client is not None:
                try:
                    await http_client.aclose()
                except Exception:
                    logger.warning("Failed closing bootstrap HTTP client.", exc_info=True)
            if owns_qdrant and active_qdrant is not None:
                try:
                    await active_qdrant.client.close()
                except Exception:
                    logger.warning("Failed closing bootstrap Qdrant client.", exc_info=True)
