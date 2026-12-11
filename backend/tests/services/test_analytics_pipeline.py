import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.data_access.shopper import upsert_shopper
from app.db.locks import (
    LOCK_ANALYTICS_PIPELINE,
    LOCK_HISTORICAL_BOOTSTRAP,
    AdvisoryLockError,
    try_advisory_lock,
)
from app.models.campaign import Campaign
from app.models.event import CampaignEvent, ShopperEvent
from app.models.merchant import Merchant
from app.models.metrics import (
    CampaignAnalyticsDaily,
    FeatureMetricsDaily,
    MerchantMetricsDaily,
    PlatformMetricsDaily,
)
from app.models.order import Order
from app.models.processing_state import EntityDomainActivity
from app.models.shopper import ShopperSegment
from app.services.analytics import (
    get_campaign_analytics_for_campaign,
    get_feature_metrics_summary,
    get_platform_summary,
    resolve_analytics_date_range,
    run_analytics_pipeline,
    run_daily_metrics_range,
    run_refresh_aggregate_views,
)


def test_resolve_analytics_date_range_stable_across_midnight_retry():
    # Simulated DAG run scheduled at 23:59:50Z, even if retried after midnight UTC
    ref_time = datetime(2026, 12, 8, 23, 59, 50, tzinfo=timezone.utc)
    attempt_1_dates = resolve_analytics_date_range(reference_time=ref_time, lookback_days=1)
    attempt_2_dates = resolve_analytics_date_range(reference_time=ref_time, lookback_days=1)

    assert attempt_1_dates == [date(2026, 12, 7), date(2026, 12, 8)]
    assert attempt_2_dates == attempt_1_dates

    # Explicit historical range overrides reference_time
    explicit_dates = resolve_analytics_date_range(
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 3),
        reference_time=ref_time,
    )
    assert explicit_dates == [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)]


@pytest.mark.asyncio
async def test_advisory_lock_prevents_overlap_and_releases_on_error(test_engine_fixture):
    async with try_advisory_lock(LOCK_ANALYTICS_PIPELINE, "analytics_pipeline", lock_engine=test_engine_fixture):
        with pytest.raises(AdvisoryLockError, match="already in progress"):
            async with try_advisory_lock(
                LOCK_ANALYTICS_PIPELINE, "analytics_pipeline", lock_engine=test_engine_fixture
            ):
                pass

    # Lock was released; verify release even after inner exception
    with pytest.raises(RuntimeError, match="inner error"):
        async with try_advisory_lock(LOCK_ANALYTICS_PIPELINE, "analytics_pipeline", lock_engine=test_engine_fixture):
            raise RuntimeError("inner error")

    async with try_advisory_lock(LOCK_ANALYTICS_PIPELINE, "analytics_pipeline", lock_engine=test_engine_fixture):
        pass


@pytest.mark.asyncio
async def test_advisory_lock_respects_bootstrap_exclusivity_lock(test_engine_fixture):
    async with try_advisory_lock(LOCK_HISTORICAL_BOOTSTRAP, "historical_bootstrap", lock_engine=test_engine_fixture):
        with pytest.raises(AdvisoryLockError, match="exclusive lock"):
            async with try_advisory_lock(
                LOCK_ANALYTICS_PIPELINE,
                "analytics_pipeline",
                shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
                lock_engine=test_engine_fixture,
            ):
                pass


@pytest.mark.asyncio
async def test_advisory_lock_invalidates_connection_on_unlock_false_and_preserves_workflow_error():
    shared_ok = MagicMock()
    shared_ok.scalar.return_value = True
    exclusive_ok = MagicMock()
    exclusive_ok.scalar.return_value = True
    unlock_false = MagicMock()
    unlock_false.scalar.return_value = False
    guard_unlock_ok = MagicMock()
    guard_unlock_ok.scalar.return_value = True

    mock_conn = AsyncMock()
    mock_conn.execution_options = AsyncMock(return_value=mock_conn)
    mock_conn.execute = AsyncMock(side_effect=[shared_ok, exclusive_ok, unlock_false, guard_unlock_ok])
    mock_conn.invalidate = AsyncMock()

    mock_connect_ctx = AsyncMock()
    mock_connect_ctx.__aenter__.return_value = mock_conn
    mock_connect_ctx.__aexit__.return_value = False
    mock_engine = MagicMock()
    mock_engine.connect.return_value = mock_connect_ctx

    with pytest.raises(RuntimeError, match="workflow failure"):
        async with try_advisory_lock(
            LOCK_ANALYTICS_PIPELINE,
            "analytics_pipeline",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=mock_engine,
        ):
            raise RuntimeError("workflow failure")

    mock_conn.invalidate.assert_awaited_once()
    assert mock_conn.execute.await_count == 4


@pytest.mark.asyncio
async def test_advisory_lock_handles_cancellation_during_cleanup_and_invalidates_connection():
    shared_ok = MagicMock()
    shared_ok.scalar.return_value = True
    exclusive_ok = MagicMock()
    exclusive_ok.scalar.return_value = True
    guard_unlock_ok = MagicMock()
    guard_unlock_ok.scalar.return_value = True

    mock_conn = AsyncMock()
    mock_conn.execution_options = AsyncMock(return_value=mock_conn)
    mock_conn.execute = AsyncMock(
        side_effect=[shared_ok, exclusive_ok, asyncio.CancelledError(), guard_unlock_ok]
    )
    mock_conn.invalidate = AsyncMock()

    mock_connect_ctx = AsyncMock()
    mock_connect_ctx.__aenter__.return_value = mock_conn
    mock_connect_ctx.__aexit__.return_value = False
    mock_engine = MagicMock()
    mock_engine.connect.return_value = mock_connect_ctx

    # Without an inner workflow error, cleanup cancellation still unlocks guards, invalidates conn, and raises CancelledError
    with pytest.raises(asyncio.CancelledError):
        async with try_advisory_lock(
            LOCK_ANALYTICS_PIPELINE,
            "analytics_pipeline",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=mock_engine,
        ):
            pass

    mock_conn.invalidate.assert_awaited_once()
    assert mock_conn.execute.await_count == 4

    # With an inner workflow error, cleanup unlock failure/cancellation still invalidates conn and preserves original error
    mock_conn.invalidate.reset_mock()
    mock_conn.execute = AsyncMock(
        side_effect=[shared_ok, exclusive_ok, RuntimeError("unlock db error"), guard_unlock_ok]
    )
    with pytest.raises(ValueError, match="original workflow exception"):
        async with try_advisory_lock(
            LOCK_ANALYTICS_PIPELINE,
            "analytics_pipeline",
            shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
            lock_engine=mock_engine,
        ):
            raise ValueError("original workflow exception")

    mock_conn.invalidate.assert_awaited_once()
    assert mock_conn.execute.await_count == 4


@pytest.mark.asyncio
async def test_two_task_analytics_pipeline_matches_legacy_job_and_is_idempotent(db_session: AsyncSession):
    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()
    segment_id = uuid.uuid4()
    campaign_id = uuid.uuid4()
    order_id = uuid.uuid4()
    session_id = uuid.uuid4()
    metric_day = date(2026, 10, 12)
    event_ts = datetime(2026, 10, 12, 14, 0, 0, tzinfo=timezone.utc)

    await db_session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="AF3 Equivalence Merchant",
            email=f"af3-{merchant_id}@example.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    await upsert_shopper(db_session, merchant_id, shopper_id, event_ts)
    await db_session.execute(
        pg_insert(ShopperSegment).values(
            segment_id=segment_id,
            merchant_id=merchant_id,
            segment_name="AF3 Test Segment",
            segment_definition={"rule": "all"},
        )
    )
    await db_session.execute(
        pg_insert(Campaign).values(
            campaign_id=campaign_id,
            merchant_id=merchant_id,
            segment_id=segment_id,
            campaign_name="AF3 Equivalence Campaign",
            campaign_type="promotional",
            campaign_medium="email",
            status="active",
        )
    )
    await db_session.execute(
        pg_insert(Order).values(
            order_id=order_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            order_status="completed",
            total_amount=Decimal("125.00"),
            currency="USD",
            placed_at=event_ts,
            completed_at=event_ts,
        )
    )
    db_session.add(
        ShopperEvent(
            event_id=uuid.uuid4(),
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            session_id=session_id,
            event_type="PURCHASE_COMPLETED",
            event_version=1,
            event_timestamp=event_ts,
            source="web",
            payload={"order_id": str(order_id)},
        )
    )
    db_session.add_all([
        CampaignEvent(
            event_id=uuid.uuid4(),
            campaign_id=campaign_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            event_type="EMAIL_DELIVERED",
            event_version=1,
            event_timestamp=event_ts,
            source="campaign_engine",
            payload={},
        ),
        CampaignEvent(
            event_id=uuid.uuid4(),
            campaign_id=campaign_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            event_type="CAMPAIGN_CONVERTED",
            event_version=1,
            event_timestamp=event_ts,
            source="campaign_engine",
            payload={"order_id": str(order_id)},
        ),
    ])
    await db_session.commit()

    # 1. Run full single-call pipeline entrypoint
    await run_analytics_pipeline(start_date=metric_day, end_date=metric_day)
    legacy_mm = (
        await db_session.execute(
            select(MerchantMetricsDaily)
            .where(MerchantMetricsDaily.merchant_id == merchant_id, MerchantMetricsDaily.metric_date == metric_day)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    legacy_pm = (
        await db_session.execute(
            select(PlatformMetricsDaily)
            .where(PlatformMetricsDaily.metric_date == metric_day)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    legacy_fm_count = len(
        (
            await db_session.execute(
                select(FeatureMetricsDaily).where(FeatureMetricsDaily.metric_date == metric_day)
            )
        ).scalars().all()
    )
    legacy_ca = (
        await db_session.execute(
            select(CampaignAnalyticsDaily)
            .where(CampaignAnalyticsDaily.campaign_id == campaign_id, CampaignAnalyticsDaily.metric_date == metric_day)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    legacy_mv_ca = await get_campaign_analytics_for_campaign(db_session, campaign_id)
    legacy_mv_ps = await get_platform_summary(db_session)
    legacy_mv_fm = await get_feature_metrics_summary(db_session)
    # Release read locks (notably AccessShareLock on platform_metrics) before AUTOCOMMIT MV refresh
    await db_session.commit()

    # 2. Run Airflow-equivalent two-task sequence twice (verifying equivalence + idempotency)
    for _ in range(2):
        await run_daily_metrics_range(start_date=metric_day, end_date=metric_day)
        await run_refresh_aggregate_views()

    two_step_mm = (
        await db_session.execute(
            select(MerchantMetricsDaily)
            .where(MerchantMetricsDaily.merchant_id == merchant_id, MerchantMetricsDaily.metric_date == metric_day)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    two_step_pm = (
        await db_session.execute(
            select(PlatformMetricsDaily)
            .where(PlatformMetricsDaily.metric_date == metric_day)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    two_step_fm_count = len(
        (
            await db_session.execute(
                select(FeatureMetricsDaily).where(FeatureMetricsDaily.metric_date == metric_day)
            )
        ).scalars().all()
    )
    two_step_ca = (
        await db_session.execute(
            select(CampaignAnalyticsDaily)
            .where(CampaignAnalyticsDaily.campaign_id == campaign_id, CampaignAnalyticsDaily.metric_date == metric_day)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    two_step_mv_ca = await get_campaign_analytics_for_campaign(db_session, campaign_id)
    two_step_mv_ps = await get_platform_summary(db_session)
    two_step_mv_fm = await get_feature_metrics_summary(db_session)
    merchant_activity = (
        await db_session.execute(
            select(EntityDomainActivity).where(
                EntityDomainActivity.entity_type == "merchant",
                EntityDomainActivity.entity_id == merchant_id,
                EntityDomainActivity.domain == "analytics",
            )
        )
    ).scalar_one_or_none()
    campaign_activity = (
        await db_session.execute(
            select(EntityDomainActivity).where(
                EntityDomainActivity.entity_type == "campaign",
                EntityDomainActivity.entity_id == campaign_id,
                EntityDomainActivity.domain == "analytics",
            )
        )
    ).scalar_one_or_none()

    assert two_step_mm.revenue == legacy_mm.revenue == Decimal("125.00")
    assert two_step_mm.order_count == legacy_mm.order_count == 1
    assert two_step_pm.total_revenue == legacy_pm.total_revenue
    assert two_step_fm_count == legacy_fm_count
    assert two_step_ca.delivered_count == legacy_ca.delivered_count == 1
    assert two_step_ca.converted_count == legacy_ca.converted_count == 1
    assert two_step_mv_ca == legacy_mv_ca
    assert two_step_mv_ps == legacy_mv_ps
    assert two_step_mv_fm == legacy_mv_fm
    assert merchant_activity is not None
    assert campaign_activity is not None
