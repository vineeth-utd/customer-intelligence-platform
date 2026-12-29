from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional
import uuid

from sqlalchemy import Date, and_, case, cast, exists, func, literal, or_, select, text, union_all, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.data_access.processing_state import _expired_open_shopper_journey_exists
from app.models.campaign import Campaign
from app.models.event import CampaignEvent
from app.models.journey import ShopperJourney, ShopperJourneyEvent
from app.models.knowledge import KnowledgeProcessingState
from app.models.merchant import Merchant
from app.models.metrics import MerchantMetricsDaily, PlatformMetricsDaily
from app.models.order import Order
from app.models.processing_state import EntityDomainActivity, EntityProcessingState
from app.models.segmentation import ShopperSegmentMember
from app.models.shopper import Shopper
from app.schemas.knowledge import KnowledgeStatus, KnowledgeType
from app.services.processing_state import (
    TARGET_DEPENDENCIES,
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
)

_TOUCHED_CAMPAIGN_EVENT_TYPES = (
    "EMAIL_OPENED",
    "EMAIL_CLICKED",
    "SMS_CLICKED",
    "PUSH_OPENED",
    "AD_CLICKED",
)


@dataclass(frozen=True)
class KnowledgeDiscoveryCandidate:
    """Typed discovery result produced by DAL queries before KnowledgeWorkItem assembly."""

    knowledge_type: str
    entity_type: str
    entity_id: Optional[uuid.UUID]
    merchant_id: Optional[uuid.UUID]
    period_start: Optional[date]
    period_end: Optional[date]
    is_current: bool
    source_watermark: Optional[datetime]
    as_of: datetime


@dataclass(frozen=True)
class KnowledgeScopeStatusCounts:
    """Mutually exclusive backlog and completion counts for one KnowledgeType scope."""

    knowledge_type: str
    succeeded_current_count: int
    remaining_eligible_count: int
    deferred_retry_count: int
    exhausted_failed_count: int
    processing_count: int
    blocked_unready_count: int


async def upsert_knowledge_processing_state(
    session: AsyncSession,
    point_id: uuid.UUID,
    knowledge_type: str,
    entity_type: str,
    status: str,
    entity_id: Optional[uuid.UUID] = None,
    merchant_id: Optional[uuid.UUID] = None,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    is_current: bool = False,
    last_error: Optional[str] = None,
    retry_count: int = 0,
    consecutive_failures: int = 0,
    last_attempted_at: Optional[datetime] = None,
    attempted_source_watermark: Optional[datetime] = None,
    source_watermark: Optional[datetime] = None,
    last_generated_at: Optional[datetime] = None,
    schema_version: int = 1,
    prompt_version: Optional[str] = None,
    embedding_model: Optional[str] = None,
) -> KnowledgeProcessingState:
    """Upsert a knowledge processing state record keyed deterministically by point_id."""
    insert_values: dict[str, Any] = {
        "point_id": point_id,
        "knowledge_type": knowledge_type,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "merchant_id": merchant_id,
        "period_start": period_start,
        "period_end": period_end,
        "is_current": is_current,
        "status": status,
        "last_error": last_error,
        "retry_count": retry_count,
        "consecutive_failures": consecutive_failures,
        "last_attempted_at": last_attempted_at,
        "attempted_source_watermark": attempted_source_watermark,
        "source_watermark": source_watermark,
        "last_generated_at": last_generated_at,
        "schema_version": schema_version,
        "prompt_version": prompt_version,
        "embedding_model": embedding_model,
    }

    update_set: dict[str, Any] = {
        "status": status,
        "last_error": last_error,
        "retry_count": retry_count,
        "consecutive_failures": consecutive_failures,
        "last_attempted_at": last_attempted_at,
        "attempted_source_watermark": attempted_source_watermark,
        "source_watermark": source_watermark,
        "last_generated_at": last_generated_at,
        "schema_version": schema_version,
        "prompt_version": prompt_version,
        "embedding_model": embedding_model,
        "is_current": is_current,
    }
    if entity_id is not None:
        update_set["entity_id"] = entity_id
    if merchant_id is not None:
        update_set["merchant_id"] = merchant_id
    if period_start is not None:
        update_set["period_start"] = period_start
    if period_end is not None:
        update_set["period_end"] = period_end

    stmt = (
        pg_insert(KnowledgeProcessingState)
        .values(**insert_values)
        .on_conflict_do_update(
            index_elements=["point_id"],
            set_=update_set,
        )
    )
    await session.execute(stmt)

    fetch_stmt = (
        select(KnowledgeProcessingState)
        .where(KnowledgeProcessingState.point_id == point_id)
        .execution_options(populate_existing=True)
    )
    result = await session.execute(fetch_stmt)
    return result.scalar_one()


async def get_knowledge_processing_state(
    session: AsyncSession, point_id: uuid.UUID
) -> Optional[KnowledgeProcessingState]:
    """Retrieve a single knowledge processing state record by deterministic point_id."""
    stmt = (
        select(KnowledgeProcessingState)
        .where(KnowledgeProcessingState.point_id == point_id)
        .execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def get_knowledge_processing_states_by_type(
    session: AsyncSession,
    knowledge_type: str,
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> list[KnowledgeProcessingState]:
    """Retrieve knowledge processing states filtered by knowledge type and optional status."""
    stmt = select(KnowledgeProcessingState).where(
        KnowledgeProcessingState.knowledge_type == knowledge_type
    )
    if status is not None:
        stmt = stmt.where(KnowledgeProcessingState.status == status)
    stmt = stmt.order_by(KnowledgeProcessingState.created_at.desc()).limit(limit).offset(offset)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_knowledge_processing_states_by_entity(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
) -> list[KnowledgeProcessingState]:
    """Retrieve all knowledge processing states associated with a specific entity."""
    stmt = (
        select(KnowledgeProcessingState)
        .where(
            and_(
                KnowledgeProcessingState.entity_type == entity_type,
                KnowledgeProcessingState.entity_id == entity_id,
            )
        )
        .order_by(KnowledgeProcessingState.created_at.desc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_knowledge_processing_states_by_merchant(
    session: AsyncSession,
    merchant_id: uuid.UUID,
    limit: int = 100,
    offset: int = 0,
) -> list[KnowledgeProcessingState]:
    """Retrieve knowledge processing states scoped to a specific merchant."""
    stmt = (
        select(KnowledgeProcessingState)
        .where(KnowledgeProcessingState.merchant_id == merchant_id)
        .order_by(KnowledgeProcessingState.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def reset_exhausted_knowledge_processing_states(
    session: AsyncSession,
    *,
    point_id: Optional[uuid.UUID] = None,
    knowledge_type: Optional[str] = None,
    min_consecutive_failures: int = 1,
) -> int:
    """Explicit operator recovery: reset consecutive failure budgets for failed items while
    preserving cumulative retry_count audit history and source watermarks.
    """
    if min_consecutive_failures < 0:
        raise ValueError("min_consecutive_failures must be >= 0")
    filters = [
        KnowledgeProcessingState.status == KnowledgeStatus.FAILED.value,
        KnowledgeProcessingState.consecutive_failures >= min_consecutive_failures,
    ]
    if point_id is not None:
        filters.append(KnowledgeProcessingState.point_id == point_id)
    if knowledge_type is not None:
        filters.append(KnowledgeProcessingState.knowledge_type == knowledge_type)

    stmt = (
        update(KnowledgeProcessingState)
        .where(*filters)
        .values(
            status=KnowledgeStatus.PENDING.value,
            consecutive_failures=0,
            last_attempted_at=None,
            last_error=None,
        )
    )
    result = await session.execute(stmt)
    return int(result.rowcount or 0)


def _deterministic_prerequisites_ready(
    correlate_target: Any,
    entity_type: str,
    entity_id_expr: Any,
    prereq_targets: Iterable[str],
    journey_expiration_cutoff: datetime,
):
    """Build correlated readiness clauses ensuring all prerequisite derived targets are SUCCESS & fresh."""
    clauses = []
    for prereq_target in prereq_targets:
        prereq_state = aliased(EntityProcessingState)
        prereq_act = aliased(EntityDomainActivity)
        prereq_domains = TARGET_DEPENDENCIES.get(prereq_target, [])

        ready_clauses = [
            prereq_state.entity_type == entity_type,
            prereq_state.entity_id == entity_id_expr,
            prereq_state.target_type == prereq_target,
            prereq_state.last_generation_status == "SUCCESS",
            prereq_state.last_generated_at.is_not(None),
        ]
        if prereq_domains:
            ready_clauses.append(
                ~exists(
                    select(1)
                    .where(
                        prereq_act.entity_type == prereq_state.entity_type,
                        prereq_act.entity_id == prereq_state.entity_id,
                        prereq_act.domain.in_(prereq_domains),
                        prereq_act.last_activity_at > prereq_state.last_generated_at,
                    )
                    .correlate(prereq_state)
                )
            )
        if prereq_target == TARGET_SHOPPER_JOURNEY and entity_type == "shopper":
            ready_clauses.append(
                ~_expired_open_shopper_journey_exists(
                    prereq_state, prereq_state.entity_id, journey_expiration_cutoff
                )
            )

        clauses.append(exists(select(1).where(*ready_clauses).correlate(correlate_target)))

    return clauses


def _is_newer_source_expr(source_wm_expr: Any):
    """Return SQL predicate True when source_wm_expr advances strictly beyond attempted/recorded watermark."""
    attempt_baseline = func.coalesce(
        KnowledgeProcessingState.attempted_source_watermark,
        KnowledgeProcessingState.source_watermark,
    )
    return and_(
        source_wm_expr.is_not(None),
        or_(
            attempt_baseline.is_(None),
            source_wm_expr > attempt_baseline,
        ),
    )


def _refreshable_kps_clause(
    source_wm_expr: Any,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    expected_is_current_expr: Any = None,
):
    """Eligibility predicate for current-state and refreshable completed-campaign knowledge."""
    effective_wm = func.coalesce(
        KnowledgeProcessingState.source_watermark,
        KnowledgeProcessingState.last_generated_at,
    )
    is_newer_source = _is_newer_source_expr(source_wm_expr)

    clauses = [
        KnowledgeProcessingState.point_id.is_(None),
        KnowledgeProcessingState.status == KnowledgeStatus.PENDING.value,
        and_(
            KnowledgeProcessingState.status == KnowledgeStatus.PROCESSING.value,
            or_(
                KnowledgeProcessingState.last_attempted_at.is_(None),
                KnowledgeProcessingState.last_attempted_at < stale_processing_cutoff,
            ),
        ),
        and_(
            KnowledgeProcessingState.status == KnowledgeStatus.FAILED.value,
            or_(
                is_newer_source,
                and_(
                    KnowledgeProcessingState.consecutive_failures < max_consecutive_failures,
                    or_(
                        KnowledgeProcessingState.last_attempted_at.is_(None),
                        KnowledgeProcessingState.last_attempted_at <= failed_cooldown_cutoff,
                    ),
                ),
            ),
        ),
        and_(
            KnowledgeProcessingState.status == KnowledgeStatus.SUCCESS.value,
            source_wm_expr.is_not(None),
            or_(
                effective_wm.is_(None),
                source_wm_expr > effective_wm,
            ),
        ),
    ]
    if expected_is_current_expr is not None:
        clauses.append(
            and_(
                KnowledgeProcessingState.status == KnowledgeStatus.SUCCESS.value,
                KnowledgeProcessingState.is_current.is_distinct_from(expected_is_current_expr),
            )
        )
    return or_(*clauses)


def _historical_kps_clause(
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
):
    """Eligibility predicate for immutable historical knowledge (never invalidated after SUCCESS)."""
    return or_(
        KnowledgeProcessingState.point_id.is_(None),
        KnowledgeProcessingState.status == KnowledgeStatus.PENDING.value,
        and_(
            KnowledgeProcessingState.status == KnowledgeStatus.PROCESSING.value,
            or_(
                KnowledgeProcessingState.last_attempted_at.is_(None),
                KnowledgeProcessingState.last_attempted_at < stale_processing_cutoff,
            ),
        ),
        and_(
            KnowledgeProcessingState.status == KnowledgeStatus.FAILED.value,
            KnowledgeProcessingState.consecutive_failures < max_consecutive_failures,
            or_(
                KnowledgeProcessingState.last_attempted_at.is_(None),
                KnowledgeProcessingState.last_attempted_at <= failed_cooldown_cutoff,
            ),
        ),
    )


async def discover_eligible_merchant_summary_candidates(
    session: AsyncSession,
    *,
    eval_time: datetime,
    watched_domains: Iterable[str],
    prerequisite_targets: Iterable[str],
    journey_expiration_cutoff: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    limit: int,
    merchant_id_filter: Optional[uuid.UUID] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    """Discover eligible MERCHANT_SUMMARY candidates gated on Profile & Health readiness."""
    watched_list = list(watched_domains)
    source_wm_subq = (
        select(func.max(EntityDomainActivity.last_activity_at))
        .where(
            EntityDomainActivity.entity_type == "merchant",
            EntityDomainActivity.entity_id == Merchant.merchant_id,
            EntityDomainActivity.domain.in_(watched_list),
        )
        .correlate(Merchant)
        .scalar_subquery()
    )

    conditions = [
        source_wm_subq.is_not(None),
        *_deterministic_prerequisites_ready(
            Merchant,
            "merchant",
            Merchant.merchant_id,
            prerequisite_targets,
            journey_expiration_cutoff,
        ),
        _refreshable_kps_clause(
            source_wm_subq,
            stale_processing_cutoff,
            failed_cooldown_cutoff,
            max_consecutive_failures,
        ),
    ]
    if merchant_id_filter is not None:
        conditions.append(Merchant.merchant_id == merchant_id_filter)

    stmt = (
        select(
            Merchant.merchant_id,
            source_wm_subq.label("source_watermark"),
        )
        .outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.MERCHANT_SUMMARY.value,
                KnowledgeProcessingState.entity_type == "merchant",
                KnowledgeProcessingState.entity_id == Merchant.merchant_id,
            ),
        )
        .where(*conditions)
        .order_by(
            KnowledgeProcessingState.last_attempted_at.asc().nullsfirst(),
            Merchant.merchant_id.asc(),
        )
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [
        KnowledgeDiscoveryCandidate(
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=row.merchant_id,
            merchant_id=row.merchant_id,
            period_start=None,
            period_end=None,
            is_current=True,
            source_watermark=row.source_watermark,
            as_of=eval_time,
        )
        for row in rows
    ]


async def discover_eligible_shopper_behaviour_candidates(
    session: AsyncSession,
    *,
    eval_time: datetime,
    watched_domains: Iterable[str],
    prerequisite_targets: Iterable[str],
    journey_expiration_cutoff: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    limit: int,
    shopper_id_filter: Optional[uuid.UUID] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    """Discover eligible SHOPPER_BEHAVIOUR candidates gated on Profile, Journey, and Segment readiness."""
    watched_list = list(watched_domains)
    source_wm_subq = (
        select(func.max(EntityDomainActivity.last_activity_at))
        .where(
            EntityDomainActivity.entity_type == "shopper",
            EntityDomainActivity.entity_id == Shopper.shopper_id,
            EntityDomainActivity.domain.in_(watched_list),
        )
        .correlate(Shopper)
        .scalar_subquery()
    )

    conditions = [
        source_wm_subq.is_not(None),
        *_deterministic_prerequisites_ready(
            Shopper,
            "shopper",
            Shopper.shopper_id,
            prerequisite_targets,
            journey_expiration_cutoff,
        ),
        _refreshable_kps_clause(
            source_wm_subq,
            stale_processing_cutoff,
            failed_cooldown_cutoff,
            max_consecutive_failures,
        ),
    ]
    if shopper_id_filter is not None:
        conditions.append(Shopper.shopper_id == shopper_id_filter)

    stmt = (
        select(
            Shopper.shopper_id,
            Shopper.merchant_id,
            source_wm_subq.label("source_watermark"),
        )
        .outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.SHOPPER_BEHAVIOUR.value,
                KnowledgeProcessingState.entity_type == "shopper",
                KnowledgeProcessingState.entity_id == Shopper.shopper_id,
            ),
        )
        .where(*conditions)
        .order_by(
            KnowledgeProcessingState.last_attempted_at.asc().nullsfirst(),
            Shopper.shopper_id.asc(),
        )
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [
        KnowledgeDiscoveryCandidate(
            knowledge_type=KnowledgeType.SHOPPER_BEHAVIOUR.value,
            entity_type="shopper",
            entity_id=row.shopper_id,
            merchant_id=row.merchant_id,
            period_start=None,
            period_end=None,
            is_current=True,
            source_watermark=row.source_watermark,
            as_of=eval_time,
        )
        for row in rows
    ]


async def discover_eligible_shopper_journey_candidates(
    session: AsyncSession,
    *,
    eval_time: datetime,
    prerequisite_targets: Iterable[str],
    journey_expiration_cutoff: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    limit: int,
    journey_id_filter: Optional[uuid.UUID] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    """Discover completed (CONVERTED / NON_CONVERTING) SHOPPER_JOURNEY candidates."""
    journey_date_utc = cast(
        func.timezone("UTC", func.coalesce(ShopperJourney.ended_at, ShopperJourney.started_at)),
        Date,
    )
    conditions = [
        ShopperJourney.journey_status.in_(["CONVERTED", "NON_CONVERTING"]),
        *_deterministic_prerequisites_ready(
            ShopperJourney,
            "shopper",
            ShopperJourney.shopper_id,
            prerequisite_targets,
            journey_expiration_cutoff,
        ),
        _historical_kps_clause(
            stale_processing_cutoff,
            failed_cooldown_cutoff,
            max_consecutive_failures,
        ),
    ]
    if journey_id_filter is not None:
        conditions.append(ShopperJourney.journey_id == journey_id_filter)
    if start_date is not None:
        conditions.append(journey_date_utc >= start_date)
    if end_date is not None:
        conditions.append(journey_date_utc <= end_date)

    stmt = (
        select(
            ShopperJourney.journey_id,
            ShopperJourney.merchant_id,
        )
        .outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.SHOPPER_JOURNEY.value,
                KnowledgeProcessingState.entity_type == "journey",
                KnowledgeProcessingState.entity_id == ShopperJourney.journey_id,
            ),
        )
        .where(*conditions)
        .order_by(
            KnowledgeProcessingState.last_attempted_at.asc().nullsfirst(),
            ShopperJourney.ended_at.desc().nullslast(),
            ShopperJourney.started_at.desc(),
            ShopperJourney.journey_id.asc(),
        )
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [
        KnowledgeDiscoveryCandidate(
            knowledge_type=KnowledgeType.SHOPPER_JOURNEY.value,
            entity_type="journey",
            entity_id=row.journey_id,
            merchant_id=row.merchant_id,
            period_start=None,
            period_end=None,
            is_current=False,
            source_watermark=None,
            as_of=eval_time,
        )
        for row in rows
    ]


def _build_campaign_summary_expressions(
    *,
    eval_time: datetime,
    watched_domains: Iterable[str],
    journey_expiration_cutoff: datetime,
):
    """Build shared campaign watermark, MV-freshness, touched-shopper, and date expressions."""
    watched_list = list(watched_domains)
    c_start_date = cast(func.timezone("UTC", func.coalesce(Campaign.start_at, Campaign.created_at)), Date)
    c_end_date = cast(func.timezone("UTC", func.coalesce(Campaign.end_at, eval_time)), Date)

    direct_domain_max = (
        select(func.max(EntityDomainActivity.last_activity_at))
        .where(
            EntityDomainActivity.entity_type == "campaign",
            EntityDomainActivity.entity_id == Campaign.campaign_id,
            EntityDomainActivity.domain.in_(watched_list),
        )
        .correlate(Campaign)
        .scalar_subquery()
    )

    correlated_journey_max = (
        select(func.max(ShopperJourney.generated_at))
        .select_from(ShopperJourney)
        .join(ShopperJourneyEvent, ShopperJourneyEvent.journey_id == ShopperJourney.journey_id)
        .join(CampaignEvent, CampaignEvent.event_id == ShopperJourneyEvent.source_event_id)
        .where(
            CampaignEvent.campaign_id == Campaign.campaign_id,
            ShopperJourney.merchant_id == Campaign.merchant_id,
            ShopperJourneyEvent.source_event_category == "campaign",
            ShopperJourneyEvent.event_type.in_(_TOUCHED_CAMPAIGN_EVENT_TYPES),
            cast(func.timezone("UTC", ShopperJourneyEvent.event_timestamp), Date) >= c_start_date,
            cast(func.timezone("UTC", ShopperJourneyEvent.event_timestamp), Date) <= c_end_date,
        )
        .correlate(Campaign)
        .scalar_subquery()
    )

    direct_order_ts = func.greatest(
        func.coalesce(Order.completed_at, Order.placed_at),
        Order.updated_at,
    )
    order_event_time = func.coalesce(Order.completed_at, Order.placed_at)
    correlated_direct_order_max = (
        select(func.max(direct_order_ts))
        .select_from(Order)
        .join(CampaignEvent, CampaignEvent.session_id == Order.session_id)
        .where(
            CampaignEvent.campaign_id == Campaign.campaign_id,
            Order.merchant_id == Campaign.merchant_id,
            Order.order_status == "completed",
            CampaignEvent.event_type.in_(_TOUCHED_CAMPAIGN_EVENT_TYPES),
            CampaignEvent.event_timestamp <= order_event_time,
            cast(func.timezone("UTC", order_event_time), Date) >= c_start_date,
            cast(func.timezone("UTC", order_event_time), Date) <= c_end_date,
        )
        .correlate(Campaign)
        .scalar_subquery()
    )

    correlated_journey_order_max = (
        select(func.max(direct_order_ts))
        .select_from(Order)
        .join(ShopperJourney, ShopperJourney.order_id == Order.order_id)
        .join(ShopperJourneyEvent, ShopperJourneyEvent.journey_id == ShopperJourney.journey_id)
        .join(CampaignEvent, CampaignEvent.event_id == ShopperJourneyEvent.source_event_id)
        .where(
            CampaignEvent.campaign_id == Campaign.campaign_id,
            Order.merchant_id == Campaign.merchant_id,
            Order.order_status == "completed",
            ShopperJourney.converted.is_(True),
            ShopperJourney.journey_status == "CONVERTED",
            ShopperJourneyEvent.source_event_category == "campaign",
            ShopperJourneyEvent.event_type.in_(_TOUCHED_CAMPAIGN_EVENT_TYPES),
            cast(func.timezone("UTC", order_event_time), Date) >= c_start_date,
            cast(func.timezone("UTC", order_event_time), Date) <= c_end_date,
        )
        .correlate(Campaign)
        .scalar_subquery()
    )

    correlated_segment_max = (
        select(func.max(ShopperSegmentMember.generated_at))
        .where(
            or_(
                ShopperSegmentMember.segment_id == Campaign.segment_id,
                exists(
                    select(1)
                    .where(
                        CampaignEvent.campaign_id == Campaign.campaign_id,
                        CampaignEvent.shopper_id == ShopperSegmentMember.shopper_id,
                    )
                    .correlate(ShopperSegmentMember, Campaign)
                ),
            )
        )
        .correlate(Campaign)
        .scalar_subquery()
    )

    correlated_shopper_segment_act_max = (
        select(func.max(EntityDomainActivity.last_activity_at))
        .where(
            EntityDomainActivity.entity_type == "shopper",
            EntityDomainActivity.domain.in_(["segment", "journey"]),
            exists(
                select(1)
                .where(
                    CampaignEvent.campaign_id == Campaign.campaign_id,
                    CampaignEvent.shopper_id == EntityDomainActivity.entity_id,
                )
                .correlate(EntityDomainActivity, Campaign)
            ),
        )
        .correlate(Campaign)
        .scalar_subquery()
    )

    fallback_ts = func.coalesce(Campaign.updated_at, Campaign.created_at)
    effective_source_wm = func.greatest(
        func.coalesce(direct_domain_max, fallback_ts),
        func.coalesce(correlated_journey_max, fallback_ts),
        func.coalesce(correlated_direct_order_max, fallback_ts),
        func.coalesce(correlated_journey_order_max, fallback_ts),
        func.coalesce(correlated_segment_max, fallback_ts),
        func.coalesce(correlated_shopper_segment_act_max, fallback_ts),
    )

    mv_fresh = text("""
        NOT EXISTS (
            SELECT 1
            FROM (
                SELECT
                    cad.campaign_id,
                    COALESCE(SUM(cad.delivered_count), 0) AS delivered_count,
                    COALESCE(SUM(cad.opened_count), 0) AS opened_count,
                    COALESCE(SUM(cad.clicked_count), 0) AS clicked_count,
                    COALESCE(SUM(cad.converted_count), 0) AS converted_count,
                    COALESCE(SUM(cad.attributed_order_count), 0) AS attributed_order_count,
                    COALESCE(SUM(cad.attributed_revenue), 0) AS attributed_revenue
                FROM campaign_analytics_daily cad
                WHERE cad.campaign_id = campaigns.campaign_id
                GROUP BY cad.campaign_id
            ) d
            LEFT JOIN campaign_analytics mv ON mv.campaign_id = d.campaign_id
            WHERE mv.campaign_id IS NULL
               OR mv.delivered_count != d.delivered_count
               OR mv.opened_count != d.opened_count
               OR mv.clicked_count != d.clicked_count
               OR mv.converted_count != d.converted_count
               OR mv.attributed_order_count != d.attributed_order_count
               OR mv.attributed_revenue != d.attributed_revenue
        )
    """)

    touched_shopper_stale = exists(
        select(1)
        .select_from(CampaignEvent)
        .where(
            CampaignEvent.campaign_id == Campaign.campaign_id,
            CampaignEvent.shopper_id.is_not(None),
            or_(
                _expired_open_shopper_journey_exists(
                    CampaignEvent, CampaignEvent.shopper_id, journey_expiration_cutoff
                ),
                exists(
                    select(1)
                    .where(
                        EntityDomainActivity.entity_type == "shopper",
                        EntityDomainActivity.entity_id == CampaignEvent.shopper_id,
                        EntityDomainActivity.domain.in_(["shopper", "campaign"]),
                        ~exists(
                            select(1)
                            .where(
                                EntityProcessingState.entity_type == "shopper",
                                EntityProcessingState.entity_id == CampaignEvent.shopper_id,
                                EntityProcessingState.target_type == TARGET_SHOPPER_JOURNEY,
                                EntityProcessingState.last_generation_status == "SUCCESS",
                                EntityProcessingState.last_generated_at.is_not(None),
                                EntityProcessingState.last_generated_at >= EntityDomainActivity.last_activity_at,
                            )
                            .correlate(CampaignEvent, EntityDomainActivity)
                        ),
                    )
                    .correlate(CampaignEvent)
                ),
                exists(
                    select(1)
                    .where(
                        EntityDomainActivity.entity_type == "shopper",
                        EntityDomainActivity.entity_id == CampaignEvent.shopper_id,
                        EntityDomainActivity.domain.in_(["profile", "journey", "shopper"]),
                        ~exists(
                            select(1)
                            .where(
                                EntityProcessingState.entity_type == "shopper",
                                EntityProcessingState.entity_id == CampaignEvent.shopper_id,
                                EntityProcessingState.target_type == TARGET_SEGMENT_MEMBERSHIP,
                                EntityProcessingState.last_generation_status == "SUCCESS",
                                EntityProcessingState.last_generated_at.is_not(None),
                                EntityProcessingState.last_generated_at >= EntityDomainActivity.last_activity_at,
                            )
                            .correlate(CampaignEvent, EntityDomainActivity)
                        ),
                    )
                    .correlate(CampaignEvent)
                ),
            ),
        )
        .correlate(Campaign)
    )

    return c_start_date, c_end_date, effective_source_wm, mv_fresh, touched_shopper_stale


async def discover_eligible_campaign_summary_candidates(
    session: AsyncSession,
    *,
    eval_time: datetime,
    watched_domains: Iterable[str],
    journey_expiration_cutoff: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    limit: int,
    campaign_id_filter: Optional[uuid.UUID] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    """Discover eligible CAMPAIGN_SUMMARY candidates (excludes drafts; active/paused are current;
    completed campaigns are historical is_current=False yet remain refreshable).

    Accounts for:
    - Direct campaign and campaign-analytics domain activity.
    - Correlated attribution/journey updates (ShopperJourney, Order, ShopperSegmentMember).
    - Materialized view freshness (campaign_analytics MV matching campaign_analytics_daily).
    - Readiness of touched shoppers' deterministic journey/segment state.
    """
    c_start_date, c_end_date, effective_source_wm, mv_fresh, touched_shopper_stale = (
        _build_campaign_summary_expressions(
            eval_time=eval_time,
            watched_domains=watched_domains,
            journey_expiration_cutoff=journey_expiration_cutoff,
        )
    )
    expected_is_current = Campaign.status != "completed"

    conditions = [
        Campaign.status != "draft",
        mv_fresh,
        ~touched_shopper_stale,
        _refreshable_kps_clause(
            effective_source_wm,
            stale_processing_cutoff,
            failed_cooldown_cutoff,
            max_consecutive_failures,
            expected_is_current_expr=expected_is_current,
        ),
    ]
    if campaign_id_filter is not None:
        conditions.append(Campaign.campaign_id == campaign_id_filter)
    if start_date is not None:
        conditions.append(c_end_date >= start_date)
    if end_date is not None:
        conditions.append(c_start_date <= end_date)

    stmt = (
        select(
            Campaign.campaign_id,
            Campaign.merchant_id,
            Campaign.status,
            effective_source_wm.label("source_watermark"),
        )
        .outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.CAMPAIGN_SUMMARY.value,
                KnowledgeProcessingState.entity_type == "campaign",
                KnowledgeProcessingState.entity_id == Campaign.campaign_id,
            ),
        )
        .where(*conditions)
        .order_by(
            KnowledgeProcessingState.last_attempted_at.asc().nullsfirst(),
            Campaign.campaign_id.asc(),
        )
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [
        KnowledgeDiscoveryCandidate(
            knowledge_type=KnowledgeType.CAMPAIGN_SUMMARY.value,
            entity_type="campaign",
            entity_id=row.campaign_id,
            merchant_id=row.merchant_id,
            period_start=None,
            period_end=None,
            is_current=(row.status != "completed"),
            source_watermark=row.source_watermark,
            as_of=eval_time,
        )
        for row in rows
    ]


async def discover_eligible_merchant_performance_candidates(
    session: AsyncSession,
    *,
    eval_time: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    limit: int,
    merchant_id_filter: Optional[uuid.UUID] = None,
    period_start_filter: Optional[date] = None,
    period_end_filter: Optional[date] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    """Discover closed-month MERCHANT_PERFORMANCE candidates with complete platform daily analytics coverage."""
    current_month_start = eval_time.date().replace(day=1)
    params: dict[str, Any] = {
        "current_month_start": current_month_start,
        "stale_cutoff": stale_processing_cutoff,
        "cooldown_cutoff": failed_cooldown_cutoff,
        "max_failures": max_consecutive_failures,
        "k_type": KnowledgeType.MERCHANT_PERFORMANCE.value,
        "limit": limit,
    }
    if merchant_id_filter is not None:
        params["merchant_id_filter"] = merchant_id_filter
    if period_start_filter is not None:
        params["period_start_filter"] = period_start_filter
    if period_end_filter is not None:
        params["period_end_filter"] = period_end_filter
    if start_date is not None:
        params["range_start_date"] = start_date
    if end_date is not None:
        params["range_end_date"] = end_date

    stmt = text(f"""
        WITH closed_merchant_months AS (
            SELECT DISTINCT
                mmd.merchant_id,
                CAST(date_trunc('month', mmd.metric_date) AS DATE) AS period_start,
                CAST((date_trunc('month', mmd.metric_date) + interval '1 month - 1 day') AS DATE) AS period_end,
                GREATEST(
                    CAST(date_trunc('month', mmd.metric_date) AS DATE),
                    CAST(timezone('UTC', m.created_at) AS DATE)
                ) AS expected_start
            FROM merchant_metrics_daily mmd
            JOIN merchants m ON m.merchant_id = mmd.merchant_id
            WHERE mmd.metric_date < :current_month_start
        )
        SELECT
            cmm.merchant_id,
            cmm.period_start,
            cmm.period_end
        FROM closed_merchant_months cmm
        LEFT JOIN knowledge_processing_states kps
               ON kps.knowledge_type = :k_type
              AND kps.entity_type = 'merchant'
              AND kps.entity_id = cmm.merchant_id
              AND kps.period_start = cmm.period_start
              AND kps.period_end = cmm.period_end
        WHERE cmm.expected_start <= cmm.period_end
          AND (
              SELECT COUNT(DISTINCT pmd.metric_date)
              FROM platform_metrics_daily pmd
              WHERE pmd.metric_date >= cmm.expected_start
                AND pmd.metric_date <= cmm.period_end
          ) = ((cmm.period_end - cmm.expected_start) + 1)
          AND (
              kps.point_id IS NULL
              OR kps.status = 'PENDING'
              OR (kps.status = 'PROCESSING' AND (kps.last_attempted_at IS NULL OR kps.last_attempted_at < :stale_cutoff))
              OR (
                  kps.status = 'FAILED'
                  AND kps.consecutive_failures < :max_failures
                  AND (kps.last_attempted_at IS NULL OR kps.last_attempted_at <= :cooldown_cutoff)
              )
          )
          {"AND cmm.merchant_id = :merchant_id_filter" if merchant_id_filter is not None else ""}
          {"AND cmm.period_start = :period_start_filter" if period_start_filter is not None else ""}
          {"AND cmm.period_end = :period_end_filter" if period_end_filter is not None else ""}
          {"AND cmm.period_end >= :range_start_date" if start_date is not None else ""}
          {"AND cmm.period_end <= :range_end_date" if end_date is not None else ""}
        ORDER BY kps.last_attempted_at ASC NULLS FIRST, cmm.period_end DESC, cmm.merchant_id ASC
        LIMIT :limit
    """)
    rows = (await session.execute(stmt, params)).all()
    return [
        KnowledgeDiscoveryCandidate(
            knowledge_type=KnowledgeType.MERCHANT_PERFORMANCE.value,
            entity_type="merchant",
            entity_id=row.merchant_id,
            merchant_id=row.merchant_id,
            period_start=row.period_start,
            period_end=row.period_end,
            is_current=False,
            source_watermark=None,
            as_of=eval_time,
        )
        for row in rows
    ]


async def discover_eligible_platform_performance_candidates(
    session: AsyncSession,
    *,
    eval_time: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    limit: int,
    period_start_filter: Optional[date] = None,
    period_end_filter: Optional[date] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> list[KnowledgeDiscoveryCandidate]:
    """Discover closed-month PLATFORM_PERFORMANCE candidates gated on complete daily coverage
    from authoritative platform launch boundary (MIN(merchants.created_at)).
    """
    current_month_start = eval_time.date().replace(day=1)
    params: dict[str, Any] = {
        "current_month_start": current_month_start,
        "stale_cutoff": stale_processing_cutoff,
        "cooldown_cutoff": failed_cooldown_cutoff,
        "max_failures": max_consecutive_failures,
        "k_type": KnowledgeType.PLATFORM_PERFORMANCE.value,
        "limit": limit,
    }
    if period_start_filter is not None:
        params["period_start_filter"] = period_start_filter
    if period_end_filter is not None:
        params["period_end_filter"] = period_end_filter
    if start_date is not None:
        params["range_start_date"] = start_date
    if end_date is not None:
        params["range_end_date"] = end_date

    stmt = text(f"""
        WITH platform_lifecycle AS (
            SELECT MIN(CAST(timezone('UTC', created_at) AS DATE)) AS launch_date
            FROM merchants
        ),
        closed_platform_months AS (
            SELECT DISTINCT
                CAST(date_trunc('month', pmd.metric_date) AS DATE) AS period_start,
                CAST((date_trunc('month', pmd.metric_date) + interval '1 month - 1 day') AS DATE) AS period_end
            FROM platform_metrics_daily pmd
            WHERE pmd.metric_date < :current_month_start
        ),
        bounded_months AS (
            SELECT
                cpm.period_start,
                cpm.period_end,
                CASE
                    WHEN pl.launch_date IS NOT NULL THEN GREATEST(cpm.period_start, pl.launch_date)
                    ELSE cpm.period_start
                END AS expected_start
            FROM closed_platform_months cpm
            CROSS JOIN platform_lifecycle pl
        )
        SELECT
            bm.period_start,
            bm.period_end
        FROM bounded_months bm
        LEFT JOIN knowledge_processing_states kps
               ON kps.knowledge_type = :k_type
              AND kps.entity_type = 'platform'
              AND kps.entity_id IS NULL
              AND kps.period_start = bm.period_start
              AND kps.period_end = bm.period_end
        WHERE bm.expected_start <= bm.period_end
          AND (
              SELECT COUNT(DISTINCT pmd.metric_date)
              FROM platform_metrics_daily pmd
              WHERE pmd.metric_date >= bm.expected_start
                AND pmd.metric_date <= bm.period_end
          ) = (bm.period_end - bm.expected_start + 1)
          AND (
              kps.point_id IS NULL
              OR kps.status = 'PENDING'
              OR (kps.status = 'PROCESSING' AND (kps.last_attempted_at IS NULL OR kps.last_attempted_at < :stale_cutoff))
              OR (
                  kps.status = 'FAILED'
                  AND kps.consecutive_failures < :max_failures
                  AND (kps.last_attempted_at IS NULL OR kps.last_attempted_at <= :cooldown_cutoff)
              )
          )
          {"AND bm.period_start = :period_start_filter" if period_start_filter is not None else ""}
          {"AND bm.period_end = :period_end_filter" if period_end_filter is not None else ""}
          {"AND bm.period_end >= :range_start_date" if start_date is not None else ""}
          {"AND bm.period_end <= :range_end_date" if end_date is not None else ""}
        ORDER BY kps.last_attempted_at ASC NULLS FIRST, bm.period_end DESC
        LIMIT :limit
    """)
    rows = (await session.execute(stmt, params)).all()
    return [
        KnowledgeDiscoveryCandidate(
            knowledge_type=KnowledgeType.PLATFORM_PERFORMANCE.value,
            entity_type="platform",
            entity_id=None,
            merchant_id=None,
            period_start=row.period_start,
            period_end=row.period_end,
            is_current=False,
            source_watermark=None,
            as_of=eval_time,
        )
        for row in rows
    ]


def _empty_scope_counts(knowledge_type: str) -> KnowledgeScopeStatusCounts:
    return KnowledgeScopeStatusCounts(
        knowledge_type=knowledge_type,
        succeeded_current_count=0,
        remaining_eligible_count=0,
        deferred_retry_count=0,
        exhausted_failed_count=0,
        processing_count=0,
        blocked_unready_count=0,
    )


async def _run_orm_bucket_audit(
    session: AsyncSession,
    *,
    knowledge_type: str,
    from_clause: Any,
    scope_conditions: list[Any],
    ready_expr: Any,
    kps_eligible_expr: Any,
    max_consecutive_failures: int,
    is_newer_source_expr: Any = None,
) -> KnowledgeScopeStatusCounts:
    """Partition all in-scope rows into mutually exclusive completion/backlog buckets."""
    safe_ready = func.coalesce(ready_expr, False)
    eligible_cond = and_(safe_ready, kps_eligible_expr)
    is_failed = KnowledgeProcessingState.status == KnowledgeStatus.FAILED.value
    is_processing = KnowledgeProcessingState.status == KnowledgeStatus.PROCESSING.value

    if is_newer_source_expr is not None:
        exhausted_cond = and_(
            is_failed,
            KnowledgeProcessingState.consecutive_failures >= max_consecutive_failures,
            ~is_newer_source_expr,
        )
    else:
        exhausted_cond = and_(
            is_failed,
            KnowledgeProcessingState.consecutive_failures >= max_consecutive_failures,
        )

    bucket_expr = case(
        (eligible_cond, "eligible"),
        (exhausted_cond, "exhausted"),
        (is_failed, "deferred"),
        (is_processing, "processing"),
        (~safe_ready, "blocked"),
        else_="succeeded",
    ).label("bucket")

    stmt = (
        select(bucket_expr, func.count().label("cnt"))
        .select_from(from_clause)
        .where(*scope_conditions)
        .group_by(bucket_expr)
    )
    rows = (await session.execute(stmt)).all()
    counts = {row.bucket: int(row.cnt) for row in rows}
    return KnowledgeScopeStatusCounts(
        knowledge_type=knowledge_type,
        succeeded_current_count=counts.get("succeeded", 0),
        remaining_eligible_count=counts.get("eligible", 0),
        deferred_retry_count=counts.get("deferred", 0),
        exhausted_failed_count=counts.get("exhausted", 0),
        processing_count=counts.get("processing", 0),
        blocked_unready_count=counts.get("blocked", 0),
    )


async def _run_sql_monthly_audit(
    session: AsyncSession,
    *,
    knowledge_type: str,
    cte_sql: str,
    params: dict[str, Any],
) -> KnowledgeScopeStatusCounts:
    """Partition closed monthly rows into mutually exclusive completion/backlog buckets."""
    stmt = text(f"""
        {cte_sql}
        SELECT bucket, COUNT(*) AS cnt
        FROM (
            SELECT
                CASE
                    WHEN is_ready AND (
                        status IS NULL
                        OR status = 'PENDING'
                        OR (status = 'PROCESSING' AND (last_attempted_at IS NULL OR last_attempted_at < :stale_cutoff))
                        OR (
                            status = 'FAILED'
                            AND consecutive_failures < :max_failures
                            AND (last_attempted_at IS NULL OR last_attempted_at <= :cooldown_cutoff)
                        )
                    ) THEN 'eligible'
                    WHEN status = 'FAILED' AND consecutive_failures >= :max_failures THEN 'exhausted'
                    WHEN status = 'FAILED' THEN 'deferred'
                    WHEN status = 'PROCESSING' THEN 'processing'
                    WHEN NOT is_ready THEN 'blocked'
                    ELSE 'succeeded'
                END AS bucket
            FROM monthly_audit_rows
        ) categorized
        GROUP BY bucket
    """)
    rows = (await session.execute(stmt, params)).all()
    counts = {row.bucket: int(row.cnt) for row in rows}
    return KnowledgeScopeStatusCounts(
        knowledge_type=knowledge_type,
        succeeded_current_count=counts.get("succeeded", 0),
        remaining_eligible_count=counts.get("eligible", 0),
        deferred_retry_count=counts.get("deferred", 0),
        exhausted_failed_count=counts.get("exhausted", 0),
        processing_count=counts.get("processing", 0),
        blocked_unready_count=counts.get("blocked", 0),
    )


async def audit_knowledge_scope_status(
    session: AsyncSession,
    *,
    knowledge_type: KnowledgeType,
    eval_time: datetime,
    watched_domains: Iterable[str],
    prerequisite_targets: Iterable[str],
    journey_expiration_cutoff: datetime,
    stale_processing_cutoff: datetime,
    failed_cooldown_cutoff: datetime,
    max_consecutive_failures: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> KnowledgeScopeStatusCounts:
    """Audit authoritative completion, remaining-eligible, deferred, exhausted, processing,
    and blocked/unready counts for a single KnowledgeType bootstrap scope.
    """
    watched_list = list(watched_domains)

    if knowledge_type == KnowledgeType.MERCHANT_SUMMARY:
        source_wm_subq = (
            select(func.max(EntityDomainActivity.last_activity_at))
            .where(
                EntityDomainActivity.entity_type == "merchant",
                EntityDomainActivity.entity_id == Merchant.merchant_id,
                EntityDomainActivity.domain.in_(watched_list),
            )
            .correlate(Merchant)
            .scalar_subquery()
        )
        from_clause = Merchant.__table__.outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.MERCHANT_SUMMARY.value,
                KnowledgeProcessingState.entity_type == "merchant",
                KnowledgeProcessingState.entity_id == Merchant.merchant_id,
            ),
        )
        ready_expr = and_(
            source_wm_subq.is_not(None),
            *_deterministic_prerequisites_ready(
                Merchant,
                "merchant",
                Merchant.merchant_id,
                prerequisite_targets,
                journey_expiration_cutoff,
            ),
        )
        scope_cond = [
            or_(
                Merchant.app_install_status == "installed",
                source_wm_subq.is_not(None),
                KnowledgeProcessingState.point_id.is_not(None),
            )
        ]
        return await _run_orm_bucket_audit(
            session,
            knowledge_type=knowledge_type.value,
            from_clause=from_clause,
            scope_conditions=scope_cond,
            ready_expr=ready_expr,
            kps_eligible_expr=_refreshable_kps_clause(
                source_wm_subq,
                stale_processing_cutoff,
                failed_cooldown_cutoff,
                max_consecutive_failures,
            ),
            max_consecutive_failures=max_consecutive_failures,
            is_newer_source_expr=_is_newer_source_expr(source_wm_subq),
        )

    if knowledge_type == KnowledgeType.SHOPPER_BEHAVIOUR:
        source_wm_subq = (
            select(func.max(EntityDomainActivity.last_activity_at))
            .where(
                EntityDomainActivity.entity_type == "shopper",
                EntityDomainActivity.entity_id == Shopper.shopper_id,
                EntityDomainActivity.domain.in_(watched_list),
            )
            .correlate(Shopper)
            .scalar_subquery()
        )
        from_clause = Shopper.__table__.outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.SHOPPER_BEHAVIOUR.value,
                KnowledgeProcessingState.entity_type == "shopper",
                KnowledgeProcessingState.entity_id == Shopper.shopper_id,
            ),
        )
        ready_expr = and_(
            source_wm_subq.is_not(None),
            *_deterministic_prerequisites_ready(
                Shopper,
                "shopper",
                Shopper.shopper_id,
                prerequisite_targets,
                journey_expiration_cutoff,
            ),
        )
        return await _run_orm_bucket_audit(
            session,
            knowledge_type=knowledge_type.value,
            from_clause=from_clause,
            scope_conditions=[],
            ready_expr=ready_expr,
            kps_eligible_expr=_refreshable_kps_clause(
                source_wm_subq,
                stale_processing_cutoff,
                failed_cooldown_cutoff,
                max_consecutive_failures,
            ),
            max_consecutive_failures=max_consecutive_failures,
            is_newer_source_expr=_is_newer_source_expr(source_wm_subq),
        )

    if knowledge_type == KnowledgeType.SHOPPER_JOURNEY:
        journey_date_utc = cast(
            func.timezone("UTC", func.coalesce(ShopperJourney.ended_at, ShopperJourney.started_at)),
            Date,
        )
        scope_cond: list[Any] = [ShopperJourney.journey_status.in_(["CONVERTED", "NON_CONVERTING"])]
        if start_date is not None:
            scope_cond.append(journey_date_utc >= start_date)
        if end_date is not None:
            scope_cond.append(journey_date_utc <= end_date)
        from_clause = ShopperJourney.__table__.outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.SHOPPER_JOURNEY.value,
                KnowledgeProcessingState.entity_type == "journey",
                KnowledgeProcessingState.entity_id == ShopperJourney.journey_id,
            ),
        )
        ready_expr = and_(
            *_deterministic_prerequisites_ready(
                ShopperJourney,
                "shopper",
                ShopperJourney.shopper_id,
                prerequisite_targets,
                journey_expiration_cutoff,
            )
        )
        return await _run_orm_bucket_audit(
            session,
            knowledge_type=knowledge_type.value,
            from_clause=from_clause,
            scope_conditions=scope_cond,
            ready_expr=ready_expr,
            kps_eligible_expr=_historical_kps_clause(
                stale_processing_cutoff,
                failed_cooldown_cutoff,
                max_consecutive_failures,
            ),
            max_consecutive_failures=max_consecutive_failures,
            is_newer_source_expr=None,
        )

    if knowledge_type == KnowledgeType.CAMPAIGN_SUMMARY:
        c_start_date, c_end_date, effective_source_wm, mv_fresh, touched_shopper_stale = (
            _build_campaign_summary_expressions(
                eval_time=eval_time,
                watched_domains=watched_list,
                journey_expiration_cutoff=journey_expiration_cutoff,
            )
        )
        scope_cond = [Campaign.status != "draft"]
        if start_date is not None:
            scope_cond.append(c_end_date >= start_date)
        if end_date is not None:
            scope_cond.append(c_start_date <= end_date)
        from_clause = Campaign.__table__.outerjoin(
            KnowledgeProcessingState,
            and_(
                KnowledgeProcessingState.knowledge_type == KnowledgeType.CAMPAIGN_SUMMARY.value,
                KnowledgeProcessingState.entity_type == "campaign",
                KnowledgeProcessingState.entity_id == Campaign.campaign_id,
            ),
        )
        return await _run_orm_bucket_audit(
            session,
            knowledge_type=knowledge_type.value,
            from_clause=from_clause,
            scope_conditions=scope_cond,
            ready_expr=and_(mv_fresh, ~touched_shopper_stale),
            kps_eligible_expr=_refreshable_kps_clause(
                effective_source_wm,
                stale_processing_cutoff,
                failed_cooldown_cutoff,
                max_consecutive_failures,
                expected_is_current_expr=(Campaign.status != "completed"),
            ),
            max_consecutive_failures=max_consecutive_failures,
            is_newer_source_expr=_is_newer_source_expr(effective_source_wm),
        )

    current_month_start = eval_time.date().replace(day=1)
    params: dict[str, Any] = {
        "current_month_start": current_month_start,
        "stale_cutoff": stale_processing_cutoff,
        "cooldown_cutoff": failed_cooldown_cutoff,
        "max_failures": max_consecutive_failures,
        "k_type": knowledge_type.value,
    }
    if start_date is not None:
        params["range_start_date"] = start_date
    if end_date is not None:
        params["range_end_date"] = end_date

    if knowledge_type == KnowledgeType.MERCHANT_PERFORMANCE:
        range_pred = ""
        if start_date is not None:
            range_pred += " AND cmm.period_end >= :range_start_date"
        if end_date is not None:
            range_pred += " AND cmm.period_end <= :range_end_date"
        cte_sql = f"""
            WITH closed_merchant_months AS (
                SELECT DISTINCT
                    mmd.merchant_id,
                    CAST(date_trunc('month', mmd.metric_date) AS DATE) AS period_start,
                    CAST((date_trunc('month', mmd.metric_date) + interval '1 month - 1 day') AS DATE) AS period_end,
                    GREATEST(
                        CAST(date_trunc('month', mmd.metric_date) AS DATE),
                        CAST(timezone('UTC', m.created_at) AS DATE)
                    ) AS expected_start
                FROM merchant_metrics_daily mmd
                JOIN merchants m ON m.merchant_id = mmd.merchant_id
                WHERE mmd.metric_date < :current_month_start
            ),
            monthly_audit_rows AS (
                SELECT
                    kps.status,
                    kps.consecutive_failures,
                    kps.last_attempted_at,
                    (
                        cmm.expected_start <= cmm.period_end
                        AND (
                            SELECT COUNT(DISTINCT pmd.metric_date)
                            FROM platform_metrics_daily pmd
                            WHERE pmd.metric_date >= cmm.expected_start
                              AND pmd.metric_date <= cmm.period_end
                        ) = ((cmm.period_end - cmm.expected_start) + 1)
                    ) AS is_ready
                FROM closed_merchant_months cmm
                LEFT JOIN knowledge_processing_states kps
                       ON kps.knowledge_type = :k_type
                      AND kps.entity_type = 'merchant'
                      AND kps.entity_id = cmm.merchant_id
                      AND kps.period_start = cmm.period_start
                      AND kps.period_end = cmm.period_end
                WHERE 1=1 {range_pred}
            )
        """
        return await _run_sql_monthly_audit(
            session, knowledge_type=knowledge_type.value, cte_sql=cte_sql, params=params
        )

    if knowledge_type == KnowledgeType.PLATFORM_PERFORMANCE:
        range_pred = ""
        if start_date is not None:
            range_pred += " AND bm.period_end >= :range_start_date"
        if end_date is not None:
            range_pred += " AND bm.period_end <= :range_end_date"
        cte_sql = f"""
            WITH platform_lifecycle AS (
                SELECT MIN(CAST(timezone('UTC', created_at) AS DATE)) AS launch_date
                FROM merchants
            ),
            closed_platform_months AS (
                SELECT DISTINCT
                    CAST(date_trunc('month', pmd.metric_date) AS DATE) AS period_start,
                    CAST((date_trunc('month', pmd.metric_date) + interval '1 month - 1 day') AS DATE) AS period_end
                FROM platform_metrics_daily pmd
                WHERE pmd.metric_date < :current_month_start
            ),
            bounded_months AS (
                SELECT
                    cpm.period_start,
                    cpm.period_end,
                    CASE
                        WHEN pl.launch_date IS NOT NULL THEN GREATEST(cpm.period_start, pl.launch_date)
                        ELSE cpm.period_start
                    END AS expected_start
                FROM closed_platform_months cpm
                CROSS JOIN platform_lifecycle pl
            ),
            monthly_audit_rows AS (
                SELECT
                    kps.status,
                    kps.consecutive_failures,
                    kps.last_attempted_at,
                    (
                        bm.expected_start <= bm.period_end
                        AND (
                            SELECT COUNT(DISTINCT pmd.metric_date)
                            FROM platform_metrics_daily pmd
                            WHERE pmd.metric_date >= bm.expected_start
                              AND pmd.metric_date <= bm.period_end
                        ) = (bm.period_end - bm.expected_start + 1)
                    ) AS is_ready
                FROM bounded_months bm
                LEFT JOIN knowledge_processing_states kps
                       ON kps.knowledge_type = :k_type
                      AND kps.entity_type = 'platform'
                      AND kps.entity_id IS NULL
                      AND kps.period_start = bm.period_start
                      AND kps.period_end = bm.period_end
                WHERE 1=1 {range_pred}
            )
        """
        return await _run_sql_monthly_audit(
            session, knowledge_type=knowledge_type.value, cte_sql=cte_sql, params=params
        )

    return _empty_scope_counts(knowledge_type.value)
