from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embedding.fake import FakeEmbeddingProvider
from app.ai.llm.fake import FakeLLMProvider
from app.config.settings import Settings, settings
from app.data_access.knowledge import get_knowledge_processing_state
from app.data_access.processing_state import mark_processing_success, record_domain_activity
from app.data_access.qdrant import (
    KnowledgeRepository,
    KnowledgeRepositoryError,
    get_qdrant_client,
)
from app.db.locks import (
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_KNOWLEDGE_BOOTSTRAP,
    LOCK_KNOWLEDGE_MAINTENANCE,
    AdvisoryLockError,
    try_advisory_lock,
)
from app.models.journey import ShopperJourney
from app.models.merchant import Merchant, Subscription, SubscriptionPlan
from app.models.merchant_health import MerchantHealth
from app.models.metrics import PlatformMetricsDaily
from app.models.profile import MerchantProfile
from app.models.shopper import Shopper
from app.reference_data.plans import PlanKey
from app.schemas.knowledge import (
    KnowledgeAccessScope,
    KnowledgeStatus,
    KnowledgeType,
    KnowledgeWorkItem,
)
from app.services.analytics import refresh_aggregate_views
from app.services.knowledge import generate_knowledge_point_id
from app.services.knowledge_generator import generate_knowledge_item
from app.services.knowledge_incremental import run_incremental_knowledge_pipeline
from app.services.merchant import initialize_reference_data
from app.services.processing_state import TARGET_MERCHANT_HEALTH, TARGET_MERCHANT_PROFILE
from tests.database import TestAsyncSessionLocal, safe_truncate_test_tables, test_engine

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
    "knowledge_migration_items",
    "knowledge_migration_runs",
    "knowledge_maintenance_runs",
]


@pytest.fixture
async def session(db_session: AsyncSession):
    await safe_truncate_test_tables(db_session, _ISOLATED_TABLES)
    await refresh_aggregate_views(db_session)
    try:
        yield db_session
    finally:
        await db_session.rollback()
        await safe_truncate_test_tables(db_session, _ISOLATED_TABLES)
        await refresh_aggregate_views(db_session)


def test_milestone5_lock_generalization_and_backward_compatibility():
    assert LOCK_KNOWLEDGE_MAINTENANCE == 7_100_022
    assert LOCK_KNOWLEDGE_BOOTSTRAP == LOCK_KNOWLEDGE_MAINTENANCE


@pytest.mark.asyncio
async def test_milestone5_workflow_exclusivity_blocks_bootstrap_and_maintenance(
    test_db_initialized: bool,
):
    assert test_db_initialized is True
    async with try_advisory_lock(
        LOCK_KNOWLEDGE_MAINTENANCE,
        "test_maint_holder",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
        lock_engine=test_engine,
    ):
        with pytest.raises(AdvisoryLockError):
            async with try_advisory_lock(
                LOCK_KNOWLEDGE_BOOTSTRAP,
                "test_bootstrap_blocked",
                shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
                lock_engine=test_engine,
            ):
                pass


@pytest.mark.asyncio
async def test_milestone5_contract_identities_zero_pii_and_race_safety(session: AsyncSession):
    now = datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc)
    await initialize_reference_data(session)

    m_id = uuid.uuid4()
    secret_email = f"secret-{m_id.hex[:6]}@private-domain.example"
    session.add(
        Merchant(
            merchant_id=m_id,
            shopify_store_id=f"m5-{m_id.hex[:8]}.myshopify.com",
            merchant_name="Hardening Store",
            email=secret_email,
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
            created_at=now - timedelta(days=60),
            last_active_at=now,
        )
    )
    plan = await session.scalar(
        select(SubscriptionPlan).where(SubscriptionPlan.plan_key == PlanKey.GROWTH.value)
    )
    assert plan is not None
    session.add(
        Subscription(
            merchant_id=m_id,
            plan_id=plan.plan_id,
            status="ACTIVE",
            billing_cycle="MONTHLY",
            amount_paid=99.0,
            started_at=now - timedelta(days=60),
        )
    )
    session.add(
        MerchantProfile(
            merchant_id=m_id,
            total_shoppers=1,
            total_products=1,
            total_orders=3,
            total_revenue=300.0,
            average_order_value=100.0,
            conversion_rate=0.5,
            total_campaigns=0,
            active_campaign_count=0,
            enabled_feature_count=1,
            generated_at=now,
        )
    )
    session.add(
        MerchantHealth(
            merchant_id=m_id,
            health_score=90.0,
            health_status="HEALTHY",
            churn_risk_score=10.0,
            engagement_score=85.0,
            feature_adoption_score=75.0,
            business_performance_score=88.0,
            calculated_at=now,
        )
    )
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_PROFILE, now)
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_HEALTH, now)

    s_id = uuid.uuid4()
    session.add(
        Shopper(
            shopper_id=s_id,
            merchant_id=m_id,
            email=f"shopper-{s_id.hex[:6]}@private.example",
            first_seen_at=now - timedelta(days=5),
            last_seen_at=now - timedelta(days=2),
        )
    )
    j_id = uuid.uuid4()
    session.add(
        ShopperJourney(
            journey_id=j_id,
            shopper_id=s_id,
            merchant_id=m_id,
            entry_source="email",
            journey_status="CONVERTED",
            converted=True,
            started_at=now - timedelta(days=5),
            ended_at=now - timedelta(days=2),
            generated_at=now - timedelta(days=2),
        )
    )
    session.add(
        PlatformMetricsDaily(
            metric_date=date(2026, 5, 15),
            active_merchants=1,
            new_merchants=0,
            installed_merchants=1,
            uninstalled_merchants=0,
            new_subscriptions=0,
            subscription_upgrades=0,
            subscription_downgrades=0,
            subscription_cancellations=0,
            total_revenue=300.0,
            total_orders=3,
            active_shoppers=1,
            generated_at=now,
        )
    )
    await session.commit()

    # 1. Deterministic identity stability
    pid_j_1 = generate_knowledge_point_id(KnowledgeType.SHOPPER_JOURNEY, j_id)
    pid_j_2 = generate_knowledge_point_id(KnowledgeType.SHOPPER_JOURNEY, j_id)
    assert pid_j_1 == pid_j_2

    # 2. Authorization isolation + Zero PII + Source-watermark race preservation
    client = AsyncQdrantClient(location=":memory:")
    repo = KnowledgeRepository(client=client, collection_name=f"test_m5_{uuid.uuid4().hex[:8]}")
    emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small")
    llm = FakeLLMProvider()
    try:
        t1 = now - timedelta(hours=3)
        res_m = await generate_knowledge_item(
            KnowledgeWorkItem(
                knowledge_type=KnowledgeType.MERCHANT_SUMMARY,
                entity_id=m_id,
                merchant_id=m_id,
                is_current=True,
                as_of=now,
                source_watermark=t1,
            ),
            session_factory=TestAsyncSessionLocal,
            qdrant_repo=repo,
            llm_provider=llm,
            embedding_provider=emb,
        )
        assert res_m.status == KnowledgeStatus.SUCCESS

        # Simulate newer domain activity arriving concurrently AFTER read snapshot
        await record_domain_activity(
            session,
            "merchant",
            m_id,
            "profile",
            now - timedelta(hours=1),
        )
        await session.commit()

        async with TestAsyncSessionLocal() as chk_sess:
            kps_m = await get_knowledge_processing_state(chk_sess, res_m.point_id)
            assert kps_m is not None
            # Watermark preserved at read snapshot t1, never auto-advanced to now()-1h!
            assert kps_m.source_watermark == t1
            assert kps_m.is_current is True

        pt_m = await repo.get_knowledge_point(res_m.point_id)
        assert pt_m is not None
        assert pt_m["payload"]["access_scope"] == KnowledgeAccessScope.MERCHANT.value
        assert pt_m["payload"]["merchant_id"] == str(m_id)
        assert secret_email not in pt_m["payload"]["summary"]
        assert "secret-" not in str(pt_m["payload"])

        # Platform performance is INTERNAL and merchant_id=None and is_current=False
        res_p = await generate_knowledge_item(
            KnowledgeWorkItem(
                knowledge_type=KnowledgeType.PLATFORM_PERFORMANCE,
                entity_id=None,
                merchant_id=None,
                period_start=date(2026, 5, 1),
                period_end=date(2026, 5, 31),
                is_current=False,
                as_of=now,
            ),
            session_factory=TestAsyncSessionLocal,
            qdrant_repo=repo,
            llm_provider=llm,
            embedding_provider=emb,
        )
        assert res_p.status == KnowledgeStatus.SUCCESS
        pt_p = await repo.get_knowledge_point(res_p.point_id)
        assert pt_p is not None
        assert pt_p["payload"]["access_scope"] == KnowledgeAccessScope.INTERNAL.value
        assert pt_p["payload"]["merchant_id"] is None
        assert pt_p["payload"]["is_current"] is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_live_qdrant_isolated_alias_swap_and_verified_backup_integrity():
    """Verify real Docker Qdrant alias swap, distance mismatch check, and integrity-verified backup."""
    client = get_qdrant_client(settings)
    alias_name = f"test_u59_alias_{uuid.uuid4().hex[:8]}"
    backup_name = f"{alias_name}__backup"
    target_name = f"{alias_name}__blue"
    repo = KnowledgeRepository(client=client, settings=settings, collection_name=alias_name)

    try:
        try:
            await client.get_collections()
        except Exception as exc:
            pytest.skip(f"Live Qdrant unavailable at {settings.qdrant_host}:{settings.qdrant_port}: {exc}")

        await repo.ensure_physical_collection(alias_name, vector_size=8, distance="Cosine")
        pid = uuid.uuid4()
        vec = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
        await repo.upsert_knowledge_point(
            point_id=pid,
            vector=vec,
            payload={
                "point_id": str(pid),
                "knowledge_type": KnowledgeType.MERCHANT_SUMMARY.value,
                "entity_type": "merchant",
                "entity_id": str(uuid.uuid4()),
                "merchant_id": str(uuid.uuid4()),
                "access_scope": KnowledgeAccessScope.MERCHANT.value,
                "is_current": True,
                "as_of": datetime(2026, 6, 15, tzinfo=timezone.utc).isoformat(),
                "generated_at": datetime(2026, 6, 15, tzinfo=timezone.utc).isoformat(),
                "schema_version": 1,
                "prompt_version": "1.0",
                "embedding_model": "fake-8d",
                "summary": "Live Qdrant backup integrity test summary.",
            },
            collection_name=alias_name,
        )

        # Distance metric mismatch must raise KnowledgeRepositoryError
        with pytest.raises(KnowledgeRepositoryError, match="distance"):
            await repo.ensure_physical_collection(alias_name, vector_size=8, distance="Dot")

        # Integrity-verified copy
        verified = await repo.copy_collection_with_integrity_verification(
            source_collection=alias_name,
            backup_collection=backup_name,
        )
        assert verified["verified_points"] == 1
        assert verified["vector_size"] == 8

        # Delete physical alias_name, create target_name, bind alias -> target_name, swap back -> backup_name
        await repo.delete_collection_by_name(alias_name)
        await repo.ensure_physical_collection(target_name, vector_size=12, distance="Cosine")
        await repo.set_collection_alias(target_collection=target_name, alias_name=alias_name)
        assert await repo.get_alias_target(alias_name) == target_name

        await repo.set_collection_alias(target_collection=backup_name, alias_name=alias_name)
        assert await repo.get_alias_target(alias_name) == backup_name
        pts = await repo.retrieve_knowledge_points_batch([pid], collection_name=alias_name, with_vectors=True)
        assert str(pid) in pts
        assert len(pts[str(pid)]["vector"]) == 8
    finally:
        for col in (alias_name, backup_name, target_name):
            try:
                if await repo.is_physical_collection(col):
                    await repo.delete_collection_by_name(col)
            except Exception:
                pass
        await client.close()
