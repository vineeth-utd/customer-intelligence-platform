from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.data_access.processing_state import mark_processing_success, record_domain_activity
from app.models.campaign import Campaign
from app.models.event import CampaignEvent
from app.models.journey import ShopperJourney, ShopperJourneyEvent
from app.models.knowledge import KnowledgeProcessingState
from app.models.merchant import Merchant
from app.models.metrics import CampaignAnalyticsDaily, MerchantMetricsDaily, PlatformMetricsDaily
from app.models.order import Order
from app.models.shopper import Shopper, ShopperSegment
from app.schemas.events.event_types import CampaignEventType
from app.schemas.knowledge import KnowledgeStatus, KnowledgeType
from app.services.analytics import refresh_aggregate_views
from tests.database import safe_truncate_test_tables
from app.services.knowledge import (
    generate_knowledge_point_id,
    record_knowledge_attempt,
    record_knowledge_failure,
    record_knowledge_success,
    reset_exhausted_knowledge_items,
)
from app.services.knowledge_incremental import discover_knowledge_work_items
from app.services.processing_state import (
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
)


_ISOLATED_TABLES = [
    "merchants",
    "platform_events",
    "merchant_events",
    "shopper_events",
    "campaign_events",
    "product_events",
    "feature_metrics_daily",
    "merchant_metrics_daily",
    "platform_metrics_daily",
    "campaign_analytics_daily",
    "entity_processing_states",
    "entity_domain_activities",
    "knowledge_processing_states",
]


@pytest.fixture
async def session(db_session: AsyncSession):
    await safe_truncate_test_tables(db_session, _ISOLATED_TABLES)
    await refresh_aggregate_views(db_session)
    try:
        yield db_session
    finally:
        await safe_truncate_test_tables(db_session, _ISOLATED_TABLES)
        await refresh_aggregate_views(db_session)


async def _create_merchant(session: AsyncSession, created_at: datetime, name: str = "Discovery Store") -> Merchant:
    m_id = uuid.uuid4()
    merchant = Merchant(
        merchant_id=m_id,
        shopify_store_id=f"disc-{m_id.hex[:8]}.myshopify.com",
        merchant_name=name,
        email=f"disc-{m_id.hex[:8]}@test.com",
        country="US",
        timezone="UTC",
        store_currency="USD",
        app_install_status="installed",
        created_at=created_at,
        last_active_at=created_at,
    )
    session.add(merchant)
    await session.flush()
    return merchant


@pytest.mark.asyncio
async def test_merchant_summary_discovery_and_prerequisite_readiness(session: AsyncSession):
    t0 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)
    merchant = await _create_merchant(session, t0)

    await record_domain_activity(session, "merchant", merchant.merchant_id, "merchant", t0)
    await record_domain_activity(session, "merchant", merchant.merchant_id, "order", t0)
    await session.commit()

    # 1. Missing prerequisites -> ineligible
    items = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t2
    )
    assert [i.entity_id for i in items] == []

    # 2. Only profile ready, health missing -> ineligible
    await mark_processing_success(session, "merchant", merchant.merchant_id, TARGET_MERCHANT_PROFILE, t1)
    await record_domain_activity(session, "merchant", merchant.merchant_id, "profile", t1)
    await session.commit()

    items = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t2
    )
    assert [i.entity_id for i in items] == []

    # 3. Both profile & health ready -> eligible with explicit max source_watermark
    await mark_processing_success(session, "merchant", merchant.merchant_id, TARGET_MERCHANT_HEALTH, t1)
    await record_domain_activity(session, "merchant", merchant.merchant_id, "health", t1)
    await session.commit()

    items = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t2
    )
    assert len(items) == 1
    assert items[0].entity_id == merchant.merchant_id
    assert items[0].is_current is True
    assert items[0].source_watermark == t1

    # 4. Record SUCCESS -> skipped until new watched domain activity arrives
    await record_knowledge_success(
        session,
        point_id=items[0].point_id,
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
        entity_type="merchant",
        entity_id=merchant.merchant_id,
        merchant_id=merchant.merchant_id,
        is_current=True,
        source_watermark=t1,
        generated_at=t2,
    )
    await session.commit()

    items_after = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t2 + timedelta(minutes=1)
    )
    assert items_after == []

    # 5. New upstream order invalidates prerequisites; must wait until profile/health catch up
    t3 = t2 + timedelta(minutes=5)
    t4 = t3 + timedelta(minutes=2)
    await record_domain_activity(session, "merchant", merchant.merchant_id, "order", t3)
    await session.commit()

    items_stale_prereq = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t4
    )
    assert items_stale_prereq == []

    await mark_processing_success(session, "merchant", merchant.merchant_id, TARGET_MERCHANT_PROFILE, t4)
    await record_domain_activity(session, "merchant", merchant.merchant_id, "profile", t4)
    await mark_processing_success(session, "merchant", merchant.merchant_id, TARGET_MERCHANT_HEALTH, t4)
    await record_domain_activity(session, "merchant", merchant.merchant_id, "health", t4)
    await session.commit()

    items_refreshed = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t4 + timedelta(seconds=10)
    )
    assert len(items_refreshed) == 1
    assert items_refreshed[0].source_watermark == t4


@pytest.mark.asyncio
async def test_shopper_behaviour_and_journey_discovery_rules(session: AsyncSession):
    t0 = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
    t_old = t0 - timedelta(days=10)
    merchant = await _create_merchant(session, t_old)
    shopper_id = uuid.uuid4()
    session.add(
        Shopper(
            shopper_id=shopper_id,
            merchant_id=merchant.merchant_id,
            email=f"shp-{shopper_id.hex[:6]}@test.com",
            first_seen_at=t_old,
            last_seen_at=t0,
        )
    )
    await session.flush()

    open_expired = ShopperJourney(
        journey_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        shopper_id=shopper_id,
        started_at=t_old,
        ended_at=None,
        journey_status="OPEN",
        converted=False,
        generated_at=t0,
    )
    closed_journey = ShopperJourney(
        journey_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        shopper_id=shopper_id,
        started_at=t_old,
        ended_at=t_old + timedelta(hours=2),
        journey_status="CONVERTED",
        converted=True,
        generated_at=t0,
    )
    session.add_all([open_expired, closed_journey])

    await record_domain_activity(session, "shopper", shopper_id, "profile", t0)
    await record_domain_activity(session, "shopper", shopper_id, "journey", t0)
    await record_domain_activity(session, "shopper", shopper_id, "segment", t0)
    await mark_processing_success(session, "shopper", shopper_id, TARGET_SHOPPER_PROFILE, t0)
    await mark_processing_success(session, "shopper", shopper_id, TARGET_SHOPPER_JOURNEY, t0)
    await mark_processing_success(session, "shopper", shopper_id, TARGET_SEGMENT_MEMBERSHIP, t0)
    await session.commit()

    # Expired OPEN journey blocks BOTH shopper_behaviour and shopper_journey discovery
    assert await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.SHOPPER_BEHAVIOUR, KnowledgeType.SHOPPER_JOURNEY], as_of=t0
    ) == []

    # Close expired OPEN journey -> both become eligible; OPEN never discovered
    open_expired.journey_status = "NON_CONVERTING"
    open_expired.ended_at = t0
    await session.commit()

    discovered = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.SHOPPER_BEHAVIOUR, KnowledgeType.SHOPPER_JOURNEY], as_of=t0
    )
    by_type = {}
    for item in discovered:
        by_type.setdefault(item.knowledge_type, []).append(item)

    assert len(by_type[KnowledgeType.SHOPPER_BEHAVIOUR]) == 1
    assert by_type[KnowledgeType.SHOPPER_BEHAVIOUR][0].source_watermark == t0

    # Both closed journeys eligible, never OPEN
    assert len(by_type[KnowledgeType.SHOPPER_JOURNEY]) == 2
    assert all(i.is_current is False and i.source_watermark is None for i in by_type[KnowledgeType.SHOPPER_JOURNEY])

    # Mark closed_journey SUCCESS -> later shopper activity never invalidates historical journey
    await record_knowledge_success(
        session,
        point_id=generate_knowledge_point_id(KnowledgeType.SHOPPER_JOURNEY, closed_journey.journey_id),
        knowledge_type=KnowledgeType.SHOPPER_JOURNEY.value,
        entity_type="journey",
        entity_id=closed_journey.journey_id,
        merchant_id=merchant.merchant_id,
        is_current=False,
        generated_at=t0,
    )
    await record_domain_activity(session, "shopper", shopper_id, "journey", t0 + timedelta(hours=1))
    await mark_processing_success(session, "shopper", shopper_id, TARGET_SHOPPER_JOURNEY, t0 + timedelta(hours=2))
    await session.commit()

    remaining_journeys = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.SHOPPER_JOURNEY], as_of=t0 + timedelta(hours=2)
    )
    assert [i.entity_id for i in remaining_journeys] == [open_expired.journey_id]


@pytest.mark.asyncio
async def test_campaign_lifecycle_mv_freshness_and_correlated_attribution(session: AsyncSession):
    t0 = datetime(2026, 4, 1, 8, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)
    merchant = await _create_merchant(session, t0 - timedelta(days=5))
    segment = ShopperSegment(
        segment_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        segment_name="VIP",
        segment_definition={"type": "all_shoppers"},
    )
    shopper_id = uuid.uuid4()
    shopper = Shopper(
        shopper_id=shopper_id,
        merchant_id=merchant.merchant_id,
        email=f"camp-{shopper_id.hex[:6]}@test.com",
        first_seen_at=t0 - timedelta(days=5),
        last_seen_at=t0,
    )
    session.add_all([segment, shopper])
    await session.flush()

    draft_camp = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        segment_id=segment.segment_id,
        campaign_name="Draft Campaign",
        campaign_type="promotional",
        campaign_medium="email",
        status="draft",
        created_at=t0,
        updated_at=t0,
    )
    paused_camp = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        segment_id=segment.segment_id,
        campaign_name="Paused Campaign",
        campaign_type="promotional",
        campaign_medium="email",
        status="paused",
        start_at=t0,
        created_at=t0,
        updated_at=t0,
    )
    completed_camp = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        segment_id=segment.segment_id,
        campaign_name="Completed Campaign",
        campaign_type="promotional",
        campaign_medium="email",
        status="completed",
        start_at=t0,
        end_at=t1 + timedelta(days=2),
        created_at=t0,
        updated_at=t1,
    )
    session.add_all([draft_camp, paused_camp, completed_camp])
    await session.flush()

    # Add daily analytics without refreshing MV yet -> completed_camp blocked by stale MV
    session.add(
        CampaignAnalyticsDaily(
            campaign_id=completed_camp.campaign_id,
            metric_date=t0.date(),
            delivered_count=10,
            opened_count=5,
            clicked_count=2,
            converted_count=1,
            attributed_order_count=1,
            attributed_revenue=Decimal("100.00"),
            open_rate=Decimal("0.5"),
            click_through_rate=Decimal("0.2"),
            conversion_rate=Decimal("0.1"),
            generated_at=t1,
        )
    )
    await session.commit()

    # Clear any prior rows from MV or refresh only before testing -> paused eligible, completed blocked by stale MV
    items_before_mv = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.CAMPAIGN_SUMMARY], as_of=t2
    )
    ids_before = {i.entity_id: i for i in items_before_mv}
    assert draft_camp.campaign_id not in ids_before
    assert paused_camp.campaign_id in ids_before
    assert ids_before[paused_camp.campaign_id].is_current is True
    assert completed_camp.campaign_id not in ids_before

    # Refresh MV (must run in autocommit connection outside transaction)
    await refresh_aggregate_views(session)

    items_after_mv = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.CAMPAIGN_SUMMARY], as_of=t2
    )
    ids_after = {i.entity_id: i for i in items_after_mv}
    assert completed_camp.campaign_id in ids_after
    assert ids_after[completed_camp.campaign_id].is_current is False

    # Mark completed_camp SUCCESS at t2; later correlated journey conversion within campaign window refreshes it!
    await record_knowledge_success(
        session,
        point_id=ids_after[completed_camp.campaign_id].point_id,
        knowledge_type=KnowledgeType.CAMPAIGN_SUMMARY.value,
        entity_type="campaign",
        entity_id=completed_camp.campaign_id,
        merchant_id=merchant.merchant_id,
        is_current=False,
        source_watermark=ids_after[completed_camp.campaign_id].source_watermark,
        generated_at=t2,
    )
    await session.commit()

    # Click event -> touched shopper must complete journey/segment readiness before campaign refreshes
    click_evt = CampaignEvent(
        event_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        campaign_id=completed_camp.campaign_id,
        shopper_id=shopper_id,
        session_id=uuid.uuid4(),
        event_type=CampaignEventType.EMAIL_CLICKED.value,
        event_version=1,
        source="klaviyo",
        event_timestamp=t1,
        payload={"url": "https://example.com"},
    )
    session.add(click_evt)
    await record_domain_activity(session, "shopper", shopper_id, "campaign", t1)
    await session.commit()

    # Shopper journey/segment not fresh -> completed_camp waits!
    waiting_items = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.CAMPAIGN_SUMMARY], as_of=t2
    )
    assert all(i.entity_id != completed_camp.campaign_id for i in waiting_items)

    # Settle shopper journey (later correlated journey generation t3 > t2) and segment readiness
    t3 = t2 + timedelta(hours=3)
    order = Order(
        order_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        shopper_id=shopper_id,
        order_status="completed",
        currency="USD",
        total_amount=Decimal("250.00"),
        placed_at=t1 + timedelta(hours=2),
        completed_at=t1 + timedelta(hours=2),
        updated_at=t3,
    )
    session.add(order)
    await session.flush()

    journey = ShopperJourney(
        journey_id=uuid.uuid4(),
        merchant_id=merchant.merchant_id,
        shopper_id=shopper_id,
        started_at=t1,
        ended_at=t1 + timedelta(hours=2),
        journey_status="CONVERTED",
        converted=True,
        order_id=order.order_id,
        generated_at=t3,
    )
    session.add(journey)
    await session.flush()
    session.add(
        ShopperJourneyEvent(
            journey_event_id=uuid.uuid4(),
            journey_id=journey.journey_id,
            source_event_category="campaign",
            source_event_id=click_evt.event_id,
            event_type=CampaignEventType.EMAIL_CLICKED.value,
            event_timestamp=t1,
            sequence_number=1,
        )
    )
    await mark_processing_success(session, "shopper", shopper_id, TARGET_SHOPPER_JOURNEY, t3)
    await mark_processing_success(session, "shopper", shopper_id, TARGET_SEGMENT_MEMBERSHIP, t3)
    await session.commit()

    refreshed_items = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.CAMPAIGN_SUMMARY], as_of=t3
    )
    comp_items = [i for i in refreshed_items if i.entity_id == completed_camp.campaign_id]
    assert len(comp_items) == 1
    assert comp_items[0].is_current is False
    assert comp_items[0].source_watermark == t3


@pytest.mark.asyncio
async def test_monthly_performance_completeness_and_partial_launch_months(session: AsyncSession):
    # Merchant created mid-month on 2026-02-20; platform launch is also 2026-02-20.
    eval_time = datetime(2026, 4, 5, 10, 0, tzinfo=timezone.utc)
    launch_dt = datetime(2026, 2, 20, 9, 0, tzinfo=timezone.utc)
    merchant = await _create_merchant(session, launch_dt)

    # Seed Feb 20..28 (9 days) and March 1..30 (missing Mar 31 -> incomplete!), plus April (current open month)
    feb_days = [date(2026, 2, d) for d in range(20, 29)]
    mar_incomplete_days = [date(2026, 3, d) for d in range(1, 31)]  # Missing Mar 31!
    apr_open_days = [date(2026, 4, 1), date(2026, 4, 2)]

    for d in feb_days + mar_incomplete_days + apr_open_days:
        session.add(
            PlatformMetricsDaily(
                metric_date=d,
                active_merchants=1,
                new_merchants=1 if d == date(2026, 2, 20) else 0,
                installed_merchants=1,
                uninstalled_merchants=0,
                new_subscriptions=0,
                subscription_upgrades=0,
                subscription_downgrades=0,
                subscription_cancellations=0,
                total_revenue=100.0,
                total_orders=1,
                active_shoppers=1,
                generated_at=eval_time,
            )
        )
    # Merchant only active on Feb 22 & Mar 15
    for d in (date(2026, 2, 22), date(2026, 3, 15), date(2026, 4, 1)):
        session.add(
            MerchantMetricsDaily(
                merchant_id=merchant.merchant_id,
                metric_date=d,
                revenue=100.0,
                order_count=1,
                unique_shoppers=1,
                new_shoppers=1,
                session_count=1,
                converted_session_count=1,
                product_view_count=1,
                wishlist_add_count=0,
                save_for_later_count=0,
                add_to_cart_count=1,
                checkout_count=1,
                purchase_count=1,
                conversion_rate=1.0,
                average_order_value=100.0,
                platform_login_count=0,
                campaign_created_count=0,
                feature_enable_count=0,
                feature_disable_count=0,
                generated_at=eval_time,
            )
        )
    await session.commit()

    # Feb (partial launch month Feb 20..28 fully covered) IS eligible; Mar (missing Mar 31) & Apr (open) are NOT!
    items = await discover_knowledge_work_items(
        session,
        knowledge_types=[KnowledgeType.MERCHANT_PERFORMANCE, KnowledgeType.PLATFORM_PERFORMANCE],
        as_of=eval_time,
    )
    periods = {(i.knowledge_type, i.period_start, i.period_end) for i in items}
    assert (KnowledgeType.MERCHANT_PERFORMANCE, date(2026, 2, 1), date(2026, 2, 28)) in periods
    assert (KnowledgeType.PLATFORM_PERFORMANCE, date(2026, 2, 1), date(2026, 2, 28)) in periods
    assert all(p[1] != date(2026, 3, 1) for p in periods)
    assert all(p[1] != date(2026, 4, 1) for p in periods)

    # Complete March by adding Mar 31 -> March becomes eligible too!
    session.add(
        PlatformMetricsDaily(
            metric_date=date(2026, 3, 31),
            active_merchants=1,
            new_merchants=0,
            installed_merchants=1,
            uninstalled_merchants=0,
            new_subscriptions=0,
            subscription_upgrades=0,
            subscription_downgrades=0,
            subscription_cancellations=0,
            total_revenue=50.0,
            total_orders=1,
            active_shoppers=1,
            generated_at=eval_time,
        )
    )
    await session.commit()

    items_after_mar = await discover_knowledge_work_items(
        session,
        knowledge_types=[KnowledgeType.MERCHANT_PERFORMANCE, KnowledgeType.PLATFORM_PERFORMANCE],
        as_of=eval_time,
    )
    periods_after = {(i.knowledge_type, i.period_start, i.period_end) for i in items_after_mar}
    assert (KnowledgeType.MERCHANT_PERFORMANCE, date(2026, 3, 1), date(2026, 3, 31)) in periods_after
    assert (KnowledgeType.PLATFORM_PERFORMANCE, date(2026, 3, 1), date(2026, 3, 31)) in periods_after


@pytest.mark.asyncio
async def test_stale_processing_recovery_retry_budget_cooldown_and_operator_reset(session: AsyncSession):
    t0 = datetime(2026, 4, 5, 10, 0, tzinfo=timezone.utc)
    m_stale = await _create_merchant(session, t0, "Stale Processing")
    m_active = await _create_merchant(session, t0, "Active Processing")
    m_failed = await _create_merchant(session, t0, "Retryable Failed")

    for m in (m_stale, m_active, m_failed):
        await record_domain_activity(session, "merchant", m.merchant_id, "profile", t0)
        await record_domain_activity(session, "merchant", m.merchant_id, "health", t0)
        await mark_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_PROFILE, t0)
        await mark_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_HEALTH, t0)

    # Stale PROCESSING (31m before eval_time=t0+30m) vs active PROCESSING (5m before eval_time)
    eval_time = t0 + timedelta(minutes=30)
    await record_knowledge_attempt(
        session,
        point_id=generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_stale.merchant_id),
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
        entity_type="merchant",
        entity_id=m_stale.merchant_id,
        merchant_id=m_stale.merchant_id,
        is_current=True,
        attempt_time=eval_time - timedelta(minutes=31),
        attempt_source_watermark=t0,
    )
    await record_knowledge_attempt(
        session,
        point_id=generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_active.merchant_id),
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
        entity_type="merchant",
        entity_id=m_active.merchant_id,
        merchant_id=m_active.merchant_id,
        is_current=True,
        attempt_time=eval_time - timedelta(minutes=5),
        attempt_source_watermark=t0,
    )

    # m_failed fails 5 times on source version t0 -> cooldown & cap reached; cumulative retry_count == 5
    p_failed = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_failed.merchant_id)
    for i in range(5):
        await record_knowledge_attempt(
            session,
            point_id=p_failed,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_failed.merchant_id,
            merchant_id=m_failed.merchant_id,
            is_current=True,
            attempt_time=t0 + timedelta(minutes=i),
            attempt_source_watermark=t0,
        )
        await record_knowledge_failure(
            session,
            point_id=p_failed,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_failed.merchant_id,
            merchant_id=m_failed.merchant_id,
            is_current=True,
            error_message="boom",
            failed_at=t0 + timedelta(minutes=i),
            attempt_source_watermark=t0,
        )
    await session.commit()

    # Check only m_stale is eligible right now (m_active not stale, m_failed exhausted at 5)
    discovered = await discover_knowledge_work_items(
        session, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t0 + timedelta(minutes=30)
    )
    assert [i.entity_id for i in discovered] == [m_stale.merchant_id]

    # Same source version t0 attempted twice after partial earlier failure must NOT reset consecutive_failures
    p_stale = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_stale.merchant_id)
    await record_knowledge_failure(
        session,
        point_id=p_stale,
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
        entity_type="merchant",
        entity_id=m_stale.merchant_id,
        merchant_id=m_stale.merchant_id,
        is_current=True,
        error_message="fail 1",
        failed_at=t0,
        attempt_source_watermark=t0,
    )
    st_after_attempt_same = await record_knowledge_attempt(
        session,
        point_id=p_stale,
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
        entity_type="merchant",
        entity_id=m_stale.merchant_id,
        merchant_id=m_stale.merchant_id,
        is_current=True,
        attempt_time=t0 + timedelta(minutes=20),
        attempt_source_watermark=t0,
    )
    assert st_after_attempt_same.consecutive_failures == 1

    # Genuinely newer source version t_newer resets consecutive_failures once & preserves cumulative retry_count
    t_newer = t0 + timedelta(hours=1)
    st_newer = await record_knowledge_attempt(
        session,
        point_id=p_failed,
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
        entity_type="merchant",
        entity_id=m_failed.merchant_id,
        merchant_id=m_failed.merchant_id,
        is_current=True,
        attempt_time=t_newer,
        attempt_source_watermark=t_newer,
    )
    assert st_newer.consecutive_failures == 0
    assert st_newer.retry_count == 5

    # Re-exhaust on t_newer, then verify explicit operator recovery resets budget while preserving retry_count
    for j in range(5):
        await record_knowledge_failure(
            session,
            point_id=p_failed,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_failed.merchant_id,
            merchant_id=m_failed.merchant_id,
            is_current=True,
            error_message="fail again",
            failed_at=t_newer + timedelta(minutes=j),
            attempt_source_watermark=t_newer,
        )
    await session.commit()

    reset_n = await reset_exhausted_knowledge_items(
        session, point_id=p_failed, min_consecutive_failures=5
    )
    await session.commit()
    assert reset_n == 1

    kps = await session.get(KnowledgeProcessingState, p_failed)
    assert kps is not None
    assert kps.status == KnowledgeStatus.PENDING.value
    assert kps.consecutive_failures == 0
    assert kps.retry_count == 10


@pytest.mark.asyncio
async def test_round_robin_fairness_and_unused_capacity_redistribution(session: AsyncSession):
    t0 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    # Seed 4 eligible merchants (MERCHANT_SUMMARY) and 1 eligible shopper (SHOPPER_BEHAVIOUR)
    for idx in range(4):
        m = await _create_merchant(session, t0, f"Fair Merchant {idx}")
        await record_domain_activity(session, "merchant", m.merchant_id, "profile", t0)
        await record_domain_activity(session, "merchant", m.merchant_id, "health", t0)
        await mark_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_PROFILE, t0)
        await mark_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_HEALTH, t0)
        if idx == 0:
            s_id = uuid.uuid4()
            session.add(
                Shopper(
                    shopper_id=s_id,
                    merchant_id=m.merchant_id,
                    email=f"fair-{idx}@test.com",
                    first_seen_at=t0,
                    last_seen_at=t0,
                )
            )
            await session.flush()
            await record_domain_activity(session, "shopper", s_id, "profile", t0)
            await record_domain_activity(session, "shopper", s_id, "journey", t0)
            await record_domain_activity(session, "shopper", s_id, "segment", t0)
            await mark_processing_success(session, "shopper", s_id, TARGET_SHOPPER_PROFILE, t0)
            await mark_processing_success(session, "shopper", s_id, TARGET_SHOPPER_JOURNEY, t0)
            await mark_processing_success(session, "shopper", s_id, TARGET_SEGMENT_MEMBERSHIP, t0)

    await session.commit()

    items = await discover_knowledge_work_items(
        session,
        knowledge_types=[KnowledgeType.MERCHANT_SUMMARY, KnowledgeType.SHOPPER_BEHAVIOUR],
        batch_size=4,
        max_batches=1,
        as_of=t0 + timedelta(minutes=5),
    )
    assert len(items) == 4
    # First round picks 1 merchant + 1 shopper (fair), remaining 2 slots go to merchants (redistribution!)
    assert items[0].knowledge_type == KnowledgeType.MERCHANT_SUMMARY
    assert items[1].knowledge_type == KnowledgeType.SHOPPER_BEHAVIOUR
    assert items[2].knowledge_type == KnowledgeType.MERCHANT_SUMMARY
    assert items[3].knowledge_type == KnowledgeType.MERCHANT_SUMMARY


@pytest.mark.asyncio
async def test_reset_exhausted_knowledge_items_min_consecutive_failures_zero(session: AsyncSession):
    """Verify min_consecutive_failures=0 recovers systemic FAILED rows without touching SUCCESS/PROCESSING/PENDING."""
    t0 = datetime(2026, 4, 2, 10, 0, tzinfo=timezone.utc)
    m_sys_failed = await _create_merchant(session, t0, "Systemic Failed")
    m_success = await _create_merchant(session, t0, "Success Merchant")
    m_processing = await _create_merchant(session, t0, "Processing Merchant")
    m_pending = await _create_merchant(session, t0, "Pending Merchant")

    p_sys = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_sys_failed.merchant_id)
    p_succ = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_success.merchant_id)
    p_proc = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_processing.merchant_id)
    p_pend = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_pending.merchant_id)

    session.add_all([
        KnowledgeProcessingState(
            point_id=p_sys,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_sys_failed.merchant_id,
            merchant_id=m_sys_failed.merchant_id,
            is_current=True,
            status=KnowledgeStatus.FAILED.value,
            consecutive_failures=0,
            retry_count=2,
            last_error="RateLimiterUnavailableError",
        ),
        KnowledgeProcessingState(
            point_id=p_succ,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_success.merchant_id,
            merchant_id=m_success.merchant_id,
            is_current=True,
            status=KnowledgeStatus.SUCCESS.value,
            consecutive_failures=0,
        ),
        KnowledgeProcessingState(
            point_id=p_proc,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_processing.merchant_id,
            merchant_id=m_processing.merchant_id,
            is_current=True,
            status=KnowledgeStatus.PROCESSING.value,
            consecutive_failures=0,
        ),
        KnowledgeProcessingState(
            point_id=p_pend,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_pending.merchant_id,
            merchant_id=m_pending.merchant_id,
            is_current=True,
            status=KnowledgeStatus.PENDING.value,
            consecutive_failures=0,
        ),
    ])
    await session.commit()

    # Default min_consecutive_failures=1 must NOT reset consecutive_failures=0 row
    assert await reset_exhausted_knowledge_items(session, min_consecutive_failures=1) == 0

    # min_consecutive_failures=0 resets only FAILED rows
    reset_n = await reset_exhausted_knowledge_items(session, min_consecutive_failures=0)
    await session.commit()
    assert reset_n == 1

    assert (await session.get(KnowledgeProcessingState, p_sys)).status == KnowledgeStatus.PENDING.value
    assert (await session.get(KnowledgeProcessingState, p_sys)).retry_count == 2
    assert (await session.get(KnowledgeProcessingState, p_succ)).status == KnowledgeStatus.SUCCESS.value
    assert (await session.get(KnowledgeProcessingState, p_proc)).status == KnowledgeStatus.PROCESSING.value
    assert (await session.get(KnowledgeProcessingState, p_pend)).status == KnowledgeStatus.PENDING.value

    with pytest.raises(ValueError, match="min_consecutive_failures"):
        await reset_exhausted_knowledge_items(session, min_consecutive_failures=-1)
