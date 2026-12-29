import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embedding.fake import FakeEmbeddingProvider
from app.ai.llm.base import LLMTransientError, RateLimiterUnavailableError
from app.ai.llm.fake import FakeLLMProvider
from app.config.settings import Settings
from app.data_access.knowledge import get_knowledge_processing_state
from app.data_access.processing_state import mark_processing_success, record_domain_activity
from app.data_access.qdrant import KnowledgeRepository
from app.db.locks import (
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_KNOWLEDGE_BOOTSTRAP,
    AdvisoryLockError,
    try_advisory_lock,
)
from app.models.campaign import Campaign
from app.models.journey import ShopperJourney
from app.models.knowledge import KnowledgeProcessingState
from app.models.merchant import Merchant, Subscription, SubscriptionPlan
from app.models.merchant_health import MerchantHealth
from app.models.metrics import CampaignAnalyticsDaily, MerchantMetricsDaily, PlatformMetricsDaily
from app.models.order import Order
from app.models.profile import MerchantProfile, ShopperProfile
from app.models.segmentation import ShopperSegmentMember
from app.models.shopper import Shopper, ShopperSegment
from app.reference_data.plans import PlanKey
from app.schemas.knowledge import KnowledgeStatus, KnowledgeType
from app.services.analytics import refresh_aggregate_views
from app.services.bootstrap import run_historical_bootstrap
from app.services.knowledge import generate_knowledge_point_id
from app.services.knowledge_bootstrap import run_ai_knowledge_bootstrap
from app.services.knowledge_incremental import (
    SystemicKnowledgeBatchError,
    _revalidate_work_item_under_lock,
    discover_knowledge_work_items,
    run_incremental_knowledge_pipeline,
    run_knowledge_batch,
)
from app.services.merchant import initialize_reference_data
from app.services.processing_state import (
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
)
from tests.database import safe_truncate_test_tables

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


@pytest.fixture
async def in_memory_qdrant():
    client = AsyncQdrantClient(location=":memory:")
    repo = KnowledgeRepository(client=client, collection_name="test_knowledge_bootstrap")
    yield repo
    await client.close()


async def _seed_merchant_with_deps(
    session: AsyncSession,
    *,
    name: str,
    created_at: datetime,
    ready_at: datetime,
    include_health: bool = True,
) -> Merchant:
    await initialize_reference_data(session)
    m_id = uuid.uuid4()
    merchant = Merchant(
        merchant_id=m_id,
        shopify_store_id=f"boot-{m_id.hex[:8]}.myshopify.com",
        merchant_name=name,
        email=f"boot-{m_id.hex[:8]}@test.com",
        country="US",
        timezone="UTC",
        store_currency="USD",
        app_install_status="installed",
        created_at=created_at,
        last_active_at=ready_at,
    )
    session.add(merchant)

    plan = await session.scalar(
        select(SubscriptionPlan).where(SubscriptionPlan.plan_key == PlanKey.GROWTH.value)
    )
    session.add(
        Subscription(
            merchant_id=m_id,
            plan_id=plan.plan_id,
            status="ACTIVE",
            billing_cycle="MONTHLY",
            amount_paid=99.0,
            started_at=created_at,
        )
    )
    session.add(
        MerchantProfile(
            merchant_id=m_id,
            total_shoppers=10,
            total_products=5,
            total_orders=20,
            total_revenue=2000.0,
            average_order_value=100.0,
            conversion_rate=0.25,
            total_campaigns=2,
            active_campaign_count=1,
            enabled_feature_count=1,
            generated_at=ready_at,
        )
    )
    await record_domain_activity(session, "merchant", m_id, "profile", ready_at)
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_PROFILE, ready_at)

    if include_health:
        session.add(
            MerchantHealth(
                merchant_id=m_id,
                health_score=84.0,
                health_status="HEALTHY",
                churn_risk_score=10.0,
                engagement_score=85.0,
                feature_adoption_score=75.0,
                business_performance_score=88.0,
                calculated_at=ready_at,
            )
        )
        await record_domain_activity(session, "merchant", m_id, "health", ready_at)
        await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_HEALTH, ready_at)

    await session.flush()
    return merchant


async def _seed_daily_month(
    session: AsyncSession,
    *,
    merchant_id: uuid.UUID,
    year: int,
    month: int,
    days_count: int,
    generated_at: datetime,
) -> None:
    for day_num in range(1, days_count + 1):
        d = date(year, month, day_num)
        session.add(
            PlatformMetricsDaily(
                metric_date=d,
                active_merchants=1,
                new_merchants=0,
                installed_merchants=1,
                uninstalled_merchants=0,
                new_subscriptions=0,
                subscription_upgrades=0,
                subscription_downgrades=0,
                subscription_cancellations=0,
                total_revenue=100.0,
                total_orders=1,
                active_shoppers=1,
                generated_at=generated_at,
            )
        )
        session.add(
            MerchantMetricsDaily(
                merchant_id=merchant_id,
                metric_date=d,
                revenue=100.0,
                order_count=1,
                unique_shoppers=1,
                new_shoppers=0,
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
                generated_at=generated_at,
            )
        )


@pytest.mark.asyncio
async def test_ai_knowledge_bootstrap_populates_all_six_types_and_reruns_idempotently(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
):
    launch_dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    eval_time = datetime(2026, 4, 5, 12, 0, tzinfo=timezone.utc)
    m = await _seed_merchant_with_deps(
        session,
        name="Full Corpus Store",
        created_at=launch_dt,
        ready_at=eval_time - timedelta(minutes=10),
    )

    # Shopper with Profile, Segment, and Converted Journey
    s_id = uuid.uuid4()
    session.add(
        Shopper(
            shopper_id=s_id,
            merchant_id=m.merchant_id,
            email="shopper-corpus@test.com",
            first_seen_at=launch_dt,
            last_seen_at=eval_time - timedelta(hours=1),
        )
    )
    seg = ShopperSegment(
        segment_id=uuid.uuid4(),
        merchant_id=m.merchant_id,
        segment_name="VIP Buyers",
        segment_definition={"type": "all_shoppers"},
    )
    session.add(seg)
    await session.flush()

    session.add(
        ShopperProfile(
            shopper_id=s_id,
            total_orders=2,
            total_spend=240.0,
            average_order_value=120.0,
            wishlist_item_count=1,
            save_for_later_item_count=0,
            campaign_engagement_count=1,
            generated_at=eval_time - timedelta(minutes=5),
        )
    )
    session.add(
        ShopperSegmentMember(
            shopper_id=s_id,
            segment_id=seg.segment_id,
            generated_at=eval_time - timedelta(minutes=5),
        )
    )
    order_id = uuid.uuid4()
    session.add(
        Order(
            order_id=order_id,
            merchant_id=m.merchant_id,
            shopper_id=s_id,
            currency="USD",
            order_status="completed",
            total_amount=Decimal("120.00"),
            placed_at=datetime(2026, 2, 15, 11, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 2, 15, 11, 5, tzinfo=timezone.utc),
            created_at=datetime(2026, 2, 15, 11, 0, tzinfo=timezone.utc),
            updated_at=datetime(2026, 2, 15, 11, 5, tzinfo=timezone.utc),
        )
    )
    await session.flush()
    j_id = uuid.uuid4()
    session.add(
        ShopperJourney(
            journey_id=j_id,
            merchant_id=m.merchant_id,
            shopper_id=s_id,
            entry_source="email",
            started_at=datetime(2026, 2, 15, 10, 30, tzinfo=timezone.utc),
            ended_at=datetime(2026, 2, 15, 11, 5, tzinfo=timezone.utc),
            journey_status="CONVERTED",
            converted=True,
            order_id=order_id,
            generated_at=eval_time - timedelta(minutes=5),
        )
    )
    await session.flush()

    await record_domain_activity(session, "shopper", s_id, "profile", eval_time - timedelta(minutes=5))
    await record_domain_activity(session, "shopper", s_id, "journey", eval_time - timedelta(minutes=5))
    await record_domain_activity(session, "shopper", s_id, "segment", eval_time - timedelta(minutes=5))
    await mark_processing_success(session, "shopper", s_id, TARGET_SHOPPER_PROFILE, eval_time - timedelta(minutes=5))
    await mark_processing_success(session, "shopper", s_id, TARGET_SHOPPER_JOURNEY, eval_time - timedelta(minutes=5))
    await mark_processing_success(session, "shopper", s_id, TARGET_SEGMENT_MEMBERSHIP, eval_time - timedelta(minutes=5))

    # Active & Completed Campaigns with fresh MV
    c_active = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=m.merchant_id,
        campaign_name="Spring Launch",
        campaign_type="promotional",
        campaign_medium="email",
        status="active",
        segment_id=seg.segment_id,
        start_at=datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc),
        end_at=None,
        created_at=datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=eval_time - timedelta(minutes=10),
    )
    c_done = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=m.merchant_id,
        campaign_name="Winter Recap",
        campaign_type="promotional",
        campaign_medium="email",
        status="completed",
        segment_id=seg.segment_id,
        start_at=datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2026, 2, 20, 23, 59, tzinfo=timezone.utc),
        created_at=datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 2, 21, 0, 0, tzinfo=timezone.utc),
    )
    session.add_all([c_active, c_done])
    await session.flush()

    for camp in (c_active, c_done):
        session.add(
            CampaignAnalyticsDaily(
                campaign_id=camp.campaign_id,
                metric_date=date(2026, 3, 2) if camp is c_active else date(2026, 2, 10),
                delivered_count=100,
                opened_count=40,
                clicked_count=10,
                converted_count=2,
                attributed_order_count=2,
                attributed_revenue=Decimal("200.00"),
                open_rate=Decimal("0.40"),
                click_through_rate=Decimal("0.10"),
                conversion_rate=Decimal("0.02"),
                generated_at=eval_time - timedelta(minutes=5),
            )
        )
        await record_domain_activity(session, "campaign", camp.campaign_id, "analytics", eval_time - timedelta(minutes=5))

    await _seed_daily_month(session, merchant_id=m.merchant_id, year=2026, month=2, days_count=28, generated_at=eval_time)
    await session.commit()
    await refresh_aggregate_views(session)
    await session.commit()

    llm = FakeLLMProvider(
        responses="Verified deterministic store summary reporting accurate metrics and identifiers for retrieval."
    )
    embedding = FakeEmbeddingProvider(dimension=384)

    summary = await run_ai_knowledge_bootstrap(
        batch_size=3,
        max_concurrency=2,
        evaluation_time=eval_time,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=embedding,
    )

    assert summary.stopped_reason == "discovery_exhausted"
    assert summary.discovery_exhausted is True
    assert summary.corpus_complete is True
    # 1 merchant_summary + 1 shopper_behaviour + 2 campaign_summary + 1 shopper_journey + 1 merchant_perf(Feb) + 1 platform_perf(Feb) = 7
    assert summary.total_dispatched == 7
    assert summary.succeeded == 7
    assert summary.failed == 0
    assert summary.succeeded_current_count == 7
    assert summary.remaining_eligible_count == 0
    assert summary.deferred_retry_count == 0
    assert summary.exhausted_failed_count == 0
    assert summary.blocked_unready_count == 0

    pid_merchant = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m.merchant_id)
    pid_camp_done = generate_knowledge_point_id(KnowledgeType.CAMPAIGN_SUMMARY, c_done.campaign_id)
    pid_journey = generate_knowledge_point_id(KnowledgeType.SHOPPER_JOURNEY, j_id)
    pid_m_perf = generate_knowledge_point_id(KnowledgeType.MERCHANT_PERFORMANCE, m.merchant_id, date(2026, 2, 1), date(2026, 2, 28))

    pt_merchant = await in_memory_qdrant.get_knowledge_point(pid_merchant)
    pt_camp_done = await in_memory_qdrant.get_knowledge_point(pid_camp_done)
    pt_journey = await in_memory_qdrant.get_knowledge_point(pid_journey)
    pt_m_perf = await in_memory_qdrant.get_knowledge_point(pid_m_perf)
    assert pt_merchant is not None and pt_merchant["payload"]["is_current"] is True
    assert pt_camp_done is not None and pt_camp_done["payload"]["is_current"] is False
    assert pt_journey is not None and pt_journey["payload"]["is_current"] is False
    assert pt_m_perf is not None and pt_m_perf["payload"]["is_current"] is False

    # Rerunning immediately skips entire corpus with zero LLM calls
    rerun_llm = FakeLLMProvider()
    rerun_summary = await run_ai_knowledge_bootstrap(
        batch_size=5,
        evaluation_time=eval_time + timedelta(minutes=2),
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=rerun_llm,
        embedding_provider=embedding,
    )
    assert rerun_summary.total_dispatched == 0
    assert rerun_summary.corpus_complete is True
    assert len(rerun_llm.calls) == 0


@pytest.mark.asyncio
async def test_ai_knowledge_bootstrap_date_range_semantics_and_post_lock_boundaries(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
):
    launch_dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    eval_time = datetime(2026, 4, 5, 12, 0, tzinfo=timezone.utc)
    m = await _seed_merchant_with_deps(
        session,
        name="Range Scope Store",
        created_at=launch_dt,
        ready_at=eval_time - timedelta(minutes=10),
    )

    s_id = uuid.uuid4()
    session.add(
        Shopper(
            shopper_id=s_id,
            merchant_id=m.merchant_id,
            email="range@test.com",
            first_seen_at=launch_dt,
            last_seen_at=eval_time,
        )
    )
    await session.flush()
    session.add(
        ShopperProfile(
            shopper_id=s_id,
            total_orders=1,
            total_spend=100.0,
            average_order_value=100.0,
            wishlist_item_count=0,
            save_for_later_item_count=0,
            campaign_engagement_count=0,
            generated_at=eval_time,
        )
    )
    await record_domain_activity(session, "shopper", s_id, "profile", eval_time)
    await record_domain_activity(session, "shopper", s_id, "journey", eval_time)
    await record_domain_activity(session, "shopper", s_id, "segment", eval_time)
    await mark_processing_success(session, "shopper", s_id, TARGET_SHOPPER_PROFILE, eval_time)
    await mark_processing_success(session, "shopper", s_id, TARGET_SHOPPER_JOURNEY, eval_time)
    await mark_processing_success(session, "shopper", s_id, TARGET_SEGMENT_MEMBERSHIP, eval_time)

    # Feb vs Mar completed journeys
    j_feb = uuid.uuid4()
    j_mar = uuid.uuid4()
    session.add_all([
        ShopperJourney(
            journey_id=j_feb,
            merchant_id=m.merchant_id,
            shopper_id=s_id,
            entry_source="direct",
            started_at=datetime(2026, 2, 10, 10, 0, tzinfo=timezone.utc),
            ended_at=datetime(2026, 2, 10, 10, 30, tzinfo=timezone.utc),
            journey_status="NON_CONVERTING",
            converted=False,
            generated_at=eval_time,
        ),
        ShopperJourney(
            journey_id=j_mar,
            merchant_id=m.merchant_id,
            shopper_id=s_id,
            entry_source="organic",
            started_at=datetime(2026, 3, 12, 14, 0, tzinfo=timezone.utc),
            ended_at=datetime(2026, 3, 12, 14, 20, tzinfo=timezone.utc),
            journey_status="NON_CONVERTING",
            converted=False,
            generated_at=eval_time,
        ),
    ])

    # Jan-only campaign (excluded by Mar range) vs Mar-overlapping campaign (included)
    seg_range = ShopperSegment(
        segment_id=uuid.uuid4(),
        merchant_id=m.merchant_id,
        segment_name="All Range Shoppers",
        segment_definition={"type": "all_shoppers"},
    )
    session.add(seg_range)
    await session.flush()

    c_jan = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=m.merchant_id,
        segment_id=seg_range.segment_id,
        campaign_name="Jan Clearance",
        campaign_type="promotional",
        campaign_medium="email",
        status="completed",
        start_at=datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2026, 1, 31, 23, 59, tzinfo=timezone.utc),
        created_at=datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc),
    )
    c_mar = Campaign(
        campaign_id=uuid.uuid4(),
        merchant_id=m.merchant_id,
        segment_id=seg_range.segment_id,
        campaign_name="March Promo",
        campaign_type="promotional",
        campaign_medium="email",
        status="completed",
        start_at=datetime(2026, 2, 20, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2026, 3, 15, 23, 59, tzinfo=timezone.utc),
        created_at=datetime(2026, 2, 20, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 3, 16, 0, 0, tzinfo=timezone.utc),
    )
    session.add_all([c_jan, c_mar])

    # Seed Feb (28 days) + Mar (31 days) + partial Apr (2 days)
    await _seed_daily_month(session, merchant_id=m.merchant_id, year=2026, month=2, days_count=28, generated_at=eval_time)
    await _seed_daily_month(session, merchant_id=m.merchant_id, year=2026, month=3, days_count=31, generated_at=eval_time)
    await _seed_daily_month(session, merchant_id=m.merchant_id, year=2026, month=4, days_count=2, generated_at=eval_time)
    await session.commit()

    llm = FakeLLMProvider(
        responses="Verified deterministic store summary reporting accurate metrics and identifiers for retrieval."
    )
    summary = await run_ai_knowledge_bootstrap(
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 31),
        evaluation_time=eval_time,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=FakeEmbeddingProvider(dimension=384),
    )

    # Selected: merchant_summary(1) + shopper_behaviour(1) + c_mar(1) + j_mar(1) + Mar m_perf(1) + Mar p_perf(1) = 6
    assert summary.total_dispatched == 6
    assert summary.succeeded == 6
    assert summary.corpus_complete is True

    # Excluded Feb / Jan items remain ungenerated, while Mar items + current snapshots exist
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m.merchant_id)) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.SHOPPER_BEHAVIOUR, s_id)) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.SHOPPER_JOURNEY, j_mar)) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.SHOPPER_JOURNEY, j_feb)) is None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.CAMPAIGN_SUMMARY, c_mar.campaign_id)) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.CAMPAIGN_SUMMARY, c_jan.campaign_id)) is None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.MERCHANT_PERFORMANCE, m.merchant_id, date(2026, 3, 1), date(2026, 3, 31))) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.MERCHANT_PERFORMANCE, m.merchant_id, date(2026, 2, 1), date(2026, 2, 28))) is None

    # Verify current derived snapshots stamp evaluation_time (eval_time), NOT historical end_date (2026-03-31)
    pt_m = await in_memory_qdrant.get_knowledge_point(generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m.merchant_id))
    assert pt_m is not None
    assert datetime.fromisoformat(pt_m["payload"]["as_of"]) == eval_time

    # Post-lock revalidation preserves historical selection bounds when an entity changes outside range
    feb_items = await discover_knowledge_work_items(
        session,
        knowledge_types=[KnowledgeType.SHOPPER_JOURNEY],
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
        as_of=eval_time,
    )
    assert len(feb_items) == 1
    assert feb_items[0].entity_id == j_feb
    reval_out_of_range = await _revalidate_work_item_under_lock(
        session,
        feb_items[0],
        Settings(),
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 31),
        revalidation_eval_time=eval_time,
    )
    assert reval_out_of_range is None


@pytest.mark.asyncio
async def test_ai_knowledge_bootstrap_distinguishes_exhaustion_from_corpus_completion_and_bounds(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
):
    eval_time = datetime(2026, 4, 5, 12, 0, tzinfo=timezone.utc)
    m_ok_1 = await _seed_merchant_with_deps(session, name="Ready Store 1", created_at=eval_time - timedelta(days=5), ready_at=eval_time - timedelta(minutes=5))
    m_ok_2 = await _seed_merchant_with_deps(session, name="Ready Store 2", created_at=eval_time - timedelta(days=5), ready_at=eval_time - timedelta(minutes=5))
    m_fail = await _seed_merchant_with_deps(session, name="Failing Store", created_at=eval_time - timedelta(days=5), ready_at=eval_time - timedelta(minutes=5))
    m_exhausted = await _seed_merchant_with_deps(session, name="Exhausted Store", created_at=eval_time - timedelta(days=5), ready_at=eval_time - timedelta(minutes=5))
    m_blocked = await _seed_merchant_with_deps(
        session,
        name="Blocked Store",
        created_at=eval_time - timedelta(days=5),
        ready_at=eval_time - timedelta(minutes=5),
        include_health=False,
    )

    pid_exhausted = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_exhausted.merchant_id)
    session.add(
        KnowledgeProcessingState(
            point_id=pid_exhausted,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=m_exhausted.merchant_id,
            merchant_id=m_exhausted.merchant_id,
            is_current=True,
            status=KnowledgeStatus.FAILED.value,
            consecutive_failures=5,
            retry_count=5,
            last_attempted_at=eval_time - timedelta(hours=2),
            attempted_source_watermark=eval_time - timedelta(minutes=5),
            last_error="exhausted",
        )
    )
    await session.commit()

    class TransientOnNamedLLM(FakeLLMProvider):
        async def complete(self, messages, temperature=0.0, max_tokens=512):
            if any("Failing Store" in m.content for m in messages):
                raise LLMTransientError("Simulated transient failure")
            return await super().complete(messages, temperature, max_tokens)

    # Even with cooldown=0, bootstrap runs each item at most once per run and enforces max_items=2 cleanly
    zero_cooldown_settings = Settings(knowledge_failed_retry_cooldown_minutes=0)
    partial_summary = await run_ai_knowledge_bootstrap(
        knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
        batch_size=3,
        max_items=2,
        max_concurrency=2,
        evaluation_time=eval_time,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=TransientOnNamedLLM(
            responses="Verified deterministic store summary reporting accurate metrics and identifiers for retrieval."
        ),
        embedding_provider=FakeEmbeddingProvider(dimension=384),
        active_settings=zero_cooldown_settings,
    )
    assert partial_summary.batches_executed == 1
    assert partial_summary.total_dispatched == 2
    assert partial_summary.stopped_reason == "max_items_reached"
    assert partial_summary.discovery_exhausted is False
    assert partial_summary.corpus_complete is False
    assert partial_summary.remaining_eligible_count == 1  # Failing Store not yet reached

    # Drain remaining discoverable work -> discovery_exhausted=True, yet corpus_complete=False!
    drain_summary = await run_ai_knowledge_bootstrap(
        knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
        batch_size=3,
        max_concurrency=2,
        evaluation_time=eval_time,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=TransientOnNamedLLM(
            responses="Verified deterministic store summary reporting accurate metrics and identifiers for retrieval."
        ),
        embedding_provider=FakeEmbeddingProvider(dimension=384),
        active_settings=zero_cooldown_settings,
    )
    assert drain_summary.stopped_reason == "discovery_exhausted"
    assert drain_summary.discovery_exhausted is True
    assert drain_summary.corpus_complete is False
    assert drain_summary.exhausted_failed_count == 1
    assert drain_summary.blocked_unready_count == 1
    assert drain_summary.remaining_eligible_count + drain_summary.deferred_retry_count == 1
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_ok_1.merchant_id)) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_ok_2.merchant_id)) is not None
    assert await get_knowledge_processing_state(session, generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_blocked.merchant_id)) is None


@pytest.mark.asyncio
async def test_ai_knowledge_bootstrap_workflow_locks_nested_guard_and_cancellation_cleanup(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
):
    eval_time = datetime(2026, 4, 5, 12, 0, tzinfo=timezone.utc)
    m = await _seed_merchant_with_deps(
        session,
        name="Lock Verified Store",
        created_at=eval_time - timedelta(days=5),
        ready_at=eval_time - timedelta(minutes=5),
    )
    await session.commit()

    fake_embedding = FakeEmbeddingProvider(dimension=384)

    # 1. Holding LOCK_HISTORICAL_BOOTSTRAP or LOCK_KNOWLEDGE_BOOTSTRAP prevents AI bootstrap from starting
    for blocker_id, blocker_name in (
        (LOCK_HISTORICAL_BOOTSTRAP, "historical_bootstrap"),
        (LOCK_KNOWLEDGE_BOOTSTRAP, "knowledge_bootstrap"),
    ):
        async with try_advisory_lock(blocker_id, blocker_name, lock_engine=test_engine_fixture):
            with pytest.raises(AdvisoryLockError):
                await run_ai_knowledge_bootstrap(
                    knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
                    evaluation_time=eval_time,
                    session_factory=test_session_factory,
                    lock_engine=test_engine_fixture,
                    qdrant_repo=in_memory_qdrant,
                    llm_provider=FakeLLMProvider(),
                    embedding_provider=fake_embedding,
                )

    # 2. Inside outer AI Knowledge Bootstrap, inner items succeed (no self-deadlock on LOCK_KNOWLEDGE_BOOTSTRAP),
    # while concurrent deterministic bootstrap, incremental pipeline, and public run_knowledge_batch are blocked!
    pre_discovered_items = await discover_knowledge_work_items(
        session,
        knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
        as_of=eval_time,
    )
    assert len(pre_discovered_items) == 1

    entered_llm = asyncio.Event()
    release_llm = asyncio.Event()

    class CoordinatedLLM(FakeLLMProvider):
        async def complete(self, messages, temperature=0.0, max_tokens=512):
            entered_llm.set()
            await release_llm.wait()
            return await super().complete(messages, temperature, max_tokens)

    boot_task = asyncio.create_task(
        run_ai_knowledge_bootstrap(
            knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
            evaluation_time=eval_time,
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
            qdrant_repo=in_memory_qdrant,
            llm_provider=CoordinatedLLM(
                responses="Lock verified store summary reporting accurate metrics for semantic retrieval."
            ),
            embedding_provider=fake_embedding,
        )
    )

    try:
        await asyncio.wait_for(entered_llm.wait(), timeout=5.0)

        with pytest.raises(AdvisoryLockError):
            await run_historical_bootstrap(
                start_date=date(2026, 3, 1),
                end_date=date(2026, 3, 2),
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
            )

        with pytest.raises(AdvisoryLockError):
            await run_incremental_knowledge_pipeline(
                knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
                qdrant_repo=in_memory_qdrant,
                llm_provider=FakeLLMProvider(),
                embedding_provider=fake_embedding,
            )

        public_batch = await run_knowledge_batch(
            pre_discovered_items,
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
            qdrant_repo=in_memory_qdrant,
            llm_provider=FakeLLMProvider(),
            embedding_provider=fake_embedding,
        )
        assert public_batch.skipped_locked == 1
        assert public_batch.succeeded == 0
    finally:
        release_llm.set()

    completed = await boot_task
    assert completed.succeeded == 1
    assert completed.corpus_complete is True

    # 3. Systemic error releases locks cleanly and aborts batch without burning retries
    await record_domain_activity(session, "merchant", m.merchant_id, "health", eval_time + timedelta(minutes=1))
    await mark_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_HEALTH, eval_time + timedelta(minutes=1))
    await session.commit()

    class SystemicFailLLM(FakeLLMProvider):
        async def complete(self, messages, temperature=0.0, max_tokens=512):
            raise RateLimiterUnavailableError("Redis down")

    with pytest.raises(SystemicKnowledgeBatchError):
        await run_ai_knowledge_bootstrap(
            knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
            evaluation_time=eval_time + timedelta(minutes=2),
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
            qdrant_repo=in_memory_qdrant,
            llm_provider=SystemicFailLLM(),
            embedding_provider=fake_embedding,
        )

    # Lock must be completely released after systemic abort
    async with try_advisory_lock(LOCK_KNOWLEDGE_BOOTSTRAP, "verify_released", lock_engine=test_engine_fixture):
        pass

    # 4. Task cancellation during batch execution closes owned providers/clients and releases lock
    owned_llm = MagicMock()
    cancel_entered = asyncio.Event()

    async def _blocking_complete(*args, **kwargs):
        cancel_entered.set()
        await asyncio.sleep(60)

    owned_llm.complete = _blocking_complete
    owned_llm.aclose = AsyncMock()

    owned_repo = KnowledgeRepository(
        client=AsyncQdrantClient(location=":memory:"),
        collection_name="test_cancel_cleanup",
    )
    owned_repo_close = AsyncMock()
    owned_repo.client.close = owned_repo_close  # type: ignore[method-assign]

    # Reset failed status on m so it is eligible again
    await session.execute(
        KnowledgeProcessingState.__table__.delete().where(
            KnowledgeProcessingState.point_id == generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m.merchant_id)
        )
    )
    await session.commit()

    with (
        patch("app.services.knowledge_bootstrap._build_batch_llm_provider", return_value=owned_llm),
        patch("app.services.knowledge_bootstrap.get_qdrant_client", return_value=owned_repo.client),
    ):
        cancel_task = asyncio.create_task(
            run_ai_knowledge_bootstrap(
                knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
                evaluation_time=eval_time + timedelta(minutes=3),
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
                embedding_provider=fake_embedding,
            )
        )
        await asyncio.wait_for(cancel_entered.wait(), timeout=5.0)
        cancel_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task

    owned_llm.aclose.assert_awaited_once()
    owned_repo_close.assert_awaited_once()
    async with try_advisory_lock(LOCK_KNOWLEDGE_BOOTSTRAP, "verify_released_after_cancel", lock_engine=test_engine_fixture):
        pass
