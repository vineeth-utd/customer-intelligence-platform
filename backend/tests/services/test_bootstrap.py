"""Unit tests for historical derived processing bootstrap."""

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.data_access.processing_state import record_domain_activity
from app.db.locks import (
    LOCK_ANALYTICS_PIPELINE,
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_TARGET_SHOPPER_PROFILE,
    AdvisoryLockError,
    try_advisory_lock,
)
from app.models.event import CampaignEvent, MerchantEvent, ProductEvent, ShopperEvent
from app.models.journey import MerchantJourney, ShopperJourney
from app.models.merchant import Merchant
from app.models.merchant_health import MerchantHealth
from app.models.metrics import MerchantMetricsDaily, PlatformMetricsDaily
from app.models.order import Order
from app.models.processing_state import EntityDomainActivity, EntityProcessingState
from app.models.profile import MerchantProfile, ShopperProfile
from app.models.segmentation import ShopperSegmentMember
from app.models.shopper import Shopper
from app.services.analytics import (
    run_analytics_pipeline,
    run_daily_metrics_range,
    run_refresh_aggregate_views,
)
from app.services.bootstrap import run_historical_bootstrap
from app.services.incremental import INCREMENTAL_TARGET_REGISTRY
from app.services.merchant import initialize_reference_data
from app.services.processing_state import (
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_JOURNEY,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
    get_eligible_entities_for_target,
)


@asynccontextmanager
async def _noop_lock(*args, **kwargs):
    yield


@pytest.mark.asyncio
async def test_run_historical_bootstrap_executes_dependency_graph():
    start_date = date(2026, 9, 1)
    end_date = date(2026, 10, 31)
    as_of = datetime(2026, 10, 31, 23, 59, 59, tzinfo=timezone.utc)

    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()

    mock_merchant = MagicMock()
    mock_merchant.merchant_id = merchant_id

    recorded_successes = []

    async def mock_record_success(session, entity_type, entity_id, target_type, generated_at):
        recorded_successes.append((entity_type, entity_id, target_type, generated_at))

    with (
        patch("app.services.bootstrap.verify_no_unprocessed_events", new_callable=AsyncMock) as mock_verify_events,
        patch("app.services.bootstrap.list_installed_merchants", new_callable=AsyncMock) as mock_list_merchants,
        patch("app.services.bootstrap.list_merchant_shoppers", new_callable=AsyncMock) as mock_list_shoppers,
        patch("app.services.bootstrap.initialize_merchant_segments", new_callable=AsyncMock) as mock_init_segments,
        patch("app.services.bootstrap.run_analytics_pipeline", new_callable=AsyncMock) as mock_analytics_job,
        patch("app.services.bootstrap.generate_shopper_journeys_for_shopper", new_callable=AsyncMock) as mock_shopper_journey,
        patch("app.services.bootstrap.generate_merchant_journeys_for_merchant", new_callable=AsyncMock) as mock_merchant_journey,
        patch("app.services.bootstrap.generate_shopper_profile_callback", new_callable=AsyncMock) as mock_shopper_profile,
        patch("app.services.bootstrap.generate_merchant_profile_callback", new_callable=AsyncMock) as mock_merchant_profile,
        patch("app.services.bootstrap.refresh_shopper_segment_membership_callback", new_callable=AsyncMock) as mock_segment_refresh,
        patch("app.services.bootstrap.generate_merchant_health_callback", new_callable=AsyncMock) as mock_health,
        patch("app.services.bootstrap.record_processing_success", side_effect=mock_record_success),
        patch("app.services.bootstrap.try_advisory_lock", side_effect=_noop_lock),
        patch("app.services.bootstrap.AsyncSessionLocal") as mock_session_local,
    ):
        mock_verify_events.return_value = (True, {})
        mock_list_merchants.return_value = [mock_merchant]
        mock_list_shoppers.return_value = [shopper_id]
        mock_session_local.return_value.__aenter__.return_value = AsyncMock()

        await run_historical_bootstrap(start_date=start_date, end_date=end_date, as_of=as_of)

        # 1. Unprocessed event check
        assert mock_verify_events.called

        # 2. Segments initialized
        mock_init_segments.assert_called_once()

        # 3. Analytics range backfill (inner lock skipped because outer bootstrap holds exclusive lock)
        mock_analytics_job.assert_called_once_with(
            start_date=start_date, end_date=end_date, acquire_lock=False
        )

        # 4. Journeys
        mock_shopper_journey.assert_called_once_with(mock_session_local.return_value.__aenter__.return_value, shopper_id, as_of=as_of)
        mock_merchant_journey.assert_called_once_with(mock_session_local.return_value.__aenter__.return_value, merchant_id, as_of=as_of)

        # 5. Profiles
        mock_shopper_profile.assert_called_once_with(mock_session_local.return_value.__aenter__.return_value, shopper_id)
        mock_merchant_profile.assert_called_once_with(mock_session_local.return_value.__aenter__.return_value, merchant_id)

        # 6. Segment memberships
        mock_segment_refresh.assert_called_once_with(mock_session_local.return_value.__aenter__.return_value, shopper_id, as_of=as_of)

        # 7. Merchant Health
        mock_health.assert_called_once_with(mock_session_local.return_value.__aenter__.return_value, merchant_id, evaluation_time=as_of)

        # 8. All recorded processing states have last_generated_at == as_of and canonical target names
        assert len(recorded_successes) == 6
        target_types = {item[2] for item in recorded_successes}
        assert target_types == {
            TARGET_SHOPPER_JOURNEY,
            TARGET_MERCHANT_JOURNEY,
            TARGET_SHOPPER_PROFILE,
            TARGET_MERCHANT_PROFILE,
            TARGET_SEGMENT_MEMBERSHIP,
            TARGET_MERCHANT_HEALTH,
        }
        assert "journey" not in target_types
        assert "profile" not in target_types
        assert "segment" not in target_types
        for entity_type, entity_id, target_type, generated_at in recorded_successes:
            assert generated_at == as_of


@pytest.mark.asyncio
async def test_run_historical_bootstrap_fails_if_unprocessed_events_exist():
    start_date = date(2026, 9, 1)
    end_date = date(2026, 10, 31)

    with (
        patch("app.services.bootstrap.verify_no_unprocessed_events", new_callable=AsyncMock) as mock_verify_events,
        patch("app.services.bootstrap.try_advisory_lock", side_effect=_noop_lock),
        patch("app.services.bootstrap.AsyncSessionLocal") as mock_session_local,
    ):
        mock_verify_events.return_value = (False, {"merchant": 1})
        mock_session_local.return_value.__aenter__.return_value = AsyncMock()

        with pytest.raises(RuntimeError, match="unprocessed event rows exist"):
            await run_historical_bootstrap(start_date=start_date, end_date=end_date)


@pytest.mark.asyncio
async def test_historical_bootstrap_processing_state_canonical_targets_and_eligibility(db_session: AsyncSession):
    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()
    start_date = date(2026, 9, 1)
    end_date = date(2026, 10, 31)
    as_of = datetime(2026, 10, 31, 23, 59, 59, tzinfo=timezone.utc)

    # Clean processing state for isolated testing
    await db_session.execute(delete(EntityProcessingState))
    await db_session.execute(delete(EntityDomainActivity))

    # Setup merchant and shopper
    await db_session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="Bootstrap Test Merchant",
            email=f"merchant-{merchant_id}@example.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    await db_session.execute(
        pg_insert(Shopper).values(
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            email=f"shopper-{shopper_id}@example.com",
            first_seen_at=datetime(2026, 9, 15, 12, 0, 0, tzinfo=timezone.utc),
            last_seen_at=datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc),
        )
    )
    # Record historical domain activity prior to as_of
    activity_ts = datetime(2026, 10, 25, 10, 0, 0, tzinfo=timezone.utc)
    for domain in ["merchant", "shopper", "campaign", "order", "product", "analytics"]:
        await record_domain_activity(db_session, "merchant", merchant_id, domain, activity_ts)
    for domain in ["shopper", "campaign", "order"]:
        await record_domain_activity(db_session, "shopper", shopper_id, domain, activity_ts)
    await db_session.commit()

    # Mock the callback actions in run_historical_bootstrap so we can run the real bootstrap flow
    with (
        patch("app.services.bootstrap.verify_no_unprocessed_events", new_callable=AsyncMock) as mock_verify,
        patch("app.services.bootstrap.initialize_merchant_segments", new_callable=AsyncMock),
        patch("app.services.bootstrap.run_analytics_pipeline", new_callable=AsyncMock),
        patch("app.services.bootstrap.generate_shopper_journeys_for_shopper", new_callable=AsyncMock),
        patch("app.services.bootstrap.generate_merchant_journeys_for_merchant", new_callable=AsyncMock),
        patch("app.services.bootstrap.generate_shopper_profile_callback", new_callable=AsyncMock),
        patch("app.services.bootstrap.generate_merchant_profile_callback", new_callable=AsyncMock),
        patch("app.services.bootstrap.refresh_shopper_segment_membership_callback", new_callable=AsyncMock),
        patch("app.services.bootstrap.generate_merchant_health_callback", new_callable=AsyncMock),
    ):
        mock_verify.return_value = (True, {})
        await run_historical_bootstrap(start_date=start_date, end_date=end_date, as_of=as_of)

    # 1. Verify expected canonical EntityProcessingState rows exist
    stmt = select(EntityProcessingState).where(
        EntityProcessingState.entity_id.in_([merchant_id, shopper_id])
    )
    res = await db_session.execute(stmt)
    states = res.scalars().all()

    target_names = {s.target_type for s in states}
    expected_targets = {
        TARGET_SHOPPER_JOURNEY,
        TARGET_MERCHANT_JOURNEY,
        TARGET_SHOPPER_PROFILE,
        TARGET_MERCHANT_PROFILE,
        TARGET_SEGMENT_MEMBERSHIP,
        TARGET_MERCHANT_HEALTH,
    }
    assert expected_targets.issubset(target_names)

    # 2. Shorthand/incorrect target rows are NOT created
    assert "journey" not in target_names
    assert "profile" not in target_names
    assert "segment" not in target_names

    # Check watermarks
    for s in states:
        if s.target_type in expected_targets:
            assert s.last_generation_status == "SUCCESS"
            assert s.last_generated_at == as_of

    # 3. Immediately running eligibility checks finds NO entities stale solely because of target-name mismatch
    for target in [TARGET_SHOPPER_JOURNEY, TARGET_SHOPPER_PROFILE, TARGET_SEGMENT_MEMBERSHIP]:
        eligible = await get_eligible_entities_for_target(db_session, "shopper", target)
        assert shopper_id not in eligible

    for target in [TARGET_MERCHANT_JOURNEY, TARGET_MERCHANT_PROFILE, TARGET_MERCHANT_HEALTH]:
        eligible = await get_eligible_entities_for_target(db_session, "merchant", target)
        assert merchant_id not in eligible

    # 4. Genuinely newer LIVE source event makes the appropriate target eligible
    newer_ts = as_of + timedelta(hours=2)
    await record_domain_activity(db_session, "shopper", shopper_id, "shopper", newer_ts)
    await db_session.commit()

    # Shopper is now eligible for targets depending on "shopper"
    eligible_shopper_journeys = await get_eligible_entities_for_target(
        db_session, "shopper", TARGET_SHOPPER_JOURNEY
    )
    assert shopper_id in eligible_shopper_journeys

    eligible_shopper_profiles = await get_eligible_entities_for_target(
        db_session, "shopper", TARGET_SHOPPER_PROFILE
    )
    assert shopper_id in eligible_shopper_profiles

    # Merchant has no new activity newer than as_of -> remains NOT eligible
    eligible_merchants = await get_eligible_entities_for_target(
        db_session, "merchant", TARGET_MERCHANT_JOURNEY
    )
    assert merchant_id not in eligible_merchants


@pytest.mark.asyncio
async def test_run_historical_bootstrap_rejects_inverted_dates_and_exposes_no_lock_bypass():
    assert "acquire_lock" not in inspect.signature(run_historical_bootstrap).parameters

    with pytest.raises(ValueError, match="must not be greater than end_date"):
        await run_historical_bootstrap(
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 1),
        )


@pytest.mark.asyncio
async def test_historical_bootstrap_mutual_exclusion_and_release_after_failure(
    db_session: AsyncSession,
    test_engine_fixture,
    test_session_factory,
):
    start_date = date(2026, 9, 1)
    end_date = date(2026, 9, 2)

    # 1. Active bootstrap lock blocks overlapping bootstrap, analytics stages, and all 6 incremental targets
    async with try_advisory_lock(
        LOCK_HISTORICAL_BOOTSTRAP,
        "historical_bootstrap",
        lock_engine=test_engine_fixture,
    ):
        with pytest.raises(AdvisoryLockError):
            await run_historical_bootstrap(
                start_date=start_date,
                end_date=end_date,
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
            )

        with pytest.raises(AdvisoryLockError):
            await run_analytics_pipeline(
                start_date=start_date,
                end_date=end_date,
                session_factory=test_session_factory,
            )

        with pytest.raises(AdvisoryLockError):
            await run_daily_metrics_range(
                start_date=start_date,
                end_date=end_date,
                session_factory=test_session_factory,
            )

        with pytest.raises(AdvisoryLockError):
            await run_refresh_aggregate_views(session_factory=test_session_factory)

        for target_name, spec in INCREMENTAL_TARGET_REGISTRY.items():
            with pytest.raises(AdvisoryLockError):
                async with try_advisory_lock(
                    spec.lock_id,
                    spec.lock_name,
                    shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
                    lock_engine=test_engine_fixture,
                ):
                    pass

    # 2. Active analytics or incremental shared guard blocks bootstrap from starting
    async with try_advisory_lock(
        LOCK_ANALYTICS_PIPELINE,
        "analytics_pipeline",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
        lock_engine=test_engine_fixture,
    ):
        with pytest.raises(AdvisoryLockError):
            await run_historical_bootstrap(
                start_date=start_date,
                end_date=end_date,
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
            )

    async with try_advisory_lock(
        LOCK_TARGET_SHOPPER_PROFILE,
        "incremental_shopper_profile",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
        lock_engine=test_engine_fixture,
    ):
        with pytest.raises(AdvisoryLockError):
            await run_historical_bootstrap(
                start_date=start_date,
                end_date=end_date,
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
            )

    # 3. Bootstrap lock is released cleanly even when an internal stage raises
    with patch("app.services.bootstrap.verify_no_unprocessed_events", new_callable=AsyncMock) as mock_verify:
        mock_verify.return_value = (False, {"shopper": 3})
        with pytest.raises(RuntimeError, match="unprocessed event rows exist"):
            await run_historical_bootstrap(
                start_date=start_date,
                end_date=end_date,
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
            )

    async with try_advisory_lock(
        LOCK_HISTORICAL_BOOTSTRAP,
        "historical_bootstrap",
        lock_engine=test_engine_fixture,
    ):
        pass


@pytest.mark.asyncio
async def test_historical_bootstrap_nested_analytics_and_identical_window_rerun_idempotency(
    db_session: AsyncSession,
    test_engine_fixture,
    test_session_factory,
):
    await initialize_reference_data(db_session)

    # Ensure clean operational queue isolation in cip_test_db without disturbing committed event history
    for model in (MerchantEvent, ProductEvent, ShopperEvent, CampaignEvent):
        await db_session.execute(delete(model).where(model.processed.is_(False)))

    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()
    session_id = uuid.uuid4()
    order_id = uuid.uuid4()
    day = date(2026, 9, 10)
    as_of = datetime(2026, 9, 10, 23, 59, 59, tzinfo=timezone.utc)
    event_ts = datetime(2026, 9, 10, 14, 0, 0, tzinfo=timezone.utc)

    await db_session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"boot-{merchant_id}",
            merchant_name="AF6 Equivalence Merchant",
            email=f"af6-{merchant_id}@example.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    await db_session.execute(
        pg_insert(Shopper).values(
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            email=f"af6-shopper-{shopper_id}@example.com",
            first_seen_at=event_ts,
            last_seen_at=event_ts,
        )
    )
    db_session.add_all([
        MerchantEvent(
            event_id=uuid.uuid4(),
            merchant_id=merchant_id,
            event_type="APP_INSTALLED",
            event_version=1,
            event_timestamp=event_ts - timedelta(hours=2),
            source="shopify",
            payload={},
            processed=True,
        ),
        ShopperEvent(
            event_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            session_id=session_id,
            event_type="SESSION_STARTED",
            event_version=1,
            event_timestamp=event_ts,
            source="storefront",
            payload={"referrer": "https://google.com"},
            processed=True,
        ),
        ShopperEvent(
            event_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            session_id=session_id,
            event_type="PURCHASE_COMPLETED",
            event_version=1,
            event_timestamp=event_ts + timedelta(minutes=5),
            source="storefront",
            payload={"order_id": str(order_id)},
            processed=True,
        ),
        Order(
            order_id=order_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            session_id=session_id,
            order_status="completed",
            currency="USD",
            total_amount=Decimal("600.00"),
            placed_at=event_ts + timedelta(minutes=5),
            completed_at=event_ts + timedelta(minutes=5),
        ),
    ])
    for domain in ("merchant", "shopper", "order", "analytics"):
        await record_domain_activity(db_session, "merchant", merchant_id, domain, event_ts)
    for domain in ("shopper", "order"):
        await record_domain_activity(db_session, "shopper", shopper_id, domain, event_ts)
    await db_session.commit()

    # First cohesive run (executes real nested analytics + real derived generators under exclusive lock)
    await run_historical_bootstrap(
        start_date=day,
        end_date=day,
        as_of=as_of,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    mm_first = await db_session.scalar(
        select(MerchantMetricsDaily)
        .where(MerchantMetricsDaily.merchant_id == merchant_id, MerchantMetricsDaily.metric_date == day)
        .execution_options(populate_existing=True)
    )
    assert mm_first is not None
    assert mm_first.order_count == 1
    assert mm_first.revenue == Decimal("600.00")

    sp_first = await db_session.scalar(
        select(ShopperProfile).where(ShopperProfile.shopper_id == shopper_id).execution_options(populate_existing=True)
    )
    mp_first = await db_session.scalar(
        select(MerchantProfile).where(MerchantProfile.merchant_id == merchant_id).execution_options(populate_existing=True)
    )
    mh_first = await db_session.scalar(
        select(MerchantHealth).where(MerchantHealth.merchant_id == merchant_id).execution_options(populate_existing=True)
    )
    sj_first = (
        await db_session.execute(
            select(ShopperJourney).where(ShopperJourney.shopper_id == shopper_id).execution_options(populate_existing=True)
        )
    ).scalars().all()
    mj_first = (
        await db_session.execute(
            select(MerchantJourney).where(MerchantJourney.merchant_id == merchant_id).execution_options(populate_existing=True)
        )
    ).scalars().all()
    seg_first = (
        await db_session.execute(
            select(ShopperSegmentMember.segment_id)
            .where(ShopperSegmentMember.shopper_id == shopper_id)
            .order_by(ShopperSegmentMember.segment_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()

    assert sp_first is not None and mp_first is not None and mh_first is not None
    assert len(sj_first) == 1 and sj_first[0].converted is True
    assert len(mj_first) == 1
    assert len(seg_first) >= 1

    # Second identical-window rerun must be strictly idempotent and keep watermarks anchored at as_of
    await run_historical_bootstrap(
        start_date=day,
        end_date=day,
        as_of=as_of,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    mm_second = await db_session.scalar(
        select(MerchantMetricsDaily)
        .where(MerchantMetricsDaily.merchant_id == merchant_id, MerchantMetricsDaily.metric_date == day)
        .execution_options(populate_existing=True)
    )
    mh_second = await db_session.scalar(
        select(MerchantHealth).where(MerchantHealth.merchant_id == merchant_id).execution_options(populate_existing=True)
    )
    sj_second = (
        await db_session.execute(
            select(ShopperJourney).where(ShopperJourney.shopper_id == shopper_id).execution_options(populate_existing=True)
        )
    ).scalars().all()
    seg_second = (
        await db_session.execute(
            select(ShopperSegmentMember.segment_id)
            .where(ShopperSegmentMember.shopper_id == shopper_id)
            .order_by(ShopperSegmentMember.segment_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()

    assert mm_second is not None and mh_second is not None
    assert mm_second.revenue == mm_first.revenue
    assert mm_second.order_count == mm_first.order_count
    assert mh_second.health_score == mh_first.health_score
    assert [j.journey_id for j in sj_second] == [j.journey_id for j in sj_first]
    assert seg_second == seg_first

    states = (
        await db_session.execute(
            select(EntityProcessingState)
            .where(EntityProcessingState.entity_id.in_([merchant_id, shopper_id]))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(states) == 6
    assert all(s.last_generation_status == "SUCCESS" and s.last_generated_at == as_of for s in states)

