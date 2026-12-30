from datetime import date, datetime, timezone
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.data_access.knowledge import (
    get_knowledge_processing_state,
    reset_exhausted_knowledge_processing_states,
    upsert_knowledge_processing_state,
)
from app.models.knowledge import KnowledgeProcessingState
from app.schemas.knowledge import (
    CIP_KNOWLEDGE_NAMESPACE,
    KnowledgeStatus,
    KnowledgeType,
    generate_knowledge_point_id,
)


async def record_knowledge_attempt(
    session: AsyncSession,
    point_id: uuid.UUID,
    knowledge_type: str,
    entity_type: str,
    entity_id: Optional[uuid.UUID] = None,
    merchant_id: Optional[uuid.UUID] = None,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    is_current: bool = False,
    attempt_time: Optional[datetime] = None,
    attempt_source_watermark: Optional[datetime] = None,
) -> KnowledgeProcessingState:
    """
    Transition knowledge processing state to PROCESSING and record attempt timestamp.
    Resets consecutive_failures once when attempting a genuinely newer source version
    (attempt_source_watermark > prior attempted/succeeded watermark), while preserving
    cumulative retry_count history and existing source_watermark.
    """
    now = attempt_time or datetime.now(timezone.utc)
    existing = await get_knowledge_processing_state(session, point_id)
    retry_count = existing.retry_count if existing else 0
    source_watermark = existing.source_watermark if existing else None

    if existing is None:
        consecutive_failures = 0
        next_attempted_watermark = attempt_source_watermark
    else:
        baseline = existing.attempted_source_watermark or existing.source_watermark
        if attempt_source_watermark is not None and (
            baseline is None or attempt_source_watermark > baseline
        ):
            consecutive_failures = 0
            next_attempted_watermark = attempt_source_watermark
        else:
            consecutive_failures = existing.consecutive_failures
            next_attempted_watermark = (
                existing.attempted_source_watermark
                if existing.attempted_source_watermark is not None
                else attempt_source_watermark
            )

    return await upsert_knowledge_processing_state(
        session,
        point_id=point_id,
        knowledge_type=knowledge_type,
        entity_type=entity_type,
        entity_id=entity_id,
        merchant_id=merchant_id,
        period_start=period_start,
        period_end=period_end,
        is_current=is_current,
        status=KnowledgeStatus.PROCESSING.value,
        retry_count=retry_count,
        consecutive_failures=consecutive_failures,
        last_attempted_at=now,
        attempted_source_watermark=next_attempted_watermark,
        source_watermark=source_watermark,
        last_generated_at=existing.last_generated_at if existing else None,
        schema_version=existing.schema_version if existing else 1,
        prompt_version=existing.prompt_version if existing else None,
        llm_provider=existing.llm_provider if existing else None,
        llm_model=existing.llm_model if existing else None,
        embedding_model=existing.embedding_model if existing else None,
    )


async def record_knowledge_success(
    session: AsyncSession,
    point_id: uuid.UUID,
    knowledge_type: str,
    entity_type: str,
    source_watermark: Optional[datetime] = None,
    entity_id: Optional[uuid.UUID] = None,
    merchant_id: Optional[uuid.UUID] = None,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    is_current: bool = False,
    schema_version: int = 1,
    prompt_version: Optional[str] = None,
    llm_provider: Optional[str] = None,
    llm_model: Optional[str] = None,
    embedding_model: Optional[str] = None,
    generated_at: Optional[datetime] = None,
) -> KnowledgeProcessingState:
    """
    Record successful generation of a knowledge item.
    Sets status to SUCCESS, updates source_watermark, resets consecutive_failures to 0
    while preserving cumulative retry_count audit history, records last_generated_at and
    versioning provenance, and clears any previous error message.
    """
    now = generated_at or datetime.now(timezone.utc)
    existing = await get_knowledge_processing_state(session, point_id)
    retry_count = existing.retry_count if existing else 0
    watermark_to_set = (
        source_watermark
        if source_watermark is not None
        else (existing.source_watermark if existing else None)
    )
    attempted_watermark = (
        watermark_to_set
        if watermark_to_set is not None
        else (existing.attempted_source_watermark if existing else None)
    )

    return await upsert_knowledge_processing_state(
        session,
        point_id=point_id,
        knowledge_type=knowledge_type,
        entity_type=entity_type,
        entity_id=entity_id,
        merchant_id=merchant_id,
        period_start=period_start,
        period_end=period_end,
        is_current=is_current,
        status=KnowledgeStatus.SUCCESS.value,
        last_error=None,
        retry_count=retry_count,
        consecutive_failures=0,
        last_attempted_at=now,
        attempted_source_watermark=attempted_watermark,
        source_watermark=watermark_to_set,
        last_generated_at=now,
        schema_version=schema_version,
        prompt_version=prompt_version,
        llm_provider=llm_provider,
        llm_model=llm_model,
        embedding_model=embedding_model,
    )


async def record_knowledge_failure(
    session: AsyncSession,
    point_id: uuid.UUID,
    knowledge_type: str,
    entity_type: str,
    error_message: str,
    entity_id: Optional[uuid.UUID] = None,
    merchant_id: Optional[uuid.UUID] = None,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    is_current: bool = False,
    failed_at: Optional[datetime] = None,
    attempt_source_watermark: Optional[datetime] = None,
    consume_retry_budget: bool = True,
) -> KnowledgeProcessingState:
    """
    Record failure of a knowledge generation attempt.
    Sets status to FAILED, increments cumulative retry_count (and consecutive_failures when
    consume_retry_budget is True), and preserves source_watermark without advancing it.
    """
    now = failed_at or datetime.now(timezone.utc)
    existing = await get_knowledge_processing_state(session, point_id)
    retry_count = (existing.retry_count + 1) if existing else 1
    prev_consec = existing.consecutive_failures if existing else 0
    consecutive_failures = (prev_consec + 1) if consume_retry_budget else prev_consec
    source_watermark = existing.source_watermark if existing else None
    last_generated_at = existing.last_generated_at if existing else None
    attempted_watermark = (
        attempt_source_watermark
        if attempt_source_watermark is not None
        else (existing.attempted_source_watermark if existing else None)
    )

    return await upsert_knowledge_processing_state(
        session,
        point_id=point_id,
        knowledge_type=knowledge_type,
        entity_type=entity_type,
        entity_id=entity_id,
        merchant_id=merchant_id,
        period_start=period_start,
        period_end=period_end,
        is_current=is_current,
        status=KnowledgeStatus.FAILED.value,
        last_error=error_message,
        retry_count=retry_count,
        consecutive_failures=consecutive_failures,
        last_attempted_at=now,
        attempted_source_watermark=attempted_watermark,
        source_watermark=source_watermark,
        last_generated_at=last_generated_at,
        schema_version=existing.schema_version if existing else 1,
        prompt_version=existing.prompt_version if existing else None,
        llm_provider=existing.llm_provider if existing else None,
        llm_model=existing.llm_model if existing else None,
        embedding_model=existing.embedding_model if existing else None,
    )


async def reset_exhausted_knowledge_items(
    session: AsyncSession,
    *,
    point_id: Optional[uuid.UUID] = None,
    knowledge_type: Optional[str] = None,
    min_consecutive_failures: int = 1,
) -> int:
    """Explicit operator recovery resetting consecutive failure budgets on failed items."""
    return await reset_exhausted_knowledge_processing_states(
        session,
        point_id=point_id,
        knowledge_type=knowledge_type,
        min_consecutive_failures=min_consecutive_failures,
    )


async def get_knowledge_state(
    session: AsyncSession, point_id: uuid.UUID
) -> Optional[KnowledgeProcessingState]:
    """Retrieve knowledge processing state for a given point ID."""
    return await get_knowledge_processing_state(session, point_id)


__all__ = [
    "CIP_KNOWLEDGE_NAMESPACE",
    "generate_knowledge_point_id",
    "get_knowledge_state",
    "record_knowledge_attempt",
    "record_knowledge_failure",
    "record_knowledge_success",
    "reset_exhausted_knowledge_items",
]
