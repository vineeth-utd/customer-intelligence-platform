from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import uuid

import pytest
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embedding.fake import FakeEmbeddingProvider
from app.ai.llm.base import LLMTransientError, RateLimiterUnavailableError
from app.ai.llm.fake import FakeLLMProvider
from app.data_access.knowledge import get_knowledge_processing_state
from app.data_access.processing_state import mark_processing_success, record_domain_activity
from app.data_access.qdrant import KnowledgeRepository
from app.db.locks import (
    KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_KNOWLEDGE_BOOTSTRAP,
    AdvisoryLockError,
    knowledge_point_lock_id,
    try_advisory_lock,
)
from app.models.merchant import Merchant, Subscription, SubscriptionPlan
from app.models.merchant_health import MerchantHealth
from app.models.profile import MerchantProfile
from app.reference_data.plans import PlanKey
from app.schemas.knowledge import KnowledgeStatus, KnowledgeType, KnowledgeWorkItem
from app.services.knowledge import generate_knowledge_point_id
from app.services.knowledge_incremental import (
    SystemicKnowledgeBatchError,
    deserialize_work_batch,
    discover_knowledge_work_items,
    run_incremental_knowledge_pipeline,
    run_knowledge_batch,
    serialize_work_batches,
)
from app.services.merchant import initialize_reference_data
from app.services.processing_state import TARGET_MERCHANT_HEALTH, TARGET_MERCHANT_PROFILE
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
    try:
        yield db_session
    finally:
        await safe_truncate_test_tables(db_session, _ISOLATED_TABLES)


@pytest.fixture
async def in_memory_qdrant():
    client = AsyncQdrantClient(location=":memory:")
    repo = KnowledgeRepository(client=client, collection_name="test_incremental_knowledge")
    yield repo
    await client.close()


async def _seed_ready_merchant(session: AsyncSession, name: str, at_time: datetime) -> Merchant:
    await initialize_reference_data(session)
    m_id = uuid.uuid4()
    merchant = Merchant(
        merchant_id=m_id,
        shopify_store_id=f"inc-{m_id.hex[:8]}.myshopify.com",
        merchant_name=name,
        email=f"inc-{m_id.hex[:8]}@test.com",
        country="US",
        timezone="UTC",
        store_currency="USD",
        app_install_status="installed",
        created_at=at_time - timedelta(days=10),
        last_active_at=at_time,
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
            amount_paid=Decimal("99.00"),
            started_at=at_time - timedelta(days=10),
            renewal_at=at_time + timedelta(days=20),
        )
    )
    session.add(
        MerchantProfile(
            merchant_id=m_id,
            total_shoppers=25,
            total_products=10,
            total_orders=50,
            total_revenue=Decimal("5000.00"),
            average_order_value=Decimal("100.00"),
            conversion_rate=Decimal("0.04"),
            total_campaigns=1,
            active_campaign_count=1,
            enabled_feature_count=2,
            generated_at=at_time,
        )
    )
    session.add(
        MerchantHealth(
            merchant_id=m_id,
            health_score=82.0,
            health_status="Good",
            churn_risk_score=15.0,
            engagement_score=85.0,
            feature_adoption_score=75.0,
            business_performance_score=86.0,
            calculated_at=at_time,
        )
    )
    await record_domain_activity(session, "merchant", m_id, "merchant", at_time)
    await record_domain_activity(session, "merchant", m_id, "profile", at_time)
    await record_domain_activity(session, "merchant", m_id, "health", at_time)
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_PROFILE, at_time)
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_HEALTH, at_time)
    await session.commit()
    return merchant


@pytest.mark.asyncio
async def test_incremental_knowledge_pipeline_end_to_end_and_watermark_race_safety(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
    caplog: pytest.LogCaptureFixture,
):
    t1 = datetime(2026, 4, 5, 10, 0, tzinfo=timezone.utc)
    merchant = await _seed_ready_merchant(session, "Race Safe Store", t1)
    fake_embedding = FakeEmbeddingProvider(dimension=384)

    class ConcurrentActivityLLM(FakeLLMProvider):
        async def complete(self, messages, temperature=0.0, max_tokens=512):
            # Simulate concurrent domain activity arriving at t2 > t1 while LLM is running
            t2 = t1 + timedelta(minutes=2)
            async with test_session_factory() as s:
                await record_domain_activity(s, "merchant", merchant.merchant_id, "health", t2)
                await mark_processing_success(s, "merchant", merchant.merchant_id, TARGET_MERCHANT_HEALTH, t2)
                await s.commit()
            return await super().complete(messages, temperature, max_tokens)

    llm_1 = ConcurrentActivityLLM(
        responses="Race Safe Store generated $5000.00 across 50 orders with Good health."
    )

    with caplog.at_level(logging.INFO):
        summaries_1 = await run_incremental_knowledge_pipeline(
            knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
            as_of=t1 + timedelta(seconds=10),
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
            qdrant_repo=in_memory_qdrant,
            llm_provider=llm_1,
            embedding_provider=fake_embedding,
        )

    assert len(summaries_1) == 1
    assert summaries_1[0].succeeded == 1
    assert summaries_1[0].failed == 0
    # Structured batch telemetry must never leak summary text
    assert "Race Safe Store generated $5000.00" not in caplog.text

    point_id = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, merchant.merchant_id)
    async with test_session_factory() as db:
        state_1 = await get_knowledge_processing_state(db, point_id)
        assert state_1 is not None
        # Watermark must preserve t1 (discovered source watermark), leaving t2 still eligible!
        assert state_1.source_watermark == t1
        assert state_1.status == KnowledgeStatus.SUCCESS.value

    # Second run must pick up the concurrent t2 activity and advance watermark to t2
    llm_2 = FakeLLMProvider(
        responses="Race Safe Store refreshed at t2 with $5000.00 across 50 orders."
    )
    summaries_2 = await run_incremental_knowledge_pipeline(
        knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
        as_of=t1 + timedelta(minutes=5),
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm_2,
        embedding_provider=fake_embedding,
    )
    assert len(summaries_2) == 1
    assert summaries_2[0].succeeded == 1

    # Third run with no changes must skip cleanly (0 batches discovered)
    summaries_3 = await run_incremental_knowledge_pipeline(
        knowledge_types=[KnowledgeType.MERCHANT_SUMMARY],
        as_of=t1 + timedelta(minutes=6),
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm_2,
        embedding_provider=fake_embedding,
    )
    assert summaries_3 == []


@pytest.mark.asyncio
async def test_per_item_isolation_duplicate_skip_and_lock_contention(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
):
    t1 = datetime(2026, 4, 5, 11, 0, tzinfo=timezone.utc)
    m_ok = await _seed_ready_merchant(session, "Healthy Store", t1)
    m_bad = await _seed_ready_merchant(session, "Transient Fail Store", t1)
    m_locked = await _seed_ready_merchant(session, "Locked Store", t1)

    async with test_session_factory() as s:
        items = await discover_knowledge_work_items(
            s, knowledge_types=[KnowledgeType.MERCHANT_SUMMARY], as_of=t1 + timedelta(seconds=10)
        )
    assert len(items) == 3

    batches = serialize_work_batches([items])
    roundtrip_items = deserialize_work_batch(batches[0])
    assert len(roundtrip_items) == 3

    fake_embedding = FakeEmbeddingProvider(dimension=384)

    class SelectiveFailLLM(FakeLLMProvider):
        async def complete(self, messages, temperature=0.0, max_tokens=512):
            if any("Transient Fail Store" in m.content for m in messages):
                raise LLMTransientError("Simulated transient per-item failure")
            return await super().complete(messages, temperature, max_tokens)

    # Hold external per-point advisory lock on m_locked during batch execution
    pid_locked = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_locked.merchant_id)
    pid_bad = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_bad.merchant_id)
    pid_ok = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_ok.merchant_id)

    async with try_advisory_lock(
        knowledge_point_lock_id(pid_locked),
        "external_holder",
        lock_engine=test_engine_fixture,
    ):
        batch_summary = await run_knowledge_batch(
            roundtrip_items,
            max_concurrency=2,
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
            qdrant_repo=in_memory_qdrant,
            llm_provider=SelectiveFailLLM(
                responses="Healthy Store generated $5000.00 revenue across 50 orders."
            ),
            embedding_provider=fake_embedding,
        )

    assert batch_summary.succeeded == 1
    assert batch_summary.failed == 1
    assert batch_summary.skipped_locked == 1

    # Verify lock contention did NOT create or increment failure count on m_locked
    async with test_session_factory() as db:
        assert await get_knowledge_processing_state(db, pid_locked) is None
        bad_state = await get_knowledge_processing_state(db, pid_bad)
        assert bad_state is not None
        assert bad_state.status == KnowledgeStatus.FAILED.value
        assert bad_state.consecutive_failures == 1
        assert bad_state.retry_count == 1
        assert (await get_knowledge_processing_state(db, pid_ok)).status == KnowledgeStatus.SUCCESS.value

    # Re-running the exact same batch (simulating Airflow retry) skips m_ok without extra LLM call,
    # skips m_bad due to 15m cooldown, and generates now-unlocked m_locked!
    replay_llm = FakeLLMProvider(
        responses="Locked Store generated $5000.00 revenue across 50 orders."
    )
    retry_summary = await run_knowledge_batch(
        roundtrip_items,
        max_concurrency=2,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
        qdrant_repo=in_memory_qdrant,
        llm_provider=replay_llm,
        embedding_provider=fake_embedding,
    )
    assert retry_summary.succeeded == 1
    assert retry_summary.skipped_stale_or_fresh == 2
    assert len(replay_llm.calls) == 1


@pytest.mark.asyncio
async def test_systemic_failure_classification_preserves_item_retry_budget_and_workflow_guards(
    session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
    in_memory_qdrant: KnowledgeRepository,
):
    t1 = datetime(2026, 4, 5, 12, 0, tzinfo=timezone.utc)
    merchant = await _seed_ready_merchant(session, "Systemic Guard Store", t1)
    pid = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, merchant.merchant_id)
    item = KnowledgeWorkItem(
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY,
        entity_id=merchant.merchant_id,
        merchant_id=merchant.merchant_id,
        is_current=True,
        source_watermark=t1,
        as_of=t1,
    )

    class DownLimiterLLM(FakeLLMProvider):
        async def complete(self, messages, temperature=0.0, max_tokens=512):
            raise RateLimiterUnavailableError("Redis unavailable")

    with pytest.raises(SystemicKnowledgeBatchError, match="RateLimiterUnavailableError"):
        await run_knowledge_batch(
            [item],
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
            qdrant_repo=in_memory_qdrant,
            llm_provider=DownLimiterLLM(),
            embedding_provider=FakeEmbeddingProvider(dimension=384),
        )

    # Systemic outage marks status FAILED for observability WITHOUT burning consecutive_failures!
    async with test_session_factory() as db:
        st = await get_knowledge_processing_state(db, pid)
        assert st is not None
        assert st.status == KnowledgeStatus.FAILED.value
        assert st.consecutive_failures == 0

    # Exclusive LOCK_HISTORICAL_BOOTSTRAP or LOCK_KNOWLEDGE_BOOTSTRAP skips item without failure
    for guard_lock, guard_name in (
        (LOCK_HISTORICAL_BOOTSTRAP, "historical_bootstrap"),
        (LOCK_KNOWLEDGE_BOOTSTRAP, "knowledge_bootstrap"),
    ):
        async with try_advisory_lock(guard_lock, guard_name, lock_engine=test_engine_fixture):
            summary = await run_knowledge_batch(
                [item],
                session_factory=test_session_factory,
                lock_engine=test_engine_fixture,
                qdrant_repo=in_memory_qdrant,
                llm_provider=FakeLLMProvider(responses="Should not run while bootstrap lock held."),
                embedding_provider=FakeEmbeddingProvider(dimension=384),
            )
            assert summary.skipped_locked == 1
            assert summary.succeeded == 0

    # Shared guard order itself succeeds cleanly when free
    async with try_advisory_lock(
        knowledge_point_lock_id(pid),
        f"knowledge_point:{pid}",
        shared_guards=KNOWLEDGE_WORKFLOW_SHARED_GUARDS,
        lock_engine=test_engine_fixture,
    ):
        pass
