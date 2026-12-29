import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
import time
from typing import Iterable, Optional
import uuid

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ai.embedding import EmbeddingProvider, get_embedding_provider
from app.ai.llm import (
    LLMClientError,
    LLMConfigurationError,
    LLMProvider,
    LLMQuotaExhaustedError,
    RateLimiterUnavailableError,
    get_llm_provider,
)
from app.ai.llm.groq import GroqLLMProvider
from app.ai.llm.rate_limiter import RedisSlidingWindowRateLimiter
from app.config.settings import Settings, settings as global_settings
from app.data_access.knowledge import (
    KnowledgeDiscoveryCandidate,
    discover_eligible_campaign_summary_candidates,
    discover_eligible_merchant_performance_candidates,
    discover_eligible_merchant_summary_candidates,
    discover_eligible_platform_performance_candidates,
    discover_eligible_shopper_behaviour_candidates,
    discover_eligible_shopper_journey_candidates,
)
from app.data_access.qdrant import KnowledgeRepository, get_qdrant_client
from app.db.locks import (
    KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
    LOCK_KNOWLEDGE_INCREMENTAL,
    AdvisoryLockError,
    knowledge_point_lock_id,
    try_advisory_lock,
)
import app.db.session as db_session_mod
from app.schemas.knowledge import (
    KnowledgeGenerationResult,
    KnowledgeStatus,
    KnowledgeType,
    KnowledgeWorkItem,
)
from app.services.knowledge_generator import (
    SYSTEMIC_KNOWLEDGE_EXCEPTIONS,
    generate_knowledge_item,
)
from app.services.processing_state import (
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
)

logger = logging.getLogger(__name__)

_SYSTEMIC_ERROR_TYPE_NAMES: frozenset[str] = frozenset(
    exc_cls.__name__ for exc_cls in SYSTEMIC_KNOWLEDGE_EXCEPTIONS
)


class SystemicKnowledgeBatchError(RuntimeError):
    """Raised when batch execution hits a systemic configuration, quota, rate-limiter, or infra failure."""


@dataclass(frozen=True)
class KnowledgeTypePolicy:
    """Centralized dependency and lifecycle policy for a single KnowledgeType."""

    knowledge_type: KnowledgeType
    entity_type: str
    watched_domains: tuple[str, ...]
    prerequisite_targets: tuple[str, ...]
    is_historical_immutable: bool


KNOWLEDGE_POLICY_REGISTRY: dict[KnowledgeType, KnowledgeTypePolicy] = {
    KnowledgeType.MERCHANT_SUMMARY: KnowledgeTypePolicy(
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY,
        entity_type="merchant",
        watched_domains=("merchant", "profile", "health"),
        prerequisite_targets=(TARGET_MERCHANT_PROFILE, TARGET_MERCHANT_HEALTH),
        is_historical_immutable=False,
    ),
    KnowledgeType.SHOPPER_BEHAVIOUR: KnowledgeTypePolicy(
        knowledge_type=KnowledgeType.SHOPPER_BEHAVIOUR,
        entity_type="shopper",
        watched_domains=("profile", "segment", "journey"),
        prerequisite_targets=(
            TARGET_SHOPPER_PROFILE,
            TARGET_SHOPPER_JOURNEY,
            TARGET_SEGMENT_MEMBERSHIP,
        ),
        is_historical_immutable=False,
    ),
    KnowledgeType.CAMPAIGN_SUMMARY: KnowledgeTypePolicy(
        knowledge_type=KnowledgeType.CAMPAIGN_SUMMARY,
        entity_type="campaign",
        watched_domains=("campaign", "analytics"),
        prerequisite_targets=(),
        is_historical_immutable=False,
    ),
    KnowledgeType.SHOPPER_JOURNEY: KnowledgeTypePolicy(
        knowledge_type=KnowledgeType.SHOPPER_JOURNEY,
        entity_type="journey",
        watched_domains=(),
        prerequisite_targets=(TARGET_SHOPPER_JOURNEY,),
        is_historical_immutable=True,
    ),
    KnowledgeType.MERCHANT_PERFORMANCE: KnowledgeTypePolicy(
        knowledge_type=KnowledgeType.MERCHANT_PERFORMANCE,
        entity_type="merchant",
        watched_domains=(),
        prerequisite_targets=(),
        is_historical_immutable=True,
    ),
    KnowledgeType.PLATFORM_PERFORMANCE: KnowledgeTypePolicy(
        knowledge_type=KnowledgeType.PLATFORM_PERFORMANCE,
        entity_type="platform",
        watched_domains=(),
        prerequisite_targets=(),
        is_historical_immutable=True,
    ),
}

CANONICAL_KNOWLEDGE_DISCOVERY_ORDER: tuple[KnowledgeType, ...] = (
    KnowledgeType.MERCHANT_SUMMARY,
    KnowledgeType.SHOPPER_BEHAVIOUR,
    KnowledgeType.CAMPAIGN_SUMMARY,
    KnowledgeType.SHOPPER_JOURNEY,
    KnowledgeType.MERCHANT_PERFORMANCE,
    KnowledgeType.PLATFORM_PERFORMANCE,
)


class KnowledgeBatchExecutionSummary(BaseModel):
    """Structured telemetry for a completed knowledge batch execution (no PII/prompts/summaries)."""

    model_config = ConfigDict(extra="forbid")

    total_items: int
    succeeded: int
    failed: int
    skipped_stale_or_fresh: int
    skipped_locked: int
    duration_seconds: float
    point_ids: list[str]


def validate_knowledge_execution_params(
    *,
    knowledge_types: Optional[Iterable[str | KnowledgeType]] = None,
    batch_size: Optional[int] = None,
    max_batches: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    active_settings: Optional[Settings] = None,
) -> tuple[tuple[KnowledgeType, ...], int, int, int]:
    """Validate and bound runtime discovery/batch overrides against pool and rate-limit limits."""
    cfg = active_settings or global_settings

    resolved_batch_size = cfg.knowledge_batch_size if batch_size is None else batch_size
    resolved_max_batches = cfg.knowledge_max_batches_per_run if max_batches is None else max_batches
    resolved_concurrency = cfg.knowledge_max_concurrency if max_concurrency is None else max_concurrency

    if resolved_batch_size < 1 or resolved_batch_size > 200:
        raise ValueError(f"batch_size must be between 1 and 200, got {resolved_batch_size}")
    if resolved_max_batches < 1 or resolved_max_batches > 50:
        raise ValueError(f"max_batches must be between 1 and 50, got {resolved_max_batches}")
    if resolved_concurrency < 1 or resolved_concurrency > 5:
        raise ValueError(
            f"max_concurrency must be between 1 and 5 to protect DB connection pool limits, got {resolved_concurrency}"
        )

    if knowledge_types is None:
        resolved_types = CANONICAL_KNOWLEDGE_DISCOVERY_ORDER
    else:
        parsed: list[KnowledgeType] = []
        seen: set[KnowledgeType] = set()
        for raw_t in knowledge_types:
            kt = raw_t if isinstance(raw_t, KnowledgeType) else KnowledgeType(str(raw_t).strip())
            if kt not in seen:
                seen.add(kt)
                parsed.append(kt)
        if not parsed:
            raise ValueError("knowledge_types filter must not be empty when specified")
        resolved_types = tuple(parsed)

    return resolved_types, resolved_batch_size, resolved_max_batches, resolved_concurrency


def _normalize_eval_time(as_of: Optional[datetime]) -> datetime:
    eval_time = as_of or datetime.now(timezone.utc)
    if eval_time.tzinfo is None:
        return eval_time.replace(tzinfo=timezone.utc)
    return eval_time.astimezone(timezone.utc)


def _candidate_to_work_item(candidate: KnowledgeDiscoveryCandidate) -> KnowledgeWorkItem:
    return KnowledgeWorkItem(
        knowledge_type=KnowledgeType(candidate.knowledge_type),
        entity_id=candidate.entity_id,
        merchant_id=candidate.merchant_id,
        period_start=candidate.period_start,
        period_end=candidate.period_end,
        as_of=candidate.as_of,
        is_current=candidate.is_current,
        source_watermark=candidate.source_watermark,
    )


async def _query_candidates_for_type(
    session: AsyncSession,
    k_type: KnowledgeType,
    *,
    eval_time: datetime,
    limit: int,
    active_settings: Settings,
    entity_id_filter: Optional[uuid.UUID] = None,
    period_start_filter=None,
    period_end_filter=None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    failed_cooldown_cutoff_override: Optional[datetime] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    policy = KNOWLEDGE_POLICY_REGISTRY[k_type]
    journey_exp_cutoff = eval_time - timedelta(days=active_settings.journey_max_window_days)
    stale_cutoff = eval_time - timedelta(
        minutes=active_settings.knowledge_processing_stale_timeout_minutes
    )
    cooldown_cutoff = failed_cooldown_cutoff_override or (
        eval_time - timedelta(minutes=active_settings.knowledge_failed_retry_cooldown_minutes)
    )
    max_failures = active_settings.knowledge_max_consecutive_failures

    if k_type == KnowledgeType.MERCHANT_SUMMARY:
        return await discover_eligible_merchant_summary_candidates(
            session,
            eval_time=eval_time,
            watched_domains=policy.watched_domains,
            prerequisite_targets=policy.prerequisite_targets,
            journey_expiration_cutoff=journey_exp_cutoff,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            limit=limit,
            merchant_id_filter=entity_id_filter,
        )
    if k_type == KnowledgeType.SHOPPER_BEHAVIOUR:
        return await discover_eligible_shopper_behaviour_candidates(
            session,
            eval_time=eval_time,
            watched_domains=policy.watched_domains,
            prerequisite_targets=policy.prerequisite_targets,
            journey_expiration_cutoff=journey_exp_cutoff,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            limit=limit,
            shopper_id_filter=entity_id_filter,
        )
    if k_type == KnowledgeType.CAMPAIGN_SUMMARY:
        return await discover_eligible_campaign_summary_candidates(
            session,
            eval_time=eval_time,
            watched_domains=policy.watched_domains,
            journey_expiration_cutoff=journey_exp_cutoff,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            limit=limit,
            campaign_id_filter=entity_id_filter,
            start_date=start_date,
            end_date=end_date,
        )
    if k_type == KnowledgeType.SHOPPER_JOURNEY:
        return await discover_eligible_shopper_journey_candidates(
            session,
            eval_time=eval_time,
            prerequisite_targets=policy.prerequisite_targets,
            journey_expiration_cutoff=journey_exp_cutoff,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            limit=limit,
            journey_id_filter=entity_id_filter,
            start_date=start_date,
            end_date=end_date,
        )
    if k_type == KnowledgeType.MERCHANT_PERFORMANCE:
        return await discover_eligible_merchant_performance_candidates(
            session,
            eval_time=eval_time,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            limit=limit,
            merchant_id_filter=entity_id_filter,
            period_start_filter=period_start_filter,
            period_end_filter=period_end_filter,
            start_date=start_date,
            end_date=end_date,
        )
    if k_type == KnowledgeType.PLATFORM_PERFORMANCE:
        return await discover_eligible_platform_performance_candidates(
            session,
            eval_time=eval_time,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            limit=limit,
            period_start_filter=period_start_filter,
            period_end_filter=period_end_filter,
            start_date=start_date,
            end_date=end_date,
        )
    raise ValueError(f"Unsupported knowledge type: {k_type}")


async def discover_knowledge_work_items(
    session: AsyncSession,
    *,
    knowledge_types: Optional[Iterable[str | KnowledgeType]] = None,
    batch_size: Optional[int] = None,
    max_batches: Optional[int] = None,
    as_of: Optional[datetime] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    failed_cooldown_cutoff_override: Optional[datetime] = None,
    limit_override: Optional[int] = None,
    active_settings: Optional[Settings] = None,
) -> list[KnowledgeWorkItem]:
    """Discover eligible knowledge items using fair round-robin scheduling across types
    with unused-capacity redistribution up to batch_size * max_batches (or limit_override).
    """
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date})")

    cfg = active_settings or global_settings
    resolved_types, resolved_batch_size, resolved_max_batches, _ = validate_knowledge_execution_params(
        knowledge_types=knowledge_types,
        batch_size=batch_size,
        max_batches=max_batches,
        active_settings=cfg,
    )
    eval_time = _normalize_eval_time(as_of)
    total_capacity = limit_override if limit_override is not None else (resolved_batch_size * resolved_max_batches)
    if total_capacity < 1:
        raise ValueError(f"total_capacity must be >= 1, got {total_capacity}")

    per_type_queues: list[list[KnowledgeWorkItem]] = []
    for kt in resolved_types:
        candidates = await _query_candidates_for_type(
            session,
            kt,
            eval_time=eval_time,
            limit=total_capacity,
            active_settings=cfg,
            start_date=start_date,
            end_date=end_date,
            failed_cooldown_cutoff_override=failed_cooldown_cutoff_override,
        )
        per_type_queues.append([_candidate_to_work_item(c) for c in candidates])

    selected: list[KnowledgeWorkItem] = []
    seen_point_ids: set[uuid.UUID] = set()
    indices = [0] * len(per_type_queues)

    while len(selected) < total_capacity:
        progressed = False
        for q_idx, queue in enumerate(per_type_queues):
            while indices[q_idx] < len(queue):
                item = queue[indices[q_idx]]
                indices[q_idx] += 1
                if item.point_id in seen_point_ids:
                    continue
                seen_point_ids.add(item.point_id)
                selected.append(item)
                progressed = True
                break
            if len(selected) >= total_capacity:
                break
        if not progressed:
            break

    return selected


def chunk_work_items_into_batches(
    work_items: list[KnowledgeWorkItem],
    batch_size: int,
    max_batches: Optional[int] = None,
) -> list[list[KnowledgeWorkItem]]:
    """Partition discovered work items into bounded batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    batches = [
        work_items[i : i + batch_size]
        for i in range(0, len(work_items), batch_size)
    ]
    if max_batches is not None:
        return batches[:max_batches]
    return batches


def serialize_work_item_ref(item: KnowledgeWorkItem) -> dict[str, object]:
    """Serialize a KnowledgeWorkItem into a minimal XCom-safe dictionary (zero PII/facts/summaries)."""
    return {
        "knowledge_type": item.knowledge_type.value,
        "entity_id": str(item.entity_id) if item.entity_id is not None else None,
        "merchant_id": str(item.merchant_id) if item.merchant_id is not None else None,
        "period_start": item.period_start.isoformat() if item.period_start is not None else None,
        "period_end": item.period_end.isoformat() if item.period_end is not None else None,
        "is_current": item.is_current,
        "source_watermark": item.source_watermark.isoformat() if item.source_watermark is not None else None,
        "as_of": item.as_of.isoformat() if item.as_of is not None else None,
    }


def serialize_work_batches(batches: list[list[KnowledgeWorkItem]]) -> list[str]:
    """Serialize work batches into compact JSON strings safe for Airflow XCom."""
    return [
        json.dumps([serialize_work_item_ref(item) for item in batch], separators=(",", ":"))
        for batch in batches
        if batch
    ]


def deserialize_work_batch(batch_payload: str) -> list[KnowledgeWorkItem]:
    """Parse a serialized XCom batch JSON payload back into validated KnowledgeWorkItems."""
    raw = json.loads(batch_payload)
    if not isinstance(raw, list):
        raise ValueError("Batch payload must decode to a JSON array of work item references")
    return [KnowledgeWorkItem.model_validate(entry) for entry in raw]


async def _revalidate_work_item_under_lock(
    session: AsyncSession,
    work_item: KnowledgeWorkItem,
    active_settings: Settings,
    *,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    revalidation_eval_time: Optional[datetime] = None,
    failed_cooldown_cutoff_override: Optional[datetime] = None,
) -> Optional[KnowledgeWorkItem]:
    """Revalidate item eligibility, prerequisite readiness, retry eligibility, and selection
    boundaries under point lock using actual current evaluation time.
    """
    eval_time = _normalize_eval_time(revalidation_eval_time)
    candidates = await _query_candidates_for_type(
        session,
        work_item.knowledge_type,
        eval_time=eval_time,
        limit=1,
        active_settings=active_settings,
        entity_id_filter=work_item.entity_id,
        period_start_filter=work_item.period_start,
        period_end_filter=work_item.period_end,
        start_date=start_date,
        end_date=end_date,
        failed_cooldown_cutoff_override=failed_cooldown_cutoff_override,
    )
    if not candidates:
        return None
    return _candidate_to_work_item(candidates[0])


def _build_batch_llm_provider(
    active_settings: Settings,
    http_client: httpx.AsyncClient,
) -> LLMProvider:
    if active_settings.llm_provider.lower().strip() == "groq":
        limiter = RedisSlidingWindowRateLimiter(
            redis_url=active_settings.redis_url,
            key_prefix=active_settings.redis_rate_limit_key_prefix,
            requests_per_minute=active_settings.groq_requests_per_minute,
            tokens_per_minute=active_settings.groq_tokens_per_minute,
            wait_timeout_seconds=active_settings.groq_rate_limit_wait_timeout_seconds,
        )
        return GroqLLMProvider(
            api_key=active_settings.groq_api_key,
            model=active_settings.groq_model,
            base_url=active_settings.groq_base_url,
            timeout_seconds=active_settings.llm_request_timeout_seconds,
            max_retries=active_settings.llm_max_retries,
            initial_delay_seconds=active_settings.llm_retry_initial_delay_seconds,
            backoff_factor=active_settings.llm_retry_backoff_factor,
            max_retry_delay_seconds=active_settings.groq_max_retry_delay_seconds,
            estimated_output_tokens=active_settings.groq_estimated_output_tokens,
            client=http_client,
            rate_limiter=limiter,
        )
    return get_llm_provider(active_settings)


async def _execute_work_item_with_lock(
    work_item: KnowledgeWorkItem,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    lock_engine: AsyncEngine,
    qdrant_repo: KnowledgeRepository,
    llm_provider: LLMProvider,
    embedding_provider: EmbeddingProvider,
    active_settings: Settings,
    shared_guards: tuple[int, ...] = KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
    revalidation_start_date: Optional[date] = None,
    revalidation_end_date: Optional[date] = None,
    revalidation_eval_time: Optional[datetime] = None,
    failed_cooldown_cutoff_override: Optional[datetime] = None,
) -> tuple[KnowledgeGenerationResult, bool]:
    """Acquire per-point advisory lock (with fixed shared-guard order), revalidate, and generate."""
    point_id = work_item.point_id
    try:
        async with try_advisory_lock(
            knowledge_point_lock_id(point_id),
            f"knowledge_point:{point_id}",
            shared_guards=shared_guards,
            lock_engine=lock_engine,
        ):
            async with session_factory() as check_session:
                validated_item = await _revalidate_work_item_under_lock(
                    check_session,
                    work_item,
                    active_settings,
                    start_date=revalidation_start_date,
                    end_date=revalidation_end_date,
                    revalidation_eval_time=revalidation_eval_time,
                    failed_cooldown_cutoff_override=failed_cooldown_cutoff_override,
                )

            if validated_item is None:
                return (
                    KnowledgeGenerationResult(
                        point_id=point_id,
                        knowledge_type=work_item.knowledge_type,
                        status=KnowledgeStatus.SUCCESS,
                        source_watermark=work_item.source_watermark,
                        skipped=True,
                    ),
                    False,
                )

            result = await generate_knowledge_item(
                work_item=validated_item,
                session_factory=session_factory,
                qdrant_repo=qdrant_repo,
                llm_provider=llm_provider,
                embedding_provider=embedding_provider,
                ensure_qdrant_collection=False,
            )
            return result, False

    except AdvisoryLockError as exc:
        logger.info("Skipping contended knowledge point %s: %s", point_id, exc)
        return (
            KnowledgeGenerationResult(
                point_id=point_id,
                knowledge_type=work_item.knowledge_type,
                status=KnowledgeStatus.PENDING,
                error_message=str(exc),
                skipped=True,
            ),
            True,
        )


async def _run_knowledge_batch_impl(
    work_items: list[KnowledgeWorkItem],
    *,
    max_concurrency: Optional[int] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
    shared_guards: tuple[int, ...] = KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
    revalidation_start_date: Optional[date] = None,
    revalidation_end_date: Optional[date] = None,
    revalidation_eval_time: Optional[datetime] = None,
    failed_cooldown_cutoff_override: Optional[datetime] = None,
    preflight_qdrant: bool = True,
) -> KnowledgeBatchExecutionSummary:
    """Shared internal batch runner; callers outside outer workflow locks must keep full shared_guards."""
    started_monotonic = time.monotonic()
    cfg = active_settings or global_settings
    _, _, _, resolved_concurrency = validate_knowledge_execution_params(
        max_concurrency=max_concurrency,
        active_settings=cfg,
    )

    if not work_items:
        return KnowledgeBatchExecutionSummary(
            total_items=0,
            succeeded=0,
            failed=0,
            skipped_stale_or_fresh=0,
            skipped_locked=0,
            duration_seconds=0.0,
            point_ids=[],
        )

    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    owns_qdrant = qdrant_repo is None
    owns_llm = llm_provider is None
    http_client: Optional[httpx.AsyncClient] = None
    active_qdrant = qdrant_repo
    active_llm = llm_provider
    active_embedding = embedding_provider or get_embedding_provider(cfg)

    try:
        if active_qdrant is None:
            active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

        if active_llm is None:
            http_client = httpx.AsyncClient(timeout=cfg.llm_request_timeout_seconds)
            active_llm = _build_batch_llm_provider(cfg, http_client)

        if preflight_qdrant:
            await active_qdrant.ensure_collection(vector_size=active_embedding.dimension)

        semaphore = asyncio.Semaphore(resolved_concurrency)
        systemic_abort_event = asyncio.Event()
        first_systemic_error: Optional[tuple[str, str]] = None

        async def _worker(item: KnowledgeWorkItem) -> Optional[tuple[KnowledgeGenerationResult, bool]]:
            nonlocal first_systemic_error
            if systemic_abort_event.is_set():
                return None

            async with semaphore:
                if systemic_abort_event.is_set():
                    return None

                result, was_locked = await _execute_work_item_with_lock(
                    item,
                    session_factory=active_session_factory,
                    lock_engine=active_lock_engine,
                    qdrant_repo=active_qdrant,
                    llm_provider=active_llm,
                    embedding_provider=active_embedding,
                    active_settings=cfg,
                    shared_guards=shared_guards,
                    revalidation_start_date=revalidation_start_date,
                    revalidation_end_date=revalidation_end_date,
                    revalidation_eval_time=revalidation_eval_time,
                    failed_cooldown_cutoff_override=failed_cooldown_cutoff_override,
                )
                if (
                    result.status == KnowledgeStatus.FAILED
                    and result.error_type in _SYSTEMIC_ERROR_TYPE_NAMES
                ):
                    if first_systemic_error is None:
                        first_systemic_error = (
                            result.error_type or "SystemicError",
                            result.error_message or "Systemic knowledge generation failure",
                        )
                    systemic_abort_event.set()
                return result, was_locked

        raw_outcomes = await asyncio.gather(*(_worker(item) for item in work_items))

        if first_systemic_error is not None:
            err_type, err_msg = first_systemic_error
            raise SystemicKnowledgeBatchError(
                f"Batch aborted on systemic failure ({err_type}): {err_msg}"
            )

        succeeded = 0
        failed = 0
        skipped_stale_or_fresh = 0
        skipped_locked = 0
        processed_ids: list[str] = []

        for outcome in raw_outcomes:
            if outcome is None:
                continue
            res, was_locked = outcome
            processed_ids.append(str(res.point_id))
            if res.skipped:
                if was_locked:
                    skipped_locked += 1
                else:
                    skipped_stale_or_fresh += 1
            elif res.status == KnowledgeStatus.SUCCESS:
                succeeded += 1
            elif res.status == KnowledgeStatus.FAILED:
                failed += 1

        duration_s = round(time.monotonic() - started_monotonic, 3)
        summary = KnowledgeBatchExecutionSummary(
            total_items=len(work_items),
            succeeded=succeeded,
            failed=failed,
            skipped_stale_or_fresh=skipped_stale_or_fresh,
            skipped_locked=skipped_locked,
            duration_seconds=duration_s,
            point_ids=processed_ids,
        )
        logger.info(
            "Knowledge batch completed: total=%d succeeded=%d failed=%d skipped_fresh=%d skipped_locked=%d duration_s=%.3f",
            summary.total_items,
            summary.succeeded,
            summary.failed,
            summary.skipped_stale_or_fresh,
            summary.skipped_locked,
            summary.duration_seconds,
        )
        return summary

    finally:
        if owns_llm and active_llm is not None:
            try:
                await active_llm.aclose()
            except Exception:
                logger.warning("Failed closing batch LLM provider.", exc_info=True)
        if http_client is not None:
            try:
                await http_client.aclose()
            except Exception:
                logger.warning("Failed closing batch HTTP client.", exc_info=True)
        if owns_qdrant and active_qdrant is not None:
            try:
                await active_qdrant.client.close()
            except Exception:
                logger.warning("Failed closing batch Qdrant client.", exc_info=True)


async def run_knowledge_batch(
    work_items: list[KnowledgeWorkItem],
    *,
    max_concurrency: Optional[int] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeBatchExecutionSummary:
    """Execute a bounded batch of knowledge work items reusing shared providers and enforcing
    distributed rate limits, per-point advisory locks, post-lock revalidation, and cause-based
    systemic error classification.
    """
    return await _run_knowledge_batch_impl(
        work_items,
        max_concurrency=max_concurrency,
        session_factory=session_factory,
        lock_engine=lock_engine,
        qdrant_repo=qdrant_repo,
        llm_provider=llm_provider,
        embedding_provider=embedding_provider,
        active_settings=active_settings,
        shared_guards=KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
    )


async def run_incremental_knowledge_pipeline(
    *,
    knowledge_types: Optional[Iterable[str | KnowledgeType]] = None,
    batch_size: Optional[int] = None,
    max_batches: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    as_of: Optional[datetime] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
) -> list[KnowledgeBatchExecutionSummary]:
    """Convenience single-invocation incremental runner guarded by LOCK_KNOWLEDGE_INCREMENTAL."""
    cfg = active_settings or global_settings
    resolved_types, resolved_batch_size, resolved_max_batches, resolved_concurrency = (
        validate_knowledge_execution_params(
            knowledge_types=knowledge_types,
            batch_size=batch_size,
            max_batches=max_batches,
            max_concurrency=max_concurrency,
            active_settings=cfg,
        )
    )
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    async with try_advisory_lock(
        LOCK_KNOWLEDGE_INCREMENTAL,
        "incremental_knowledge_pipeline",
        shared_guards=KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
        lock_engine=active_lock_engine,
    ):
        async with active_session_factory() as session:
            work_items = await discover_knowledge_work_items(
                session,
                knowledge_types=resolved_types,
                batch_size=resolved_batch_size,
                max_batches=resolved_max_batches,
                as_of=as_of,
                active_settings=cfg,
            )

        batches = chunk_work_items_into_batches(
            work_items, resolved_batch_size, max_batches=resolved_max_batches
        )
        summaries: list[KnowledgeBatchExecutionSummary] = []
        for batch in batches:
            summary = await run_knowledge_batch(
                batch,
                max_concurrency=resolved_concurrency,
                session_factory=active_session_factory,
                lock_engine=active_lock_engine,
                qdrant_repo=qdrant_repo,
                llm_provider=llm_provider,
                embedding_provider=embedding_provider,
                active_settings=cfg,
            )
            summaries.append(summary)
        return summaries
