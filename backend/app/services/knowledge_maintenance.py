import asyncio
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import time
from typing import Any, Iterable, Literal, Optional
import uuid

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ai.embedding import EmbeddingConfigurationError, EmbeddingProvider, get_embedding_provider
from app.ai.llm import LLMProvider
from app.ai.prompts.summarization import KNOWLEDGE_PROMPT_VERSION
from app.config.settings import Settings, settings as global_settings
from app.data_access.knowledge import (
    audit_knowledge_scope_status,
    discover_reindex_candidates_for_type,
    get_knowledge_processing_state,
    get_latest_cutover_migration,
    get_unresolved_knowledge_migration,
    inspect_authoritative_point_record,
    invalidate_legacy_embedding_audits,
    upsert_knowledge_processing_state,
)
from app.data_access.qdrant import KnowledgeRepository, KnowledgeRepositoryError, get_qdrant_client
from app.db.locks import (
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_KNOWLEDGE_MAINTENANCE,
    try_advisory_lock,
)
import app.db.session as db_session_mod
from app.models.knowledge import (
    KnowledgeMaintenanceRun,
    KnowledgeMigrationItem,
    KnowledgeMigrationRun,
    KnowledgeProcessingState,
)
from app.schemas.knowledge import (
    KNOWLEDGE_SCHEMA_VERSION,
    KnowledgeAccessScope,
    KnowledgeQdrantPayload,
    KnowledgeStatus,
    KnowledgeType,
    KnowledgeWorkItem,
)
from app.services.embedding import embed_knowledge_summary
from app.services.knowledge import record_knowledge_success
from app.services.knowledge_generator import (
    KNOWLEDGE_TYPE_REGISTRY,
    _dispatch_fact_builder,
    generate_knowledge_item,
    is_systemic_knowledge_exception,
)
from app.services.knowledge_incremental import (
    CANONICAL_KNOWLEDGE_DISCOVERY_ORDER,
    KNOWLEDGE_POLICY_REGISTRY,
    SystemicKnowledgeBatchError,
    _build_batch_llm_provider,
    _candidate_to_work_item,
    _normalize_eval_time,
    _query_candidates_for_type,
    _run_knowledge_batch_impl,
    discover_knowledge_work_items,
    validate_active_knowledge_target_ready,
    validate_knowledge_execution_params,
)
from app.services.summarization import generate_knowledge_summary_with_provenance

logger = logging.getLogger(__name__)

VALID_REINDEX_REASONS: tuple[str, ...] = (
    "version_mismatch",
    "embedding",
    "schema",
    "prompt",
    "force",
    "historical_correction",
)


class KnowledgeReindexSummary(BaseModel):
    """Structured outcome for targeted and checkpointed knowledge re-indexing."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool
    reason: str
    run_id: Optional[str] = None
    checkpoint_cutoff_at: Optional[datetime] = None
    knowledge_types: list[str]
    active_schema_version: int
    active_prompt_version: str
    active_embedding_model: str
    batches_executed: int
    candidate_count: int
    total_dispatched: int
    succeeded: int
    failed: int
    skipped_stale_or_fresh: int
    skipped_locked: int
    discovery_exhausted: bool
    corpus_complete: bool
    stopped_reason: str
    remaining_eligible_count: int
    deferred_retry_count: int
    exhausted_failed_count: int
    processing_count: int
    blocked_unready_count: int
    point_ids: list[str]
    duration_seconds: float


class KnowledgeReconciliationSummary(BaseModel):
    """Structured PG <-> Qdrant reconciliation report with explicit classification."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool
    collection_name: str
    scanned_kps_count: int
    scanned_qdrant_count: int
    missing_point_ids: list[str]
    untracked_point_ids: list[str]
    recoverable_state_inconsistency_ids: list[str]
    metadata_drift_ids: list[str]
    critical_auth_mismatch_ids: list[str]
    genuine_orphan_ids: list[str]
    repaired_count: int
    deleted_orphan_count: int
    failed_repair_count: int
    duration_seconds: float


class KnowledgeMigrationSummary(BaseModel):
    """Structured blue-green embedding migration lifecycle outcome."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool
    migration_id: Optional[str] = None
    alias_name: str
    source_collection: str
    target_collection: str
    previous_collection_backup: Optional[str] = None
    target_embedding_model: str
    target_embedding_dimension: int
    target_distance_metric: str
    target_schema_version: int
    target_prompt_version: str
    status: str
    total_items: int
    pending_count: int
    succeeded_count: int
    failed_count: int
    reembedded_in_run: int
    regenerated_in_run: int
    stale_source_count: int
    orphan_count: int
    backup_verified_points: Optional[int] = None
    duration_seconds: float
    last_error: Optional[str] = None


def _resolve_target_versions(
    *,
    active_settings: Settings,
    embedding_provider: Optional[EmbeddingProvider],
) -> tuple[int, str, str, int]:
    schema_v = KNOWLEDGE_SCHEMA_VERSION
    prompt_v = KNOWLEDGE_PROMPT_VERSION
    if embedding_provider is not None:
        return schema_v, prompt_v, embedding_provider.model_name, embedding_provider.dimension
    model_name = active_settings.embedding_model
    dim = active_settings.embedding_dimension
    return schema_v, prompt_v, model_name, dim


def _validate_embedding_provider_compatibility(
    embedding_provider: EmbeddingProvider,
    active_settings: Settings,
) -> None:
    if (
        active_settings.embedding_provider.lower().strip() == "fastembed"
        and active_settings.embedding_model == embedding_provider.model_name
        and active_settings.embedding_dimension != embedding_provider.dimension
    ):
        raise EmbeddingConfigurationError(
            f"Configured embedding_dimension ({active_settings.embedding_dimension}) does not match "
            f"resolved model '{embedding_provider.model_name}' dimension ({embedding_provider.dimension})."
        )


def _compute_reindex_scope_hash(
    *,
    reason: str,
    knowledge_types: tuple[KnowledgeType, ...],
    start_date: Optional[date],
    end_date: Optional[date],
    merchant_id: Optional[uuid.UUID],
    point_ids: Optional[set[uuid.UUID]],
) -> tuple[str, dict[str, Any]]:
    scope = {
        "reason": reason,
        "knowledge_types": [kt.value for kt in knowledge_types],
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": end_date.isoformat() if end_date else None,
        "merchant_id": str(merchant_id) if merchant_id else None,
        "point_ids": sorted(str(pid) for pid in point_ids) if point_ids else None,
    }
    encoded = json.dumps(scope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest(), scope


async def _collect_reindex_remaining_audit(
    session: AsyncSession,
    *,
    resolved_types: tuple[KnowledgeType, ...],
    reason: str,
    eval_time: datetime,
    active_settings: Settings,
    active_schema_version: int,
    active_prompt_version: str,
    active_embedding_model: str,
    checkpoint_cutoff_at: Optional[datetime],
    merchant_id: Optional[uuid.UUID],
    start_date: Optional[date],
    end_date: Optional[date],
    point_ids_filter: Optional[set[uuid.UUID]],
) -> dict[str, int]:
    journey_exp_cutoff = eval_time - timedelta(days=active_settings.journey_max_window_days)
    stale_cutoff = eval_time - timedelta(
        minutes=active_settings.knowledge_processing_stale_timeout_minutes
    )
    cooldown_cutoff = eval_time - timedelta(
        minutes=active_settings.knowledge_failed_retry_cooldown_minutes
    )
    max_failures = active_settings.knowledge_max_consecutive_failures

    remaining_eligible = 0
    deferred = 0
    exhausted = 0
    processing = 0
    blocked = 0

    for kt in resolved_types:
        policy = KNOWLEDGE_POLICY_REGISTRY[kt]
        candidates = await discover_reindex_candidates_for_type(
            session,
            knowledge_type=kt,
            reason=reason,
            eval_time=eval_time,
            watched_domains=policy.watched_domains,
            prerequisite_targets=policy.prerequisite_targets,
            journey_expiration_cutoff=journey_exp_cutoff,
            stale_processing_cutoff=stale_cutoff,
            failed_cooldown_cutoff=cooldown_cutoff,
            max_consecutive_failures=max_failures,
            active_schema_version=active_schema_version,
            active_prompt_version=active_prompt_version,
            active_embedding_model=active_embedding_model,
            limit=5000,
            checkpoint_cutoff_at=checkpoint_cutoff_at,
            merchant_id_filter=merchant_id,
            start_date=start_date,
            end_date=end_date,
            point_ids_filter=point_ids_filter,
        )
        remaining_eligible += len(candidates)

        if merchant_id is None and point_ids_filter is None:
            counts = await audit_knowledge_scope_status(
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
            deferred += counts.deferred_retry_count
            exhausted += counts.exhausted_failed_count
            processing += counts.processing_count
            blocked += counts.blocked_unready_count

    return {
        "remaining_eligible_count": remaining_eligible,
        "deferred_retry_count": deferred,
        "exhausted_failed_count": exhausted,
        "processing_count": processing,
        "blocked_unready_count": blocked,
    }


async def run_knowledge_reindex(
    *,
    reason: str = "version_mismatch",
    knowledge_types: Optional[Iterable[str | KnowledgeType]] = None,
    point_ids: Optional[Iterable[uuid.UUID | str]] = None,
    merchant_id: Optional[uuid.UUID] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    batch_size: Optional[int] = None,
    max_batches: Optional[int] = None,
    max_items: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    resume_run_id: Optional[uuid.UUID] = None,
    dry_run: bool = True,
    apply: bool = False,
    evaluation_time: Optional[datetime] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeReindexSummary:
    """Explicit operator-triggered re-indexing supporting version mismatch, forced checkpointed
    regeneration, and targeted historical corrections.
    """
    if reason not in VALID_REINDEX_REASONS:
        raise ValueError(f"Unsupported reindex reason: {reason!r}. Expected one of {VALID_REINDEX_REASONS}")
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date})")
    if max_batches is not None and max_batches < 1:
        raise ValueError(f"max_batches must be >= 1 when set, got {max_batches}")
    if max_items is not None and max_items < 1:
        raise ValueError(f"max_items must be >= 1 when set, got {max_items}")

    effective_dry_run = dry_run and not apply
    cfg = active_settings or global_settings
    resolved_types, resolved_batch_size, _, resolved_concurrency = validate_knowledge_execution_params(
        knowledge_types=knowledge_types,
        batch_size=batch_size,
        max_concurrency=max_concurrency,
        active_settings=cfg,
    )
    point_ids_filter: Optional[set[uuid.UUID]] = None
    if point_ids is not None:
        point_ids_filter = {p if isinstance(p, uuid.UUID) else uuid.UUID(str(p).strip()) for p in point_ids}

    started_monotonic = time.monotonic()
    actual_started_at = datetime.now(timezone.utc)
    eval_time = _normalize_eval_time(evaluation_time)
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    active_schema_v, active_prompt_v, active_emb_model, _ = _resolve_target_versions(
        active_settings=cfg,
        embedding_provider=embedding_provider,
    )
    scope_hash, scope_json = _compute_reindex_scope_hash(
        reason=reason,
        knowledge_types=resolved_types,
        start_date=start_date,
        end_date=end_date,
        merchant_id=merchant_id,
        point_ids=point_ids_filter,
    )

    if effective_dry_run:
        checkpoint_cutoff: Optional[datetime] = actual_started_at - timedelta(microseconds=1)
        run_id_str: Optional[str] = str(resume_run_id) if resume_run_id else None
        async with active_session_factory() as sess:
            if resume_run_id is not None:
                existing_run = await sess.get(KnowledgeMaintenanceRun, resume_run_id)
                if existing_run is None:
                    raise ValueError(f"Maintenance run '{resume_run_id}' not found.")
                if existing_run.scope_hash != scope_hash:
                    raise ValueError("Resume run scope does not match requested parameters.")
                checkpoint_cutoff = existing_run.checkpoint_cutoff_at
            elif reason in ("force", "historical_correction"):
                partial_run = (
                    await sess.execute(
                        select(KnowledgeMaintenanceRun)
                        .where(
                            KnowledgeMaintenanceRun.scope_hash == scope_hash,
                            KnowledgeMaintenanceRun.status.in_(["PARTIAL", "RUNNING"]),
                        )
                        .order_by(KnowledgeMaintenanceRun.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if partial_run is not None:
                    run_id_str = str(partial_run.run_id)
                    checkpoint_cutoff = partial_run.checkpoint_cutoff_at

            audit = await _collect_reindex_remaining_audit(
                sess,
                resolved_types=resolved_types,
                reason=reason,
                eval_time=eval_time,
                active_settings=cfg,
                active_schema_version=active_schema_v,
                active_prompt_version=active_prompt_v,
                active_embedding_model=active_emb_model,
                checkpoint_cutoff_at=checkpoint_cutoff if reason in ("force", "historical_correction") else None,
                merchant_id=merchant_id,
                start_date=start_date,
                end_date=end_date,
                point_ids_filter=point_ids_filter,
            )
            sample_ids: list[str] = []
            for kt in resolved_types:
                policy = KNOWLEDGE_POLICY_REGISTRY[kt]
                cands = await discover_reindex_candidates_for_type(
                    sess,
                    knowledge_type=kt,
                    reason=reason,
                    eval_time=eval_time,
                    watched_domains=policy.watched_domains,
                    prerequisite_targets=policy.prerequisite_targets,
                    journey_expiration_cutoff=eval_time - timedelta(days=cfg.journey_max_window_days),
                    stale_processing_cutoff=eval_time - timedelta(minutes=cfg.knowledge_processing_stale_timeout_minutes),
                    failed_cooldown_cutoff=eval_time - timedelta(minutes=cfg.knowledge_failed_retry_cooldown_minutes),
                    max_consecutive_failures=cfg.knowledge_max_consecutive_failures,
                    active_schema_version=active_schema_v,
                    active_prompt_version=active_prompt_v,
                    active_embedding_model=active_emb_model,
                    limit=resolved_batch_size,
                    checkpoint_cutoff_at=checkpoint_cutoff if reason in ("force", "historical_correction") else None,
                    merchant_id_filter=merchant_id,
                    start_date=start_date,
                    end_date=end_date,
                    point_ids_filter=point_ids_filter,
                )
                sample_ids.extend(str(_candidate_to_work_item(c).point_id) for c in cands)
                if len(sample_ids) >= resolved_batch_size:
                    sample_ids = sample_ids[:resolved_batch_size]
                    break

        return KnowledgeReindexSummary(
            dry_run=True,
            reason=reason,
            run_id=run_id_str,
            checkpoint_cutoff_at=checkpoint_cutoff if reason in ("force", "historical_correction") else None,
            knowledge_types=[kt.value for kt in resolved_types],
            active_schema_version=active_schema_v,
            active_prompt_version=active_prompt_v,
            active_embedding_model=active_emb_model,
            batches_executed=0,
            candidate_count=audit["remaining_eligible_count"],
            total_dispatched=0,
            succeeded=0,
            failed=0,
            skipped_stale_or_fresh=0,
            skipped_locked=0,
            discovery_exhausted=audit["remaining_eligible_count"] == 0,
            corpus_complete=(
                audit["remaining_eligible_count"] == 0
                and audit["deferred_retry_count"] == 0
                and audit["exhausted_failed_count"] == 0
                and audit["processing_count"] == 0
                and audit["blocked_unready_count"] == 0
            ),
            stopped_reason="dry_run_preview",
            remaining_eligible_count=audit["remaining_eligible_count"],
            deferred_retry_count=audit["deferred_retry_count"],
            exhausted_failed_count=audit["exhausted_failed_count"],
            processing_count=audit["processing_count"],
            blocked_unready_count=audit["blocked_unready_count"],
            point_ids=sample_ids,
            duration_seconds=round(time.monotonic() - started_monotonic, 3),
        )

    owns_qdrant = qdrant_repo is None
    owns_llm = llm_provider is None
    http_client: Optional[httpx.AsyncClient] = None
    active_qdrant = qdrant_repo
    active_llm = llm_provider
    active_embedding = embedding_provider or get_embedding_provider(cfg)
    _validate_embedding_provider_compatibility(active_embedding, cfg)
    active_emb_model = active_embedding.model_name

    async with try_advisory_lock(
        LOCK_KNOWLEDGE_MAINTENANCE,
        "knowledge_reindex",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
        lock_engine=active_lock_engine,
    ):
        run_obj: Optional[KnowledgeMaintenanceRun] = None
        try:
            if active_qdrant is None:
                active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

            async with active_session_factory() as preflight_sess:
                await validate_active_knowledge_target_ready(
                    preflight_sess,
                    alias_name=active_qdrant.collection_name,
                    embedding_model_name=active_emb_model,
                    qdrant_repo=active_qdrant,
                )

                if resume_run_id is not None:
                    run_obj = await preflight_sess.get(KnowledgeMaintenanceRun, resume_run_id)
                    if run_obj is None:
                        raise ValueError(f"Maintenance run '{resume_run_id}' not found.")
                    if run_obj.scope_hash != scope_hash:
                        raise ValueError("Resume run scope does not match requested parameters.")
                    if run_obj.status == "COMPLETED":
                        raise ValueError(f"Maintenance run '{resume_run_id}' is already COMPLETED.")
                    run_obj.status = "RUNNING"
                else:
                    if reason in ("force", "historical_correction"):
                        run_obj = (
                            await preflight_sess.execute(
                                select(KnowledgeMaintenanceRun)
                                .where(
                                    KnowledgeMaintenanceRun.scope_hash == scope_hash,
                                    KnowledgeMaintenanceRun.status.in_(["PARTIAL", "FAILED"]),
                                )
                                .order_by(KnowledgeMaintenanceRun.created_at.desc())
                                .limit(1)
                            )
                        ).scalar_one_or_none()
                    if run_obj is not None:
                        run_obj.status = "RUNNING"
                    else:
                        run_obj = KnowledgeMaintenanceRun(
                            run_id=uuid.uuid4(),
                            operation="reindex",
                            reason=reason,
                            scope_hash=scope_hash,
                            scope_json=scope_json,
                            checkpoint_cutoff_at=actual_started_at - timedelta(microseconds=1),
                            status="RUNNING",
                        )
                        preflight_sess.add(run_obj)
                await preflight_sess.commit()

            checkpoint_cutoff_at = run_obj.checkpoint_cutoff_at
            use_cutoff = checkpoint_cutoff_at if reason in ("force", "historical_correction") else None
            normal_cooldown = eval_time - timedelta(minutes=cfg.knowledge_failed_retry_cooldown_minutes)
            effective_cooldown = min(normal_cooldown, actual_started_at - timedelta(microseconds=1))

            await active_qdrant.ensure_collection(vector_size=active_embedding.dimension)

            batches_executed = 0
            total_dispatched = 0
            succeeded = 0
            failed = 0
            skipped_stale_or_fresh = 0
            skipped_locked = 0
            dispatched_ids: list[str] = []
            contended_ids: set[uuid.UUID] = set()
            discovery_exhausted = False
            stopped_reason = "discovery_exhausted"

            async def _reindex_revalidator(sess: AsyncSession, item: KnowledgeWorkItem) -> Optional[KnowledgeWorkItem]:
                cur_eval = _normalize_eval_time(evaluation_time)
                policy = KNOWLEDGE_POLICY_REGISTRY[item.knowledge_type]
                found = await discover_reindex_candidates_for_type(
                    sess,
                    knowledge_type=item.knowledge_type,
                    reason=reason,
                    eval_time=cur_eval,
                    watched_domains=policy.watched_domains,
                    prerequisite_targets=policy.prerequisite_targets,
                    journey_expiration_cutoff=cur_eval - timedelta(days=cfg.journey_max_window_days),
                    stale_processing_cutoff=cur_eval - timedelta(minutes=cfg.knowledge_processing_stale_timeout_minutes),
                    failed_cooldown_cutoff=effective_cooldown,
                    max_consecutive_failures=cfg.knowledge_max_consecutive_failures,
                    active_schema_version=active_schema_v,
                    active_prompt_version=active_prompt_v,
                    active_embedding_model=active_emb_model,
                    limit=1,
                    checkpoint_cutoff_at=use_cutoff,
                    merchant_id_filter=merchant_id,
                    start_date=start_date,
                    end_date=end_date,
                    point_ids_filter={item.point_id},
                )
                return _candidate_to_work_item(found[0]) if found else None

            while True:
                if max_batches is not None and batches_executed >= max_batches:
                    stopped_reason = "max_batches_reached"
                    break
                if max_items is not None and total_dispatched >= max_items:
                    stopped_reason = "max_items_reached"
                    break

                remaining_budget = (max_items - total_dispatched) if max_items is not None else resolved_batch_size
                target_limit = min(resolved_batch_size, remaining_budget)
                fetch_limit = target_limit + len(contended_ids)

                per_type_queues: list[list[KnowledgeWorkItem]] = []
                async with active_session_factory() as disc_sess:
                    for kt in resolved_types:
                        policy = KNOWLEDGE_POLICY_REGISTRY[kt]
                        cands = await discover_reindex_candidates_for_type(
                            disc_sess,
                            knowledge_type=kt,
                            reason=reason,
                            eval_time=eval_time,
                            watched_domains=policy.watched_domains,
                            prerequisite_targets=policy.prerequisite_targets,
                            journey_expiration_cutoff=eval_time - timedelta(days=cfg.journey_max_window_days),
                            stale_processing_cutoff=eval_time - timedelta(minutes=cfg.knowledge_processing_stale_timeout_minutes),
                            failed_cooldown_cutoff=effective_cooldown,
                            max_consecutive_failures=cfg.knowledge_max_consecutive_failures,
                            active_schema_version=active_schema_v,
                            active_prompt_version=active_prompt_v,
                            active_embedding_model=active_emb_model,
                            limit=fetch_limit,
                            checkpoint_cutoff_at=use_cutoff,
                            merchant_id_filter=merchant_id,
                            start_date=start_date,
                            end_date=end_date,
                            point_ids_filter=point_ids_filter,
                        )
                        per_type_queues.append([_candidate_to_work_item(c) for c in cands])

                # Fair round-robin selection across requested types
                raw_batch: list[KnowledgeWorkItem] = []
                seen_pids: set[uuid.UUID] = set()
                idxs = [0] * len(per_type_queues)
                while len(raw_batch) < fetch_limit:
                    progressed = False
                    for q_idx, queue in enumerate(per_type_queues):
                        while idxs[q_idx] < len(queue):
                            item = queue[idxs[q_idx]]
                            idxs[q_idx] += 1
                            if item.point_id in seen_pids:
                                continue
                            seen_pids.add(item.point_id)
                            raw_batch.append(item)
                            progressed = True
                            break
                        if len(raw_batch) >= fetch_limit:
                            break
                    if not progressed:
                        break

                if not raw_batch:
                    discovery_exhausted = True
                    stopped_reason = "discovery_exhausted"
                    break

                batch_items = [i for i in raw_batch if i.point_id not in contended_ids][:target_limit]
                if not batch_items:
                    stopped_reason = "deferred_lock_contention"
                    break

                if active_llm is None:
                    http_client = httpx.AsyncClient(timeout=cfg.llm_request_timeout_seconds)
                    active_llm = _build_batch_llm_provider(cfg, http_client)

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
                    preflight_qdrant=False,
                    validate_active_target=False,
                    custom_revalidator=_reindex_revalidator,
                )

                batches_executed += 1
                total_dispatched += batch_summary.total_items
                succeeded += batch_summary.succeeded
                failed += batch_summary.failed
                skipped_stale_or_fresh += batch_summary.skipped_stale_or_fresh
                skipped_locked += batch_summary.skipped_locked
                dispatched_ids.extend(batch_summary.point_ids)

                if (
                    batch_summary.skipped_locked > 0
                    and batch_summary.succeeded == 0
                    and batch_summary.failed == 0
                    and batch_summary.skipped_stale_or_fresh == 0
                ):
                    for pid_str in batch_summary.point_ids:
                        contended_ids.add(uuid.UUID(pid_str))

            audit_eval = _normalize_eval_time(evaluation_time)
            async with active_session_factory() as audit_sess:
                audit = await _collect_reindex_remaining_audit(
                    audit_sess,
                    resolved_types=resolved_types,
                    reason=reason,
                    eval_time=audit_eval,
                    active_settings=cfg,
                    active_schema_version=active_schema_v,
                    active_prompt_version=active_prompt_v,
                    active_embedding_model=active_emb_model,
                    checkpoint_cutoff_at=use_cutoff,
                    merchant_id=merchant_id,
                    start_date=start_date,
                    end_date=end_date,
                    point_ids_filter=point_ids_filter,
                )

            corpus_complete = (
                discovery_exhausted
                and failed == 0
                and audit["remaining_eligible_count"] == 0
                and audit["deferred_retry_count"] == 0
                and audit["exhausted_failed_count"] == 0
                and audit["processing_count"] == 0
                and audit["blocked_unready_count"] == 0
            )

            async with active_session_factory() as done_sess:
                stored_run = await done_sess.get(KnowledgeMaintenanceRun, run_obj.run_id)
                if stored_run is not None:
                    stored_run.batches_executed += batches_executed
                    stored_run.succeeded_count += succeeded
                    stored_run.failed_count += failed
                    stored_run.deferred_count = (
                        audit["deferred_retry_count"] + audit["exhausted_failed_count"] + audit["blocked_unready_count"]
                    )
                    stored_run.status = "COMPLETED" if corpus_complete else "PARTIAL"
                    if corpus_complete:
                        stored_run.completed_at = datetime.now(timezone.utc)
                    await done_sess.commit()

            return KnowledgeReindexSummary(
                dry_run=False,
                reason=reason,
                run_id=str(run_obj.run_id),
                checkpoint_cutoff_at=use_cutoff,
                knowledge_types=[kt.value for kt in resolved_types],
                active_schema_version=active_schema_v,
                active_prompt_version=active_prompt_v,
                active_embedding_model=active_emb_model,
                batches_executed=batches_executed,
                candidate_count=total_dispatched + audit["remaining_eligible_count"],
                total_dispatched=total_dispatched,
                succeeded=succeeded,
                failed=failed,
                skipped_stale_or_fresh=skipped_stale_or_fresh,
                skipped_locked=skipped_locked,
                discovery_exhausted=discovery_exhausted,
                corpus_complete=corpus_complete,
                stopped_reason=stopped_reason,
                remaining_eligible_count=audit["remaining_eligible_count"],
                deferred_retry_count=audit["deferred_retry_count"],
                exhausted_failed_count=audit["exhausted_failed_count"],
                processing_count=audit["processing_count"],
                blocked_unready_count=audit["blocked_unready_count"],
                point_ids=dispatched_ids,
                duration_seconds=round(time.monotonic() - started_monotonic, 3),
            )
        except Exception as exc:
            if run_obj is not None:
                try:
                    async with active_session_factory() as err_sess:
                        stored_run = await err_sess.get(KnowledgeMaintenanceRun, run_obj.run_id)
                        if stored_run is not None:
                            stored_run.status = "FAILED"
                            stored_run.last_error = str(exc)
                            await err_sess.commit()
                except Exception:
                    logger.warning("Failed updating maintenance run failure status.", exc_info=True)
            raise
        finally:
            if owns_llm and active_llm is not None:
                try:
                    await active_llm.aclose()
                except Exception:
                    logger.warning("Failed closing reindex LLM provider.", exc_info=True)
            if http_client is not None:
                try:
                    await http_client.aclose()
                except Exception:
                    logger.warning("Failed closing reindex HTTP client.", exc_info=True)
            if owns_qdrant and active_qdrant is not None:
                try:
                    await active_qdrant.client.close()
                except Exception:
                    logger.warning("Failed closing reindex Qdrant client.", exc_info=True)


async def reconcile_knowledge_corpus(
    *,
    knowledge_types: Optional[Iterable[str | KnowledgeType]] = None,
    merchant_id: Optional[uuid.UUID] = None,
    page_size: int = 100,
    max_concurrency: Optional[int] = None,
    repair_missing: bool = False,
    repair_drift: bool = False,
    delete_orphans: bool = False,
    confirm_delete_orphans: bool = False,
    dry_run: bool = True,
    apply: bool = False,
    evaluation_time: Optional[datetime] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeReconciliationSummary:
    """Inspect and optionally reconcile PostgreSQL KnowledgeProcessingState against Qdrant."""
    if page_size < 1 or page_size > 500:
        raise ValueError(f"page_size must be between 1 and 500, got {page_size}")

    effective_dry_run = dry_run and not apply
    if not effective_dry_run and delete_orphans and not confirm_delete_orphans:
        raise ValueError(
            "Deleting orphaned Qdrant points requires explicit confirm_delete_orphans=True confirmation."
        )

    cfg = active_settings or global_settings
    resolved_types, _, _, resolved_concurrency = validate_knowledge_execution_params(
        knowledge_types=knowledge_types,
        max_concurrency=max_concurrency,
        active_settings=cfg,
    )
    type_values = {kt.value for kt in resolved_types}
    eval_time = _normalize_eval_time(evaluation_time)
    started_monotonic = time.monotonic()
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    owns_qdrant = qdrant_repo is None
    owns_llm = llm_provider is None
    http_client: Optional[httpx.AsyncClient] = None
    active_qdrant = qdrant_repo
    active_llm = llm_provider
    active_embedding = embedding_provider

    try:
        if active_qdrant is None:
            active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

        async def _scan() -> dict[str, Any]:
            scanned_kps = 0
            scanned_qdrant = 0
            missing_ids: list[str] = []
            untracked_ids: list[str] = []
            recoverable_ids: list[str] = []
            drift_ids: list[str] = []
            auth_mismatch_ids: list[str] = []
            orphan_ids: list[str] = []
            repair_items_map: dict[uuid.UUID, KnowledgeWorkItem] = {}
            recoverable_records: dict[uuid.UUID, dict[str, Any]] = {}

            # Phase A: Bounded keyset scan of PostgreSQL SUCCESS KPS rows -> check Qdrant existence
            last_pid: Optional[uuid.UUID] = None
            while True:
                async with active_session_factory() as sess:
                    stmt = select(KnowledgeProcessingState).where(
                        KnowledgeProcessingState.status == KnowledgeStatus.SUCCESS.value,
                        KnowledgeProcessingState.knowledge_type.in_(type_values),
                    )
                    if merchant_id is not None:
                        stmt = stmt.where(KnowledgeProcessingState.merchant_id == merchant_id)
                    if last_pid is not None:
                        stmt = stmt.where(KnowledgeProcessingState.point_id > last_pid)
                    stmt = stmt.order_by(KnowledgeProcessingState.point_id.asc()).limit(page_size)
                    rows = list((await sess.scalars(stmt)).all())
                if not rows:
                    break
                last_pid = rows[-1].point_id
                scanned_kps += len(rows)

                q_found = await active_qdrant.retrieve_knowledge_points_batch(
                    [r.point_id for r in rows],
                    with_payload=False,
                    with_vectors=False,
                )
                for row in rows:
                    if str(row.point_id) not in q_found:
                        missing_ids.append(str(row.point_id))
                        repair_items_map[row.point_id] = KnowledgeWorkItem(
                            knowledge_type=KnowledgeType(row.knowledge_type),
                            entity_id=row.entity_id,
                            merchant_id=row.merchant_id,
                            period_start=row.period_start,
                            period_end=row.period_end,
                            is_current=row.is_current,
                            source_watermark=row.source_watermark,
                            as_of=eval_time,
                        )

            # Phase B: Bounded Qdrant scroll -> validate against PG domain sources & KPS
            q_offset: Optional[Any] = None
            while True:
                page, next_offset = await active_qdrant.scroll_knowledge_points(
                    limit=page_size,
                    offset=q_offset,
                    with_payload=True,
                    with_vectors=False,
                )
                if not page:
                    break

                filtered_page = []
                for entry in page:
                    pl = entry.get("payload") or {}
                    kt_str = pl.get("knowledge_type")
                    if kt_str is not None and kt_str not in type_values:
                        continue
                    if merchant_id is not None and pl.get("merchant_id") != str(merchant_id):
                        continue
                    filtered_page.append(entry)

                scanned_qdrant += len(filtered_page)
                async with active_session_factory() as sess:
                    for entry in filtered_page:
                        try:
                            pid = uuid.UUID(entry["point_id"])
                        except ValueError:
                            orphan_ids.append(entry["point_id"])
                            continue
                        kps_row = await get_knowledge_processing_state(sess, pid)
                        verdict = await inspect_authoritative_point_record(
                            sess,
                            point_id=pid,
                            payload=entry.get("payload"),
                            kps_row=kps_row,
                            eval_time=eval_time,
                        )
                        issue = verdict.get("issue")
                        if issue == "genuine_orphan":
                            orphan_ids.append(str(pid))
                        elif issue == "critical_auth_mismatch":
                            auth_mismatch_ids.append(str(pid))
                            repair_items_map[pid] = KnowledgeWorkItem(
                                knowledge_type=KnowledgeType(verdict["knowledge_type"]),
                                entity_id=verdict.get("entity_id"),
                                merchant_id=verdict.get("merchant_id"),
                                period_start=verdict.get("period_start"),
                                period_end=verdict.get("period_end"),
                                is_current=verdict.get("is_current"),
                                as_of=eval_time,
                            )
                        elif issue == "untracked_point":
                            untracked_ids.append(str(pid))
                            recoverable_records[pid] = {"verdict": verdict, "payload": entry.get("payload") or {}}
                        elif issue == "metadata_drift":
                            drift_ids.append(str(pid))
                            repair_items_map[pid] = KnowledgeWorkItem(
                                knowledge_type=KnowledgeType(verdict["knowledge_type"]),
                                entity_id=verdict.get("entity_id"),
                                merchant_id=verdict.get("merchant_id"),
                                period_start=verdict.get("period_start"),
                                period_end=verdict.get("period_end"),
                                is_current=verdict.get("is_current"),
                                as_of=eval_time,
                            )
                        elif issue == "recoverable_state_inconsistency":
                            recoverable_ids.append(str(pid))
                            recoverable_records[pid] = {"verdict": verdict, "payload": entry.get("payload") or {}}

                if next_offset is None:
                    break
                q_offset = next_offset

            return {
                "scanned_kps": scanned_kps,
                "scanned_qdrant": scanned_qdrant,
                "missing_ids": missing_ids,
                "untracked_ids": untracked_ids,
                "recoverable_ids": recoverable_ids,
                "drift_ids": drift_ids,
                "auth_mismatch_ids": auth_mismatch_ids,
                "orphan_ids": orphan_ids,
                "repair_items_map": repair_items_map,
                "recoverable_records": recoverable_records,
            }

        if effective_dry_run:
            scan = await _scan()
            return KnowledgeReconciliationSummary(
                dry_run=True,
                collection_name=active_qdrant.collection_name,
                scanned_kps_count=scan["scanned_kps"],
                scanned_qdrant_count=scan["scanned_qdrant"],
                missing_point_ids=scan["missing_ids"],
                untracked_point_ids=scan["untracked_ids"],
                recoverable_state_inconsistency_ids=scan["recoverable_ids"],
                metadata_drift_ids=scan["drift_ids"],
                critical_auth_mismatch_ids=scan["auth_mismatch_ids"],
                genuine_orphan_ids=scan["orphan_ids"],
                repaired_count=0,
                deleted_orphan_count=0,
                failed_repair_count=0,
                duration_seconds=round(time.monotonic() - started_monotonic, 3),
            )

        repaired_count = 0
        deleted_orphan_count = 0
        failed_repair_count = 0

        async with try_advisory_lock(
            LOCK_KNOWLEDGE_MAINTENANCE,
            "knowledge_reconcile",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=active_lock_engine,
        ):
            async with active_session_factory() as check_sess:
                resolved_emb_model = (
                    active_embedding.model_name if active_embedding is not None else cfg.embedding_model
                )
                await validate_active_knowledge_target_ready(
                    check_sess,
                    alias_name=active_qdrant.collection_name,
                    embedding_model_name=resolved_emb_model,
                    qdrant_repo=active_qdrant,
                )

            scan = await _scan()
            items_to_regenerate: list[KnowledgeWorkItem] = []
            if repair_missing:
                for pid_str in scan["missing_ids"]:
                    pid = uuid.UUID(pid_str)
                    if pid in scan["repair_items_map"]:
                        items_to_regenerate.append(scan["repair_items_map"][pid])
            if repair_drift:
                for pid_str in scan["auth_mismatch_ids"] + scan["drift_ids"]:
                    pid = uuid.UUID(pid_str)
                    if pid in scan["repair_items_map"] and all(x.point_id != pid for x in items_to_regenerate):
                        items_to_regenerate.append(scan["repair_items_map"][pid])

            # Sync ledger for valid untracked or recoverable Qdrant points without calling LLM
            if (repair_missing or repair_drift) and scan["recoverable_records"]:
                async with active_session_factory() as sync_sess:
                    for pid, rec_info in scan["recoverable_records"].items():
                        pl = rec_info["payload"]
                        v = rec_info["verdict"]
                        k_type = v["knowledge_type"]
                        entity_type = KNOWLEDGE_TYPE_REGISTRY[KnowledgeType(k_type)]["entity_type"]
                        await record_knowledge_success(
                            sync_sess,
                            point_id=pid,
                            knowledge_type=k_type,
                            entity_type=entity_type,
                            entity_id=v.get("entity_id"),
                            merchant_id=v.get("merchant_id"),
                            period_start=v.get("period_start"),
                            period_end=v.get("period_end"),
                            is_current=bool(v.get("is_current")),
                            schema_version=int(pl.get("schema_version") or 1),
                            prompt_version=pl.get("prompt_version"),
                            llm_provider=pl.get("llm_provider"),
                            llm_model=pl.get("llm_model"),
                            embedding_model=pl.get("embedding_model"),
                        )
                        repaired_count += 1
                    await sync_sess.commit()

            if items_to_regenerate:
                if active_embedding is None:
                    active_embedding = get_embedding_provider(cfg)
                _validate_embedding_provider_compatibility(active_embedding, cfg)
                await active_qdrant.ensure_collection(vector_size=active_embedding.dimension)
                if active_llm is None:
                    http_client = httpx.AsyncClient(timeout=cfg.llm_request_timeout_seconds)
                    active_llm = _build_batch_llm_provider(cfg, http_client)

                async def _always_ready_revalidator(sess: AsyncSession, item: KnowledgeWorkItem) -> Optional[KnowledgeWorkItem]:
                    return item

                for idx in range(0, len(items_to_regenerate), resolved_concurrency):
                    chunk = items_to_regenerate[idx : idx + resolved_concurrency]
                    batch_summary = await _run_knowledge_batch_impl(
                        chunk,
                        max_concurrency=resolved_concurrency,
                        session_factory=active_session_factory,
                        lock_engine=active_lock_engine,
                        qdrant_repo=active_qdrant,
                        llm_provider=active_llm,
                        embedding_provider=active_embedding,
                        active_settings=cfg,
                        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
                        preflight_qdrant=False,
                        validate_active_target=False,
                        custom_revalidator=_always_ready_revalidator,
                    )
                    repaired_count += batch_summary.succeeded
                    failed_repair_count += batch_summary.failed

            if delete_orphans and confirm_delete_orphans and scan["orphan_ids"]:
                confirmed_orphans: list[str] = []
                async with active_session_factory() as verify_sess:
                    for oid in scan["orphan_ids"]:
                        try:
                            pid = uuid.UUID(oid)
                        except ValueError:
                            confirmed_orphans.append(oid)
                            continue
                        pt = await active_qdrant.get_knowledge_point(pid)
                        if pt is None:
                            continue
                        kps_row = await get_knowledge_processing_state(verify_sess, pid)
                        verdict = await inspect_authoritative_point_record(
                            verify_sess,
                            point_id=pid,
                            payload=pt.get("payload"),
                            kps_row=kps_row,
                            eval_time=eval_time,
                        )
                        if verdict.get("issue") == "genuine_orphan":
                            confirmed_orphans.append(oid)

                if confirmed_orphans:
                    deleted_orphan_count = await active_qdrant.delete_knowledge_points_batch(confirmed_orphans)
                    async with active_session_factory() as audit_sess:
                        for oid in confirmed_orphans:
                            try:
                                pid = uuid.UUID(oid)
                            except ValueError:
                                continue
                            kps_row = await get_knowledge_processing_state(audit_sess, pid)
                            if kps_row is not None:
                                # Preserve KPS audit history while marking Qdrant orphan deleted
                                kps_row.status = KnowledgeStatus.FAILED.value
                                kps_row.last_error = "ORPHAN_RECONCILED_DELETED"
                                kps_row.is_current = False
                        await audit_sess.commit()

            if repaired_count > 0 or deleted_orphan_count > 0:
                async with active_session_factory() as inv_sess:
                    await invalidate_legacy_embedding_audits(inv_sess, active_qdrant.collection_name)
                    await inv_sess.commit()

            return KnowledgeReconciliationSummary(
                dry_run=False,
                collection_name=active_qdrant.collection_name,
                scanned_kps_count=scan["scanned_kps"],
                scanned_qdrant_count=scan["scanned_qdrant"],
                missing_point_ids=scan["missing_ids"],
                untracked_point_ids=scan["untracked_ids"],
                recoverable_state_inconsistency_ids=scan["recoverable_ids"],
                metadata_drift_ids=scan["drift_ids"],
                critical_auth_mismatch_ids=scan["auth_mismatch_ids"],
                genuine_orphan_ids=scan["orphan_ids"],
                repaired_count=repaired_count,
                deleted_orphan_count=deleted_orphan_count,
                failed_repair_count=failed_repair_count,
                duration_seconds=round(time.monotonic() - started_monotonic, 3),
            )
    finally:
        if owns_llm and active_llm is not None:
            try:
                await active_llm.aclose()
            except Exception:
                logger.warning("Failed closing reconcile LLM provider.", exc_info=True)
        if http_client is not None:
            try:
                await http_client.aclose()
            except Exception:
                logger.warning("Failed closing reconcile HTTP client.", exc_info=True)
        if owns_qdrant and active_qdrant is not None:
            try:
                await active_qdrant.client.close()
            except Exception:
                logger.warning("Failed closing reconcile Qdrant client.", exc_info=True)


_VALID_DISTANCE_METRICS = {
    "cosine": "Cosine",
    "dot": "Dot",
    "euclid": "Euclid",
    "manhattan": "Manhattan",
}


def _normalize_distance_metric(metric: str) -> str:
    cleaned = metric.strip().lower()
    if cleaned not in _VALID_DISTANCE_METRICS:
        raise ValueError(
            f"Unsupported Qdrant distance metric '{metric}'. Supported: {list(_VALID_DISTANCE_METRICS.values())}"
        )
    return _VALID_DISTANCE_METRICS[cleaned]


def _resolve_migration_embedding_provider(
    *,
    cfg: Settings,
    target_embedding_model: Optional[str],
    target_embedding_dimension: Optional[int],
    embedding_provider: Optional[EmbeddingProvider],
) -> EmbeddingProvider:
    if embedding_provider is not None:
        if (
            target_embedding_model is not None
            and embedding_provider.model_name != target_embedding_model
        ):
            raise EmbeddingConfigurationError(
                f"Provided embedding_provider model '{embedding_provider.model_name}' does not match "
                f"requested target_embedding_model '{target_embedding_model}'."
            )
        if (
            target_embedding_dimension is not None
            and embedding_provider.dimension != target_embedding_dimension
        ):
            raise EmbeddingConfigurationError(
                f"Provided embedding_provider dimension ({embedding_provider.dimension}) does not match "
                f"requested target_embedding_dimension ({target_embedding_dimension})."
            )
        return embedding_provider

    model_name = target_embedding_model or cfg.embedding_model
    updates: dict[str, Any] = {"embedding_model": model_name}
    if target_embedding_dimension is not None:
        updates["embedding_dimension"] = target_embedding_dimension
    target_cfg = cfg.model_copy(update=updates)
    resolved = get_embedding_provider(target_cfg)
    if (
        target_embedding_dimension is not None
        and resolved.dimension != target_embedding_dimension
    ):
        raise EmbeddingConfigurationError(
            f"Requested target_embedding_dimension ({target_embedding_dimension}) does not match "
            f"resolved model '{resolved.model_name}' dimension ({resolved.dimension})."
        )
    return resolved


def _parse_optional_iso_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


def _snapshot_kps_onto_migration_item(
    mig_item: KnowledgeMigrationItem,
    kps: KnowledgeProcessingState,
) -> None:
    mig_item.prev_status = kps.status
    mig_item.prev_source_watermark = kps.source_watermark
    mig_item.prev_last_generated_at = kps.last_generated_at
    mig_item.prev_schema_version = kps.schema_version
    mig_item.prev_prompt_version = kps.prompt_version
    mig_item.prev_llm_provider = kps.llm_provider
    mig_item.prev_llm_model = kps.llm_model
    mig_item.prev_embedding_model = kps.embedding_model


async def _evaluate_migration_corpus_freshness(
    session: AsyncSession,
    *,
    mig_run: KnowledgeMigrationRun,
    target_repo: KnowledgeRepository,
    eval_time: datetime,
    active_settings: Settings,
) -> dict[str, Any]:
    """Validate source freshness, target completeness, critical metadata, and genuine orphans."""
    mig_items = list(
        (
            await session.scalars(
                select(KnowledgeMigrationItem)
                .where(KnowledgeMigrationItem.migration_id == mig_run.migration_id)
                .order_by(KnowledgeMigrationItem.point_id.asc())
            )
        ).all()
    )
    kps_rows = list(
        (
            await session.scalars(
                select(KnowledgeProcessingState).where(
                    KnowledgeProcessingState.status == KnowledgeStatus.SUCCESS.value
                )
            )
        ).all()
    )
    kps_by_pid = {row.point_id: row for row in kps_rows}
    mig_by_pid = {item.point_id: item for item in mig_items}

    pending_count = sum(1 for i in mig_items if i.status == "PENDING")
    succeeded_count = sum(1 for i in mig_items if i.status == "SUCCESS")
    failed_count = sum(1 for i in mig_items if i.status == "FAILED")

    stale_source_ids: list[uuid.UUID] = []
    missing_from_migration_ids: list[uuid.UUID] = []
    orphan_ids: list[uuid.UUID] = []
    missing_in_target_ids: list[uuid.UUID] = []
    auth_or_metadata_error_ids: list[uuid.UUID] = []

    for pid, kps in kps_by_pid.items():
        mig_item = mig_by_pid.get(pid)
        if mig_item is None:
            missing_from_migration_ids.append(pid)
            stale_source_ids.append(pid)
            continue
        if mig_item.status == "SUCCESS":
            kps_ahead = (
                (
                    kps.last_generated_at is not None
                    and mig_item.target_generated_at is not None
                    and kps.last_generated_at > mig_item.target_generated_at
                )
                or (
                    kps.source_watermark is not None
                    and (
                        mig_item.target_source_watermark is None
                        or kps.source_watermark > mig_item.target_source_watermark
                    )
                )
            )
            if kps_ahead:
                stale_source_ids.append(pid)
                continue

        verdict = await inspect_authoritative_point_record(
            session,
            point_id=pid,
            payload=None,
            kps_row=kps,
            eval_time=eval_time,
        )
        if verdict.get("issue") == "genuine_orphan":
            orphan_ids.append(pid)
            continue

        stale_cands = await _query_candidates_for_type(
            session,
            KnowledgeType(kps.knowledge_type),
            eval_time=eval_time,
            limit=1,
            active_settings=active_settings,
            entity_id_filter=kps.entity_id,
            period_start_filter=kps.period_start,
            period_end_filter=kps.period_end,
        )
        if stale_cands:
            cand = stale_cands[0]
            target_is_behind = (
                mig_item.status != "SUCCESS"
                or bool(cand.is_current) != bool(mig_item.is_current)
                or (
                    cand.source_watermark is not None
                    and (
                        mig_item.target_source_watermark is None
                        or cand.source_watermark > mig_item.target_source_watermark
                    )
                )
            )
            if target_is_behind and pid not in stale_source_ids:
                stale_source_ids.append(pid)

    success_items = [item for item in mig_items if item.status == "SUCCESS"]
    for idx in range(0, len(success_items), 100):
        chunk = success_items[idx : idx + 100]
        found = await target_repo.retrieve_knowledge_points_batch(
            [item.point_id for item in chunk],
            with_payload=True,
            with_vectors=False,
        )
        for item in chunk:
            entry = found.get(str(item.point_id))
            if entry is None:
                missing_in_target_ids.append(item.point_id)
                continue
            pl = entry.get("payload") or {}
            expected_scope = (
                KnowledgeAccessScope.INTERNAL.value
                if item.knowledge_type == KnowledgeType.PLATFORM_PERFORMANCE.value
                else KnowledgeAccessScope.MERCHANT.value
            )
            expected_mid = str(item.merchant_id) if item.merchant_id is not None else None
            actual_mid = str(pl.get("merchant_id")) if pl.get("merchant_id") is not None else None
            if (
                str(pl.get("point_id") or "") != str(item.point_id)
                or pl.get("knowledge_type") != item.knowledge_type
                or bool(pl.get("is_current")) != bool(item.is_current)
                or str(pl.get("access_scope") or "").upper() != expected_scope
                or actual_mid != expected_mid
                or pl.get("embedding_model") != item.target_embedding_model
                or pl.get("schema_version") != item.target_schema_version
                or pl.get("prompt_version") != item.target_prompt_version
            ):
                auth_or_metadata_error_ids.append(item.point_id)

    return {
        "total_items": len(mig_items),
        "pending_count": pending_count,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
        "stale_source_ids": stale_source_ids,
        "missing_from_migration_ids": missing_from_migration_ids,
        "orphan_ids": orphan_ids,
        "missing_in_target_ids": missing_in_target_ids,
        "auth_or_metadata_error_ids": auth_or_metadata_error_ids,
    }


def _migration_run_to_summary(
    mig_run: KnowledgeMigrationRun,
    *,
    dry_run: bool,
    total_items: int,
    pending_count: int,
    succeeded_count: int,
    failed_count: int,
    reembedded_in_run: int = 0,
    regenerated_in_run: int = 0,
    stale_source_count: int = 0,
    orphan_count: int = 0,
    backup_verified_points: Optional[int] = None,
    duration_seconds: float = 0.0,
) -> KnowledgeMigrationSummary:
    return KnowledgeMigrationSummary(
        dry_run=dry_run,
        migration_id=str(mig_run.migration_id),
        alias_name=mig_run.alias_name,
        source_collection=mig_run.source_collection,
        target_collection=mig_run.target_collection,
        previous_collection_backup=mig_run.previous_collection_backup,
        target_embedding_model=mig_run.target_embedding_model,
        target_embedding_dimension=mig_run.target_embedding_dimension,
        target_distance_metric=mig_run.target_distance_metric,
        target_schema_version=mig_run.target_schema_version,
        target_prompt_version=mig_run.target_prompt_version,
        status=mig_run.status,
        total_items=total_items,
        pending_count=pending_count,
        succeeded_count=succeeded_count,
        failed_count=failed_count,
        reembedded_in_run=reembedded_in_run,
        regenerated_in_run=regenerated_in_run,
        stale_source_count=stale_source_count,
        orphan_count=orphan_count,
        backup_verified_points=backup_verified_points,
        duration_seconds=duration_seconds,
        last_error=mig_run.last_error,
    )


async def run_knowledge_embedding_migration(
    *,
    migration_id: Optional[uuid.UUID] = None,
    target_embedding_model: Optional[str] = None,
    target_embedding_dimension: Optional[int] = None,
    target_distance_metric: str = "Cosine",
    target_collection_name: Optional[str] = None,
    reembed_only: bool = False,
    batch_size: int = 25,
    max_batches: Optional[int] = None,
    max_items: Optional[int] = None,
    max_concurrency: Optional[int] = None,
    dry_run: bool = True,
    apply: bool = False,
    evaluation_time: Optional[datetime] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    llm_provider: Optional[LLMProvider] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeMigrationSummary:
    """Build and backfill a replacement Qdrant collection without altering active cutover state.

    Never performs automatic cutover; cutover must be explicitly triggered afterwards.
    Preserves active KnowledgeProcessingState and original summary provenance during re-embedding.
    """
    if batch_size < 1 or batch_size > 200:
        raise ValueError(f"batch_size must be between 1 and 200, got {batch_size}")
    if max_batches is not None and max_batches < 1:
        raise ValueError(f"max_batches must be >= 1, got {max_batches}")
    if max_items is not None and max_items < 1:
        raise ValueError(f"max_items must be >= 1, got {max_items}")

    effective_dry_run = dry_run and not apply
    normalized_metric = _normalize_distance_metric(target_distance_metric)
    cfg = active_settings or global_settings
    _, _, _, resolved_concurrency = validate_knowledge_execution_params(
        max_concurrency=max_concurrency,
        active_settings=cfg,
    )
    eval_time = _normalize_eval_time(evaluation_time)
    started_monotonic = time.monotonic()
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    owns_qdrant = qdrant_repo is None
    owns_llm = llm_provider is None
    http_client: Optional[httpx.AsyncClient] = None
    active_qdrant = qdrant_repo
    active_llm = llm_provider

    try:
        if active_qdrant is None:
            active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)
        alias_name = active_qdrant.collection_name

        if migration_id is None:
            target_emb = _resolve_migration_embedding_provider(
                cfg=cfg,
                target_embedding_model=target_embedding_model,
                target_embedding_dimension=target_embedding_dimension,
                embedding_provider=embedding_provider,
            )
            alias_target = await active_qdrant.get_alias_target(alias_name)
            physical_exists = await active_qdrant.is_physical_collection(alias_name)
            source_collection = alias_target or (alias_name if physical_exists else alias_name)
            src_spec = await active_qdrant.get_collection_spec(source_collection)
            src_dim = src_spec[0] if src_spec is not None else cfg.embedding_dimension
            src_dist = src_spec[1] if src_spec is not None else "Cosine"

            planned_target_collection = (
                target_collection_name
                or f"{alias_name}__mig_{uuid.uuid4().hex[:8]}"
            )
            if planned_target_collection == alias_name or planned_target_collection == source_collection:
                raise ValueError(
                    f"target_collection_name '{planned_target_collection}' must differ from alias and source collection."
                )

            async with active_session_factory() as inspect_sess:
                unresolved = await get_unresolved_knowledge_migration(inspect_sess, alias_name)
                if unresolved is not None:
                    raise ValueError(
                        f"Cannot start new migration while migration '{unresolved.migration_id}' "
                        f"is in unresolved status '{unresolved.status}'."
                    )
                in_flight = await inspect_sess.scalar(
                    select(KnowledgeMigrationRun)
                    .where(
                        KnowledgeMigrationRun.alias_name == alias_name,
                        KnowledgeMigrationRun.status.in_(["PREPARING", "BACKFILLING", "READY_FOR_CUTOVER"]),
                    )
                    .limit(1)
                )
                if in_flight is not None and not effective_dry_run:
                    raise ValueError(
                        f"Existing migration '{in_flight.migration_id}' (status={in_flight.status}) is already active. "
                        f"Pass --migration-id {in_flight.migration_id} to resume or roll it back first."
                    )

                success_kps_rows = list(
                    (
                        await inspect_sess.scalars(
                            select(KnowledgeProcessingState).where(
                                KnowledgeProcessingState.status == KnowledgeStatus.SUCCESS.value
                            )
                        )
                    ).all()
                )
                src_emb_model = (
                    next((r.embedding_model for r in success_kps_rows if r.embedding_model), None)
                    or cfg.embedding_model
                )

            if effective_dry_run:
                return KnowledgeMigrationSummary(
                    dry_run=True,
                    migration_id=str(in_flight.migration_id) if in_flight is not None else None,
                    alias_name=alias_name,
                    source_collection=source_collection,
                    target_collection=planned_target_collection,
                    previous_collection_backup=None,
                    target_embedding_model=target_emb.model_name,
                    target_embedding_dimension=target_emb.dimension,
                    target_distance_metric=normalized_metric,
                    target_schema_version=KNOWLEDGE_SCHEMA_VERSION,
                    target_prompt_version=KNOWLEDGE_PROMPT_VERSION,
                    status="DRY_RUN_PREVIEW",
                    total_items=len(success_kps_rows),
                    pending_count=len(success_kps_rows),
                    succeeded_count=0,
                    failed_count=0,
                    reembedded_in_run=0,
                    regenerated_in_run=0,
                    stale_source_count=0,
                    orphan_count=0,
                    duration_seconds=round(time.monotonic() - started_monotonic, 3),
                )
        else:
            async with active_session_factory() as load_sess:
                existing_run = await load_sess.get(KnowledgeMigrationRun, migration_id)
                if existing_run is None:
                    raise ValueError(f"KnowledgeMigrationRun '{migration_id}' not found.")
                if effective_dry_run:
                    target_repo_preview = KnowledgeRepository(
                        client=active_qdrant.client,
                        settings=cfg,
                        collection_name=existing_run.target_collection,
                    )
                    audit = await _evaluate_migration_corpus_freshness(
                        load_sess,
                        mig_run=existing_run,
                        target_repo=target_repo_preview,
                        eval_time=eval_time,
                        active_settings=cfg,
                    )
                    return _migration_run_to_summary(
                        existing_run,
                        dry_run=True,
                        total_items=audit["total_items"],
                        pending_count=audit["pending_count"],
                        succeeded_count=audit["succeeded_count"],
                        failed_count=audit["failed_count"],
                        stale_source_count=len(audit["stale_source_ids"]),
                        orphan_count=len(audit["orphan_ids"]),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )
                if existing_run.status not in ("PREPARING", "BACKFILLING", "READY_FOR_CUTOVER", "FAILED"):
                    raise ValueError(
                        f"Migration '{migration_id}' is in status '{existing_run.status}' and cannot be backfilled."
                    )
                target_emb = _resolve_migration_embedding_provider(
                    cfg=cfg,
                    target_embedding_model=existing_run.target_embedding_model,
                    target_embedding_dimension=existing_run.target_embedding_dimension,
                    embedding_provider=embedding_provider,
                )

        # Apply mode under workflow-level maintenance lock
        async with try_advisory_lock(
            LOCK_KNOWLEDGE_MAINTENANCE,
            "knowledge_embedding_migration",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=active_lock_engine,
        ):
            async with active_session_factory() as prep_sess:
                if migration_id is None:
                    mig_run = KnowledgeMigrationRun(
                        migration_id=uuid.uuid4(),
                        alias_name=alias_name,
                        source_collection=source_collection,
                        target_collection=planned_target_collection,
                        source_embedding_model=src_emb_model,
                        source_embedding_dimension=src_dim,
                        source_distance_metric=src_dist,
                        target_embedding_model=target_emb.model_name,
                        target_embedding_dimension=target_emb.dimension,
                        target_distance_metric=normalized_metric,
                        target_schema_version=KNOWLEDGE_SCHEMA_VERSION,
                        target_prompt_version=KNOWLEDGE_PROMPT_VERSION,
                        status="PREPARING",
                    )
                    prep_sess.add(mig_run)
                    await prep_sess.flush()
                else:
                    mig_run = await prep_sess.get(KnowledgeMigrationRun, migration_id)
                    if mig_run is None:
                        raise ValueError(f"KnowledgeMigrationRun '{migration_id}' not found.")

                success_rows = list(
                    (
                        await prep_sess.scalars(
                            select(KnowledgeProcessingState)
                            .where(KnowledgeProcessingState.status == KnowledgeStatus.SUCCESS.value)
                            .order_by(KnowledgeProcessingState.point_id.asc())
                        )
                    ).all()
                )
                existing_mig_items = {
                    item.point_id: item
                    for item in (
                        await prep_sess.scalars(
                            select(KnowledgeMigrationItem).where(
                                KnowledgeMigrationItem.migration_id == mig_run.migration_id
                            )
                        )
                    ).all()
                }
                for kps in success_rows:
                    mig_item = existing_mig_items.get(kps.point_id)
                    if mig_item is None:
                        new_item = KnowledgeMigrationItem(
                            migration_id=mig_run.migration_id,
                            point_id=kps.point_id,
                            knowledge_type=kps.knowledge_type,
                            entity_type=kps.entity_type,
                            entity_id=kps.entity_id,
                            merchant_id=kps.merchant_id,
                            period_start=kps.period_start,
                            period_end=kps.period_end,
                            is_current=kps.is_current,
                            status="PENDING",
                        )
                        _snapshot_kps_onto_migration_item(new_item, kps)
                        prep_sess.add(new_item)
                    elif mig_item.status == "FAILED":
                        mig_item.status = "PENDING"
                        mig_item.last_error = None
                        _snapshot_kps_onto_migration_item(mig_item, kps)
                    elif mig_item.status == "SUCCESS":
                        source_drifted = (
                            (
                                kps.last_generated_at is not None
                                and mig_item.target_generated_at is not None
                                and kps.last_generated_at > mig_item.target_generated_at
                            )
                            or (
                                kps.source_watermark is not None
                                and (
                                    mig_item.target_source_watermark is None
                                    or kps.source_watermark > mig_item.target_source_watermark
                                )
                            )
                        )
                        if not source_drifted:
                            stale_cands = await _query_candidates_for_type(
                                prep_sess,
                                KnowledgeType(kps.knowledge_type),
                                eval_time=eval_time,
                                limit=1,
                                active_settings=cfg,
                                entity_id_filter=kps.entity_id,
                                period_start_filter=kps.period_start,
                                period_end_filter=kps.period_end,
                            )
                            if stale_cands:
                                cand = stale_cands[0]
                                source_drifted = (
                                    bool(cand.is_current) != bool(mig_item.is_current)
                                    or (
                                        cand.source_watermark is not None
                                        and (
                                            mig_item.target_source_watermark is None
                                            or cand.source_watermark > mig_item.target_source_watermark
                                        )
                                    )
                                )
                        if source_drifted:
                            mig_item.status = "PENDING"
                            mig_item.last_error = None
                            _snapshot_kps_onto_migration_item(mig_item, kps)

                mig_run.status = "BACKFILLING"
                mig_run.last_error = None
                await prep_sess.commit()
                active_mig_id = mig_run.migration_id
                resolved_source_collection = mig_run.source_collection
                resolved_target_collection = mig_run.target_collection
                resolved_target_dist = mig_run.target_distance_metric

            target_repo = KnowledgeRepository(
                client=active_qdrant.client,
                settings=cfg,
                collection_name=resolved_target_collection,
            )
            source_repo = KnowledgeRepository(
                client=active_qdrant.client,
                settings=cfg,
                collection_name=resolved_source_collection,
            )
            await target_repo.ensure_physical_collection(
                resolved_target_collection,
                vector_size=target_emb.dimension,
                distance=resolved_target_dist,
            )

            source_exists = (await active_qdrant.get_collection_spec(resolved_source_collection)) is not None

            reembedded_in_run = 0
            regenerated_in_run = 0
            batches_executed = 0
            total_processed = 0

            while True:
                if max_batches is not None and batches_executed >= max_batches:
                    break
                if max_items is not None and total_processed >= max_items:
                    break

                remaining_budget = (max_items - total_processed) if max_items is not None else batch_size
                take_limit = min(batch_size, remaining_budget)

                async with active_session_factory() as fetch_sess:
                    pending_items = list(
                        (
                            await fetch_sess.scalars(
                                select(KnowledgeMigrationItem)
                                .where(
                                    KnowledgeMigrationItem.migration_id == active_mig_id,
                                    KnowledgeMigrationItem.status == "PENDING",
                                )
                                .order_by(KnowledgeMigrationItem.point_id.asc())
                                .limit(take_limit)
                            )
                        ).all()
                    )
                if not pending_items:
                    break

                existing_source_pts: dict[str, dict[str, Any]] = {}
                if source_exists:
                    existing_source_pts = await source_repo.retrieve_knowledge_points_batch(
                        [item.point_id for item in pending_items],
                        with_payload=True,
                        with_vectors=False,
                    )

                semaphore = asyncio.Semaphore(resolved_concurrency)

                async def _migrate_one(mig_item: KnowledgeMigrationItem) -> str:
                    async with semaphore:
                        pid = mig_item.point_id
                        now_ts = datetime.now(timezone.utc)
                        src_entry = existing_source_pts.get(str(pid))
                        src_pl = (src_entry or {}).get("payload") or {}
                        k_type = KnowledgeType(mig_item.knowledge_type)
                        entity_type = mig_item.entity_type

                        async with active_session_factory() as item_sess:
                            db_item = await item_sess.get(KnowledgeMigrationItem, (active_mig_id, pid))
                            if db_item is None:
                                return "FAILED"
                            db_item.attempted_at = now_ts
                            kps_row = await get_knowledge_processing_state(item_sess, pid)
                            verdict = await inspect_authoritative_point_record(
                                item_sess,
                                point_id=pid,
                                payload=src_pl if src_entry else None,
                                kps_row=kps_row,
                                eval_time=eval_time,
                            )
                            if verdict.get("issue") == "genuine_orphan":
                                db_item.status = "FAILED"
                                db_item.last_error = f"ORPHAN_ENTITY: {verdict.get('reason')}"
                                await item_sess.commit()
                                return "FAILED"

                            stale_cands = []
                            if kps_row is not None:
                                stale_cands = await _query_candidates_for_type(
                                    item_sess,
                                    k_type,
                                    eval_time=eval_time,
                                    limit=1,
                                    active_settings=cfg,
                                    entity_id_filter=kps_row.entity_id,
                                    period_start_filter=kps_row.period_start,
                                    period_end_filter=kps_row.period_end,
                                )
                            source_is_fresh = len(stale_cands) == 0
                            summary_text = str(src_pl.get("summary") or "").strip()
                            src_schema_ok = src_pl.get("schema_version") == KNOWLEDGE_SCHEMA_VERSION
                            src_prompt_ok = src_pl.get("prompt_version") == KNOWLEDGE_PROMPT_VERSION
                            can_reembed = bool(summary_text and src_schema_ok and src_prompt_ok and source_is_fresh)

                            if reembed_only and not can_reembed:
                                db_item.status = "FAILED"
                                db_item.last_error = (
                                    "Re-embed-only rejected item: missing summary, schema/prompt mismatch, or stale source."
                                )
                                await item_sess.commit()
                                return "FAILED"

                            if can_reembed:
                                preserved_is_current = bool(
                                    src_pl["is_current"]
                                    if "is_current" in src_pl
                                    else mig_item.is_current
                                )
                                preserved_schema = int(src_pl.get("schema_version") or KNOWLEDGE_SCHEMA_VERSION)
                                preserved_prompt = str(src_pl.get("prompt_version") or KNOWLEDGE_PROMPT_VERSION)
                                preserved_llm_provider = (
                                    src_pl.get("llm_provider")
                                    if src_pl.get("llm_provider") is not None
                                    else (kps_row.llm_provider if kps_row else None)
                                )
                                preserved_llm_model = (
                                    src_pl.get("llm_model")
                                    if src_pl.get("llm_model") is not None
                                    else (kps_row.llm_model if kps_row else None)
                                )
                                preserved_as_of = (
                                    _parse_optional_iso_dt(src_pl.get("as_of"))
                                    or (kps_row.last_generated_at if kps_row else None)
                                    or eval_time
                                )
                                preserved_generated_at = (
                                    _parse_optional_iso_dt(src_pl.get("generated_at"))
                                    or (kps_row.last_generated_at if kps_row else None)
                                    or eval_time
                                )
                                access_scope = (
                                    KnowledgeAccessScope.INTERNAL
                                    if k_type == KnowledgeType.PLATFORM_PERFORMANCE
                                    else KnowledgeAccessScope.MERCHANT
                                )
                                payload_obj = KnowledgeQdrantPayload(
                                    point_id=str(pid),
                                    knowledge_type=k_type.value,
                                    entity_type=entity_type,
                                    entity_id=str(mig_item.entity_id) if mig_item.entity_id else None,
                                    merchant_id=str(mig_item.merchant_id) if mig_item.merchant_id else None,
                                    shopper_id=src_pl.get("shopper_id"),
                                    campaign_id=src_pl.get("campaign_id"),
                                    journey_id=src_pl.get("journey_id"),
                                    entity_name=src_pl.get("entity_name"),
                                    as_of=preserved_as_of.isoformat(),
                                    period_start=mig_item.period_start.isoformat() if mig_item.period_start else None,
                                    period_end=mig_item.period_end.isoformat() if mig_item.period_end else None,
                                    is_current=preserved_is_current,
                                    summary=summary_text,
                                    access_scope=access_scope.value,
                                    source_references=list(src_pl.get("source_references") or []),
                                    generated_at=preserved_generated_at.isoformat(),
                                    schema_version=preserved_schema,
                                    prompt_version=preserved_prompt,
                                    llm_provider=preserved_llm_provider,
                                    llm_model=preserved_llm_model,
                                    embedding_model=target_emb.model_name,
                                )
                                src_wm = kps_row.source_watermark if kps_row else None
                                mode_used = "REEMBED"
                            else:
                                fresh_wm = (
                                    stale_cands[0].source_watermark
                                    if stale_cands
                                    else (kps_row.source_watermark if kps_row else None)
                                )
                                expected_is_current = (
                                    stale_cands[0].is_current
                                    if stale_cands
                                    else verdict.get("is_current", mig_item.is_current)
                                )
                                work_item = KnowledgeWorkItem(
                                    knowledge_type=k_type,
                                    entity_id=mig_item.entity_id,
                                    merchant_id=mig_item.merchant_id,
                                    period_start=mig_item.period_start,
                                    period_end=mig_item.period_end,
                                    as_of=eval_time,
                                    is_current=bool(expected_is_current),
                                    source_watermark=fresh_wm,
                                )
                                try:
                                    fact_payload = await _dispatch_fact_builder(item_sess, work_item, eval_time)
                                except Exception as fact_exc:
                                    db_item.status = "FAILED"
                                    db_item.last_error = f"FACT_BUILDER_ERROR: {fact_exc}"
                                    await item_sess.commit()
                                    return "FAILED"

                                nonlocal active_llm, http_client
                                if active_llm is None:
                                    http_client = httpx.AsyncClient(timeout=cfg.llm_request_timeout_seconds)
                                    active_llm = _build_batch_llm_provider(cfg, http_client)

                                try:
                                    outcome = await generate_knowledge_summary_with_provenance(
                                        fact_payload,
                                        provider=active_llm,
                                    )
                                except Exception as llm_exc:
                                    db_item.status = "FAILED"
                                    db_item.last_error = f"LLM_ERROR: {llm_exc}"
                                    await item_sess.commit()
                                    if is_systemic_knowledge_exception(llm_exc):
                                        raise
                                    return "FAILED"

                                meta = fact_payload.metadata
                                resolved_mid = meta.merchant_id or mig_item.merchant_id
                                payload_obj = KnowledgeQdrantPayload(
                                    point_id=str(pid),
                                    knowledge_type=k_type.value,
                                    entity_type=entity_type,
                                    entity_id=str(mig_item.entity_id) if mig_item.entity_id else None,
                                    merchant_id=str(resolved_mid) if resolved_mid else None,
                                    shopper_id=str(meta.shopper_id) if meta.shopper_id else None,
                                    campaign_id=str(meta.campaign_id) if meta.campaign_id else None,
                                    journey_id=str(meta.journey_id) if meta.journey_id else None,
                                    entity_name=meta.entity_name,
                                    as_of=meta.as_of.isoformat(),
                                    period_start=mig_item.period_start.isoformat() if mig_item.period_start else None,
                                    period_end=mig_item.period_end.isoformat() if mig_item.period_end else None,
                                    is_current=bool(expected_is_current),
                                    summary=outcome.summary,
                                    access_scope=meta.access_scope.value,
                                    source_references=[ref.model_dump(mode="json") for ref in meta.source_references],
                                    generated_at=now_ts.isoformat(),
                                    schema_version=KNOWLEDGE_SCHEMA_VERSION,
                                    prompt_version=outcome.prompt_version,
                                    llm_provider=outcome.llm_provider,
                                    llm_model=outcome.llm_model,
                                    embedding_model=target_emb.model_name,
                                )
                                src_wm = fresh_wm
                                preserved_as_of = meta.as_of
                                preserved_generated_at = now_ts
                                preserved_schema = KNOWLEDGE_SCHEMA_VERSION
                                preserved_prompt = outcome.prompt_version
                                preserved_llm_provider = outcome.llm_provider
                                preserved_llm_model = outcome.llm_model
                                preserved_is_current = bool(expected_is_current)
                                mode_used = "FULL_REGEN"

                        try:
                            vector = await embed_knowledge_summary(
                                payload_obj.summary,
                                provider=target_emb,
                            )
                            await target_repo.upsert_knowledge_point(
                                point_id=pid,
                                vector=vector,
                                payload=payload_obj,
                                collection_name=resolved_target_collection,
                            )
                        except Exception as vec_exc:
                            async with active_session_factory() as err_item_sess:
                                err_db = await err_item_sess.get(KnowledgeMigrationItem, (active_mig_id, pid))
                                if err_db is not None:
                                    err_db.status = "FAILED"
                                    err_db.last_error = f"VECTOR_UPSERT_ERROR: {vec_exc}"
                                    await err_item_sess.commit()
                            return "FAILED"

                        async with active_session_factory() as ok_sess:
                            ok_db = await ok_sess.get(KnowledgeMigrationItem, (active_mig_id, pid))
                            if ok_db is not None:
                                ok_db.status = "SUCCESS"
                                ok_db.mode_used = mode_used
                                ok_db.is_current = preserved_is_current
                                ok_db.target_source_watermark = src_wm
                                ok_db.target_generated_at = preserved_generated_at
                                ok_db.target_as_of = preserved_as_of
                                ok_db.target_schema_version = preserved_schema
                                ok_db.target_prompt_version = preserved_prompt
                                ok_db.target_llm_provider = preserved_llm_provider
                                ok_db.target_llm_model = preserved_llm_model
                                ok_db.target_embedding_model = target_emb.model_name
                                ok_db.last_error = None
                                ok_db.completed_at = datetime.now(timezone.utc)
                                await ok_sess.commit()
                        return mode_used

                results = await asyncio.gather(*(_migrate_one(item) for item in pending_items))
                for r in results:
                    if r == "REEMBED":
                        reembedded_in_run += 1
                    elif r == "FULL_REGEN":
                        regenerated_in_run += 1
                batches_executed += 1
                total_processed += len(pending_items)

            async with active_session_factory() as final_sess:
                mig_run = await final_sess.get(KnowledgeMigrationRun, active_mig_id)
                assert mig_run is not None
                audit = await _evaluate_migration_corpus_freshness(
                    final_sess,
                    mig_run=mig_run,
                    target_repo=target_repo,
                    eval_time=eval_time,
                    active_settings=cfg,
                )
                is_ready = (
                    audit["pending_count"] == 0
                    and audit["failed_count"] == 0
                    and len(audit["stale_source_ids"]) == 0
                    and len(audit["orphan_ids"]) == 0
                    and len(audit["missing_in_target_ids"]) == 0
                    and len(audit["auth_or_metadata_error_ids"]) == 0
                )
                mig_run.status = "READY_FOR_CUTOVER" if is_ready else "BACKFILLING"
                await final_sess.commit()

                return _migration_run_to_summary(
                    mig_run,
                    dry_run=False,
                    total_items=audit["total_items"],
                    pending_count=audit["pending_count"],
                    succeeded_count=audit["succeeded_count"],
                    failed_count=audit["failed_count"],
                    reembedded_in_run=reembedded_in_run,
                    regenerated_in_run=regenerated_in_run,
                    stale_source_count=len(audit["stale_source_ids"]),
                    orphan_count=len(audit["orphan_ids"]),
                    duration_seconds=round(time.monotonic() - started_monotonic, 3),
                )
    finally:
        if owns_llm and active_llm is not None:
            try:
                await active_llm.aclose()
            except Exception:
                logger.warning("Failed closing migration LLM provider.", exc_info=True)
        if http_client is not None:
            try:
                await http_client.aclose()
            except Exception:
                logger.warning("Failed closing migration HTTP client.", exc_info=True)
        if owns_qdrant and active_qdrant is not None:
            try:
                await active_qdrant.client.close()
            except Exception:
                logger.warning("Failed closing migration Qdrant client.", exc_info=True)


async def cutover_knowledge_embedding_migration(
    *,
    migration_id: uuid.UUID,
    confirm_destructive: bool = False,
    dry_run: bool = True,
    apply: bool = False,
    evaluation_time: Optional[datetime] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeMigrationSummary:
    """Explicitly promote a READY_FOR_CUTOVER migration via recoverable two-phase Qdrant -> PG cutover."""
    effective_dry_run = dry_run and not apply
    cfg = active_settings or global_settings
    eval_time = _normalize_eval_time(evaluation_time)
    started_monotonic = time.monotonic()
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    owns_qdrant = qdrant_repo is None
    active_qdrant = qdrant_repo
    backup_verified_points: Optional[int] = None

    try:
        if active_qdrant is None:
            active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

        async with try_advisory_lock(
            LOCK_KNOWLEDGE_MAINTENANCE,
            f"knowledge_migrate_cutover:{migration_id}",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=active_lock_engine,
        ):
            async with active_session_factory() as check_sess:
                mig_run = await check_sess.get(KnowledgeMigrationRun, migration_id)
                if mig_run is None:
                    raise ValueError(f"KnowledgeMigrationRun '{migration_id}' not found.")

                allowed_statuses = (
                    "READY_FOR_CUTOVER",
                    "CUTTING_OVER_QDRANT",
                    "CUTTING_OVER_LEDGER",
                )
                if mig_run.status == "CUTOVER_COMPLETE":
                    audit = await _evaluate_migration_corpus_freshness(
                        check_sess,
                        mig_run=mig_run,
                        target_repo=KnowledgeRepository(
                            client=active_qdrant.client,
                            settings=cfg,
                            collection_name=mig_run.target_collection,
                        ),
                        eval_time=eval_time,
                        active_settings=cfg,
                    )
                    return _migration_run_to_summary(
                        mig_run,
                        dry_run=effective_dry_run,
                        total_items=audit["total_items"],
                        pending_count=audit["pending_count"],
                        succeeded_count=audit["succeeded_count"],
                        failed_count=audit["failed_count"],
                        stale_source_count=len(audit["stale_source_ids"]),
                        orphan_count=len(audit["orphan_ids"]),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )
                if mig_run.status not in allowed_statuses:
                    raise ValueError(
                        f"Migration '{migration_id}' in status '{mig_run.status}' is not eligible for cutover."
                    )

                target_repo = KnowledgeRepository(
                    client=active_qdrant.client,
                    settings=cfg,
                    collection_name=mig_run.target_collection,
                )
                target_spec = await target_repo.get_collection_spec(mig_run.target_collection)
                if target_spec is None:
                    raise KnowledgeRepositoryError(
                        f"Target collection '{mig_run.target_collection}' does not exist."
                    )
                if (
                    target_spec[0] != mig_run.target_embedding_dimension
                    or target_spec[1].lower() != mig_run.target_distance_metric.lower()
                ):
                    raise KnowledgeRepositoryError(
                        f"Target collection '{mig_run.target_collection}' spec {target_spec} does not match "
                        f"recorded migration spec ({mig_run.target_embedding_dimension}, {mig_run.target_distance_metric})."
                    )

                audit = await _evaluate_migration_corpus_freshness(
                    check_sess,
                    mig_run=mig_run,
                    target_repo=target_repo,
                    eval_time=eval_time,
                    active_settings=cfg,
                )

                if mig_run.status == "READY_FOR_CUTOVER":
                    problems = []
                    if audit["pending_count"] > 0 or audit["failed_count"] > 0:
                        problems.append(
                            f"incomplete items (pending={audit['pending_count']}, failed={audit['failed_count']})"
                        )
                    if audit["stale_source_ids"]:
                        problems.append(f"{len(audit['stale_source_ids'])} source-stale item(s)")
                    if audit["orphan_ids"]:
                        problems.append(f"{len(audit['orphan_ids'])} genuine orphan(s)")
                    if audit["missing_in_target_ids"]:
                        problems.append(f"{len(audit['missing_in_target_ids'])} point(s) missing in target")
                    if audit["auth_or_metadata_error_ids"]:
                        problems.append(f"{len(audit['auth_or_metadata_error_ids'])} auth/metadata mismatch(es)")
                    if problems:
                        raise ValueError(
                            "Pre-cutover validation failed: " + "; ".join(problems)
                        )

                alias_name = mig_run.alias_name
                is_legacy_physical = await active_qdrant.is_physical_collection(alias_name)
                if not effective_dry_run and is_legacy_physical and not confirm_destructive:
                    raise ValueError(
                        f"Collection '{alias_name}' is a legacy un-aliased physical collection. "
                        "Adopting alias requires copying to a verified backup and deleting the original physical "
                        "collection name. Re-run with confirm_destructive=True."
                    )

                if effective_dry_run:
                    return _migration_run_to_summary(
                        mig_run,
                        dry_run=True,
                        total_items=audit["total_items"],
                        pending_count=audit["pending_count"],
                        succeeded_count=audit["succeeded_count"],
                        failed_count=audit["failed_count"],
                        stale_source_count=len(audit["stale_source_ids"]),
                        orphan_count=len(audit["orphan_ids"]),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )

                if mig_run.status == "READY_FOR_CUTOVER":
                    mig_run.status = "CUTTING_OVER_QDRANT"
                    mig_run.cutover_started_at = datetime.now(timezone.utc)
                    if is_legacy_physical and not mig_run.previous_collection_backup:
                        mig_run.previous_collection_backup = (
                            f"{mig_run.source_collection}__backup_{mig_run.migration_id.hex[:8]}"
                        )
                    await check_sess.commit()

                saved_backup_name = mig_run.previous_collection_backup
                saved_target_collection = mig_run.target_collection
                saved_alias_name = mig_run.alias_name
                need_qdrant_phase = mig_run.status == "CUTTING_OVER_QDRANT"

            if need_qdrant_phase:
                if await active_qdrant.is_physical_collection(saved_alias_name):
                    assert saved_backup_name is not None
                    verification = await active_qdrant.copy_collection_with_integrity_verification(
                        source_collection=saved_alias_name,
                        backup_collection=saved_backup_name,
                    )
                    backup_verified_points = int(verification["verified_points"])
                    await active_qdrant.delete_collection_by_name(saved_alias_name)

                await active_qdrant.set_collection_alias(
                    target_collection=saved_target_collection,
                    alias_name=saved_alias_name,
                )

                async with active_session_factory() as phase2_sess:
                    mr2 = await phase2_sess.get(KnowledgeMigrationRun, migration_id)
                    assert mr2 is not None
                    mr2.status = "CUTTING_OVER_LEDGER"
                    await phase2_sess.commit()

            async with active_session_factory() as ledger_sess:
                mr_final = await ledger_sess.get(KnowledgeMigrationRun, migration_id)
                assert mr_final is not None
                mig_items = list(
                    (
                        await ledger_sess.scalars(
                            select(KnowledgeMigrationItem).where(
                                KnowledgeMigrationItem.migration_id == migration_id,
                                KnowledgeMigrationItem.status == "SUCCESS",
                            )
                        )
                    ).all()
                )
                for item in mig_items:
                    kps = await get_knowledge_processing_state(ledger_sess, item.point_id)
                    if kps is not None:
                        kps.status = KnowledgeStatus.SUCCESS.value
                        kps.is_current = item.is_current
                        kps.last_error = None
                        kps.consecutive_failures = 0
                        kps.schema_version = item.target_schema_version or mr_final.target_schema_version
                        kps.prompt_version = item.target_prompt_version or mr_final.target_prompt_version
                        kps.llm_provider = item.target_llm_provider
                        kps.llm_model = item.target_llm_model
                        kps.embedding_model = item.target_embedding_model or mr_final.target_embedding_model
                        if item.target_source_watermark is not None:
                            kps.source_watermark = item.target_source_watermark
                        if item.target_generated_at is not None:
                            kps.last_generated_at = item.target_generated_at

                mr_final.status = "CUTOVER_COMPLETE"
                mr_final.cutover_at = datetime.now(timezone.utc)
                mr_final.last_error = None
                await ledger_sess.commit()

                audit_after = await _evaluate_migration_corpus_freshness(
                    ledger_sess,
                    mig_run=mr_final,
                    target_repo=KnowledgeRepository(
                        client=active_qdrant.client,
                        settings=cfg,
                        collection_name=mr_final.target_collection,
                    ),
                    eval_time=eval_time,
                    active_settings=cfg,
                )
                return _migration_run_to_summary(
                    mr_final,
                    dry_run=False,
                    total_items=audit_after["total_items"],
                    pending_count=audit_after["pending_count"],
                    succeeded_count=audit_after["succeeded_count"],
                    failed_count=audit_after["failed_count"],
                    stale_source_count=len(audit_after["stale_source_ids"]),
                    orphan_count=len(audit_after["orphan_ids"]),
                    backup_verified_points=backup_verified_points,
                    duration_seconds=round(time.monotonic() - started_monotonic, 3),
                )
    finally:
        if owns_qdrant and active_qdrant is not None:
            try:
                await active_qdrant.client.close()
            except Exception:
                logger.warning("Failed closing cutover Qdrant client.", exc_info=True)


async def rollback_knowledge_embedding_migration(
    *,
    migration_id: uuid.UUID,
    allow_post_cutover_loss: bool = False,
    dry_run: bool = True,
    apply: bool = False,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeMigrationSummary:
    """Safely roll back an embedding migration, swapping alias back and restoring prior ledger state."""
    effective_dry_run = dry_run and not apply
    cfg = active_settings or global_settings
    started_monotonic = time.monotonic()
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine

    owns_qdrant = qdrant_repo is None
    active_qdrant = qdrant_repo

    try:
        if active_qdrant is None:
            active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

        async with try_advisory_lock(
            LOCK_KNOWLEDGE_MAINTENANCE,
            f"knowledge_migrate_rollback:{migration_id}",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=active_lock_engine,
        ):
            async with active_session_factory() as check_sess:
                mig_run = await check_sess.get(KnowledgeMigrationRun, migration_id)
                if mig_run is None:
                    raise ValueError(f"KnowledgeMigrationRun '{migration_id}' not found.")
                if mig_run.status == "CLEANED_UP":
                    raise ValueError(
                        f"Migration '{migration_id}' was already cleaned up; previous collection was deleted."
                    )
                if mig_run.status == "ROLLED_BACK":
                    mig_items = list(
                        (
                            await check_sess.scalars(
                                select(KnowledgeMigrationItem).where(
                                    KnowledgeMigrationItem.migration_id == migration_id
                                )
                            )
                        ).all()
                    )
                    return _migration_run_to_summary(
                        mig_run,
                        dry_run=effective_dry_run,
                        total_items=len(mig_items),
                        pending_count=0,
                        succeeded_count=sum(1 for i in mig_items if i.status == "SUCCESS"),
                        failed_count=sum(1 for i in mig_items if i.status == "FAILED"),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )

                mig_items = list(
                    (
                        await check_sess.scalars(
                            select(KnowledgeMigrationItem).where(
                                KnowledgeMigrationItem.migration_id == migration_id
                            )
                        )
                    ).all()
                )
                mig_by_pid = {i.point_id: i for i in mig_items}

                qdrant_swap_needed = mig_run.status in (
                    "CUTTING_OVER_QDRANT",
                    "CUTTING_OVER_LEDGER",
                    "CUTOVER_COMPLETE",
                    "ROLLING_BACK",
                )
                rollback_collection = mig_run.previous_collection_backup or mig_run.source_collection
                if qdrant_swap_needed:
                    if not await active_qdrant.is_physical_collection(rollback_collection):
                        raise KnowledgeRepositoryError(
                            f"Previous collection '{rollback_collection}' is unavailable for rollback."
                        )

                post_cutover_pids: list[uuid.UUID] = []
                cutoff_ref = mig_run.cutover_at or mig_run.cutover_started_at
                if cutoff_ref is not None:
                    recent_kps = list(
                        (
                            await check_sess.scalars(
                                select(KnowledgeProcessingState).where(
                                    KnowledgeProcessingState.last_generated_at > cutoff_ref
                                )
                            )
                        ).all()
                    )
                    for kps in recent_kps:
                        mig_it = mig_by_pid.get(kps.point_id)
                        if mig_it is None:
                            post_cutover_pids.append(kps.point_id)
                        elif (
                            mig_it.target_generated_at is None
                            or kps.last_generated_at > mig_it.target_generated_at
                        ):
                            post_cutover_pids.append(kps.point_id)

                if post_cutover_pids and not allow_post_cutover_loss:
                    raise ValueError(
                        f"Refusing rollback: {len(post_cutover_pids)} point(s) were written/updated after cutover "
                        f"at {cutoff_ref.isoformat()}. Pass allow_post_cutover_loss=True to override."
                    )

                if effective_dry_run:
                    return _migration_run_to_summary(
                        mig_run,
                        dry_run=True,
                        total_items=len(mig_items),
                        pending_count=sum(1 for i in mig_items if i.status == "PENDING"),
                        succeeded_count=sum(1 for i in mig_items if i.status == "SUCCESS"),
                        failed_count=sum(1 for i in mig_items if i.status == "FAILED"),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )

                mig_run.status = "ROLLING_BACK"
                await check_sess.commit()
                saved_alias = mig_run.alias_name

            if qdrant_swap_needed and rollback_collection != saved_alias:
                await active_qdrant.set_collection_alias(
                    target_collection=rollback_collection,
                    alias_name=saved_alias,
                )

            async with active_session_factory() as restore_sess:
                mr_done = await restore_sess.get(KnowledgeMigrationRun, migration_id)
                assert mr_done is not None
                if qdrant_swap_needed:
                    restore_items = list(
                        (
                            await restore_sess.scalars(
                                select(KnowledgeMigrationItem).where(
                                    KnowledgeMigrationItem.migration_id == migration_id
                                )
                            )
                        ).all()
                    )
                    for item in restore_items:
                        kps = await get_knowledge_processing_state(restore_sess, item.point_id)
                        if kps is not None and item.prev_status is not None:
                            kps.status = item.prev_status
                            kps.source_watermark = item.prev_source_watermark
                            kps.last_generated_at = item.prev_last_generated_at
                            kps.schema_version = item.prev_schema_version or 1
                            kps.prompt_version = item.prev_prompt_version
                            kps.llm_provider = item.prev_llm_provider
                            kps.llm_model = item.prev_llm_model
                            kps.embedding_model = item.prev_embedding_model
                            kps.last_error = None

                    restore_pids = {i.point_id for i in restore_items}
                    for pid in post_cutover_pids:
                        if pid not in restore_pids:
                            kps_new = await get_knowledge_processing_state(restore_sess, pid)
                            if kps_new is not None:
                                kps_new.status = KnowledgeStatus.PENDING.value
                                kps_new.source_watermark = None
                                kps_new.last_generated_at = None
                                kps_new.embedding_model = None

                mr_done.status = "ROLLED_BACK"
                mr_done.rolled_back_at = datetime.now(timezone.utc)
                await restore_sess.commit()

                return _migration_run_to_summary(
                    mr_done,
                    dry_run=False,
                    total_items=len(mig_items),
                    pending_count=sum(1 for i in mig_items if i.status == "PENDING"),
                    succeeded_count=sum(1 for i in mig_items if i.status == "SUCCESS"),
                    failed_count=sum(1 for i in mig_items if i.status == "FAILED"),
                    duration_seconds=round(time.monotonic() - started_monotonic, 3),
                )
    finally:
        if owns_qdrant and active_qdrant is not None:
            try:
                await active_qdrant.client.close()
            except Exception:
                logger.warning("Failed closing rollback Qdrant client.", exc_info=True)


async def cleanup_knowledge_embedding_migration(
    *,
    migration_id: uuid.UUID,
    confirm_delete_previous: bool = False,
    dry_run: bool = True,
    apply: bool = False,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    lock_engine: Optional[AsyncEngine] = None,
    qdrant_repo: Optional[KnowledgeRepository] = None,
    active_settings: Optional[Settings] = None,
) -> KnowledgeMigrationSummary:
    """Delete the obsolete physical collection only after explicit operator confirmation."""
    effective_dry_run = dry_run and not apply
    if not effective_dry_run and not confirm_delete_previous:
        raise ValueError(
            "Deleting obsolete migration collection requires confirm_delete_previous=True."
        )

    cfg = active_settings or global_settings
    started_monotonic = time.monotonic()
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal
    active_lock_engine = lock_engine or db_session_mod.engine
    owns_qdrant = qdrant_repo is None
    active_qdrant = qdrant_repo

    try:
        if active_qdrant is None:
            active_qdrant = KnowledgeRepository(client=get_qdrant_client(cfg), settings=cfg)

        async with try_advisory_lock(
            LOCK_KNOWLEDGE_MAINTENANCE,
            f"knowledge_migrate_cleanup:{migration_id}",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=active_lock_engine,
        ):
            async with active_session_factory() as check_sess:
                mig_run = await check_sess.get(KnowledgeMigrationRun, migration_id)
                if mig_run is None:
                    raise ValueError(f"KnowledgeMigrationRun '{migration_id}' not found.")
                if mig_run.status not in ("CUTOVER_COMPLETE", "ROLLED_BACK", "CLEANED_UP"):
                    raise ValueError(
                        f"Cannot cleanup migration '{migration_id}' in status '{mig_run.status}'. "
                        "Migration must be CUTOVER_COMPLETE or ROLLED_BACK."
                    )

                mig_items = list(
                    (
                        await check_sess.scalars(
                            select(KnowledgeMigrationItem).where(
                                KnowledgeMigrationItem.migration_id == migration_id
                            )
                        )
                    ).all()
                )

                if mig_run.status == "CLEANED_UP":
                    return _migration_run_to_summary(
                        mig_run,
                        dry_run=effective_dry_run,
                        total_items=len(mig_items),
                        pending_count=sum(1 for i in mig_items if i.status == "PENDING"),
                        succeeded_count=sum(1 for i in mig_items if i.status == "SUCCESS"),
                        failed_count=sum(1 for i in mig_items if i.status == "FAILED"),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )

                obsolete_collection = (
                    (mig_run.previous_collection_backup or mig_run.source_collection)
                    if mig_run.status == "CUTOVER_COMPLETE"
                    else mig_run.target_collection
                )
                alias_target = await active_qdrant.get_alias_target(mig_run.alias_name)
                if alias_target == obsolete_collection:
                    raise KnowledgeRepositoryError(
                        f"Refusing cleanup: alias '{mig_run.alias_name}' still points to '{obsolete_collection}'."
                    )

                if effective_dry_run:
                    return _migration_run_to_summary(
                        mig_run,
                        dry_run=True,
                        total_items=len(mig_items),
                        pending_count=sum(1 for i in mig_items if i.status == "PENDING"),
                        succeeded_count=sum(1 for i in mig_items if i.status == "SUCCESS"),
                        failed_count=sum(1 for i in mig_items if i.status == "FAILED"),
                        duration_seconds=round(time.monotonic() - started_monotonic, 3),
                    )

            if obsolete_collection != mig_run.alias_name and await active_qdrant.is_physical_collection(obsolete_collection):
                await active_qdrant.delete_collection_by_name(obsolete_collection)

            async with active_session_factory() as done_sess:
                mr_done = await done_sess.get(KnowledgeMigrationRun, migration_id)
                assert mr_done is not None
                mr_done.status = "CLEANED_UP"
                mr_done.cleaned_up_at = datetime.now(timezone.utc)
                await done_sess.commit()
                return _migration_run_to_summary(
                    mr_done,
                    dry_run=False,
                    total_items=len(mig_items),
                    pending_count=sum(1 for i in mig_items if i.status == "PENDING"),
                    succeeded_count=sum(1 for i in mig_items if i.status == "SUCCESS"),
                    failed_count=sum(1 for i in mig_items if i.status == "FAILED"),
                    duration_seconds=round(time.monotonic() - started_monotonic, 3),
                )
    finally:
        if owns_qdrant and active_qdrant is not None:
            try:
                await active_qdrant.client.close()
            except Exception:
                logger.warning("Failed closing cleanup Qdrant client.", exc_info=True)
