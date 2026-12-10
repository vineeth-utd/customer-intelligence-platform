from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Any, List, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.db.session as db_session_mod
from app.config.settings import settings
from app.db.locks import LOCK_ANALYTICS_PIPELINE, LOCK_HISTORICAL_BOOTSTRAP, try_advisory_lock

from app.data_access.analytics import (
    generate_merchant_metrics_daily,
    generate_platform_metrics_daily,
    generate_feature_metrics_daily,
    generate_campaign_analytics_daily,
    get_platform_summary as da_get_platform_summary,
    get_platform_metrics_trend as da_get_platform_metrics_trend,
    get_platform_period_summary as da_get_platform_period_summary,
    get_feature_metrics_summary as da_get_feature_metrics_summary,
    get_merchant_metrics_summary as da_get_merchant_metrics_summary,
    get_merchant_metrics_trend as da_get_merchant_metrics_trend,
    get_campaign_analytics_summary as da_get_campaign_analytics_summary,
    get_campaign_analytics_by_campaign_id as da_get_campaign_analytics_by_campaign_id,
    get_conversion_funnel as da_get_conversion_funnel,
    get_shopper_journey_analytics as da_get_shopper_journey_analytics,
    get_shopper_behavior_analytics as da_get_shopper_behavior_analytics,
    get_revenue_analytics as da_get_revenue_analytics,
    get_campaign_performance as da_get_campaign_performance,
    get_campaign_attribution as da_get_campaign_attribution,
    get_campaign_journey_correlation as da_get_campaign_journey_correlation,
    get_campaign_audience_analysis as da_get_campaign_audience_analysis,
    refresh_aggregate_views as da_refresh_aggregate_views,
)
from app.data_access.campaign import get_campaign
from app.data_access.merchant import get_merchant_by_id
from app.data_access.processing_state import record_domain_activity
from app.services.analytics_rules import calculate_period_growth
from app.schemas.analytics import (
    CampaignAnalyticsResult,
    CampaignAttributionResult,
    CampaignAudienceAnalysisResult,
    CampaignJourneyCorrelationResult,
    CampaignPerformanceDetailResult,
    ConversionFunnelResult,
    FeatureMetricsResult,
    MerchantMetricsSummaryResult,
    MerchantMetricsTrendResult,
    PlatformSummaryResult,
    PlatformTrendResult,
    RevenueAnalyticsResult,
    ShopperBehaviorAnalyticsResult,
    ShopperJourneyAnalyticsResult,
)


logger = logging.getLogger(__name__)


def resolve_analytics_date_range(
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    reference_time: datetime | None = None,
    lookback_days: int | None = None,
) -> list[date]:
    """Resolve the ordered list of UTC metric dates for analytics generation."""
    if start_date is not None and end_date is not None:
        if start_date > end_date:
            raise ValueError(f"start_date ({start_date}) must not be greater than end_date ({end_date})")
        dates_to_compute: list[date] = []
        curr = start_date
        while curr <= end_date:
            dates_to_compute.append(curr)
            curr += timedelta(days=1)
        return dates_to_compute

    if start_date is not None or end_date is not None:
        raise ValueError("Both start_date and end_date must be provided for historical backfill")

    ref_dt = reference_time or datetime.now(timezone.utc)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    else:
        ref_dt = ref_dt.astimezone(timezone.utc)

    days = settings.analytics_job_lookback_days if lookback_days is None else lookback_days
    return [(ref_dt - timedelta(days=i)).date() for i in reversed(range(days + 1))]


@asynccontextmanager
async def _analytics_lock_context(acquire_lock: bool):
    if not acquire_lock:
        yield
        return
    async with try_advisory_lock(
        LOCK_ANALYTICS_PIPELINE,
        "analytics_pipeline",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
    ):
        yield


async def generate_daily_metrics(session: AsyncSession, metric_date: date) -> None:
    """
    Idempotent analytical business processing.
    Delegates to set-based PostgreSQL aggregations to rebuild derived state for a UTC calendar boundary.
    """
    await generate_merchant_metrics_daily(session, metric_date)
    await generate_platform_metrics_daily(session, metric_date)
    await generate_feature_metrics_daily(session, metric_date)
    campaign_ids = await generate_campaign_analytics_daily(session, metric_date)
    now = datetime.now(timezone.utc)
    for c_id in campaign_ids:
        await record_domain_activity(session, "campaign", c_id, "analytics", now)


async def refresh_aggregate_views(session: AsyncSession) -> None:
    """
    Refresh the materialized views summarizing lifetime/current performance.
    """
    await da_refresh_aggregate_views(session)


async def run_daily_metrics_range(
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    reference_time: datetime | None = None,
    acquire_lock: bool = True,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> list[date]:
    """Recompute daily metrics in ascending chronological order with per-date commits."""
    dates_to_compute = resolve_analytics_date_range(
        start_date=start_date,
        end_date=end_date,
        reference_time=reference_time,
    )
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal

    async with _analytics_lock_context(acquire_lock):
        for metric_date in dates_to_compute:
            logger.info("Generating daily metrics for %s", metric_date)
            try:
                async with active_session_factory() as session:
                    await generate_daily_metrics(session, metric_date)
                    await session.commit()
            except Exception as exc:
                logger.error("Failed to generate daily metrics for %s", metric_date, exc_info=exc)
                raise

    return dates_to_compute


async def run_refresh_aggregate_views(
    *,
    acquire_lock: bool = True,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """Refresh aggregate materialized views outside transaction blocks."""
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal

    async with _analytics_lock_context(acquire_lock):
        logger.info("Refreshing aggregate materialized views.")
        try:
            async with active_session_factory() as session:
                await refresh_aggregate_views(session)
            logger.info("Materialized views refreshed successfully.")
        except Exception as exc:
            logger.error("Failed to refresh materialized views", exc_info=exc)
            raise


async def run_analytics_pipeline(
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    reference_time: datetime | None = None,
    acquire_lock: bool = True,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> list[date]:
    """Execute full daily metrics generation followed by materialized view refresh under one lock."""
    async with _analytics_lock_context(acquire_lock):
        computed_dates = await run_daily_metrics_range(
            start_date=start_date,
            end_date=end_date,
            reference_time=reference_time,
            acquire_lock=False,
            session_factory=session_factory,
        )
        await run_refresh_aggregate_views(
            acquire_lock=False,
            session_factory=session_factory,
        )
        return computed_dates

async def get_platform_summary(session: AsyncSession) -> Optional[PlatformSummaryResult]:
    return await da_get_platform_summary(session)

async def get_platform_metrics_trend(session: AsyncSession, start_date: date, end_date: date) -> List[PlatformTrendResult]:
    return await da_get_platform_metrics_trend(session, start_date, end_date)

async def get_platform_period_summary(
    session: AsyncSession, start_date: date, end_date: date
) -> Optional[dict[str, Any]]:
    """Retrieve platform-wide performance aggregates over a closed period."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    return await da_get_platform_period_summary(session, start_date, end_date)

async def get_feature_metrics_summary(session: AsyncSession) -> List[FeatureMetricsResult]:
    return await da_get_feature_metrics_summary(session)

async def get_merchant_metrics_summary(session: AsyncSession, merchant_id: UUID, start_date: date, end_date: date) -> Optional[MerchantMetricsSummaryResult]:
    return await da_get_merchant_metrics_summary(session, merchant_id, start_date, end_date)

async def get_merchant_metrics_trend(session: AsyncSession, merchant_id: UUID, start_date: date, end_date: date) -> List[MerchantMetricsTrendResult]:
    return await da_get_merchant_metrics_trend(session, merchant_id, start_date, end_date)

async def get_campaign_analytics_for_merchant(session: AsyncSession, merchant_id: UUID) -> List[CampaignAnalyticsResult]:
    return await da_get_campaign_analytics_summary(session, merchant_id)

async def get_campaign_analytics_for_campaign(
    session: AsyncSession, campaign_id: UUID
) -> Optional[CampaignAnalyticsResult]:
    """Retrieve lifetime/current campaign analytics summary for a specific campaign."""
    return await da_get_campaign_analytics_by_campaign_id(session, campaign_id)


async def get_conversion_funnel(
    session: AsyncSession, merchant_id: UUID, start_date: date, end_date: date
) -> Optional[ConversionFunnelResult]:
    """Retrieve store-level conversion funnel and engagement metrics."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    merchant = await get_merchant_by_id(session, merchant_id)
    if not merchant:
        return None
    return await da_get_conversion_funnel(session, merchant_id, start_date, end_date)


async def get_shopper_journey_analytics(
    session: AsyncSession, merchant_id: UUID, start_date: date, end_date: date
) -> Optional[ShopperJourneyAnalyticsResult]:
    """Retrieve Shopper Journey multi-touch outcome and funnel analytics."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    merchant = await get_merchant_by_id(session, merchant_id)
    if not merchant:
        return None
    return await da_get_shopper_journey_analytics(session, merchant_id, start_date, end_date)


async def get_shopper_behavior_analytics(
    session: AsyncSession, merchant_id: UUID, start_date: date, end_date: date
) -> Optional[ShopperBehaviorAnalyticsResult]:
    """Retrieve store-level shopper behavioral analytics."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    merchant = await get_merchant_by_id(session, merchant_id)
    if not merchant:
        return None
    return await da_get_shopper_behavior_analytics(session, merchant_id, start_date, end_date)


async def get_revenue_analytics(
    session: AsyncSession, merchant_id: UUID, start_date: date, end_date: date
) -> Optional[RevenueAnalyticsResult]:
    """Retrieve revenue, order, and comparative period analytics."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    merchant = await get_merchant_by_id(session, merchant_id)
    if not merchant:
        return None
    return await da_get_revenue_analytics(session, merchant_id, start_date, end_date)


async def get_campaign_performance(
    session: AsyncSession, campaign_id: UUID, start_date: date, end_date: date
) -> Optional[CampaignPerformanceDetailResult]:
    """Retrieve detailed campaign delivery, engagement trends, and period comparison."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    campaign = await get_campaign(session, campaign_id)
    if not campaign:
        return None
    return await da_get_campaign_performance(session, campaign_id, start_date, end_date)


async def get_campaign_attribution(
    session: AsyncSession, campaign_id: UUID, start_date: date, end_date: date
) -> Optional[CampaignAttributionResult]:
    """Retrieve multi-perspective deterministic attribution for a campaign."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    campaign = await get_campaign(session, campaign_id)
    if not campaign:
        return None
    return await da_get_campaign_attribution(session, campaign_id, start_date, end_date)


async def get_campaign_journey_correlation(
    session: AsyncSession, campaign_id: UUID, start_date: date, end_date: date
) -> Optional[CampaignJourneyCorrelationResult]:
    """Retrieve shopper journey outcome distribution and drop-offs for journeys touched by a campaign."""
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    campaign = await get_campaign(session, campaign_id)
    if not campaign:
        return None
    return await da_get_campaign_journey_correlation(session, campaign_id, start_date, end_date)


async def get_campaign_audience_analysis(
    session: AsyncSession, campaign_id: UUID
) -> Optional[CampaignAudienceAnalysisResult]:
    """Retrieve reach, engagement, and conversion analysis across target and current segments for a campaign."""
    campaign = await get_campaign(session, campaign_id)
    if not campaign:
        return None
    return await da_get_campaign_audience_analysis(session, campaign_id)


