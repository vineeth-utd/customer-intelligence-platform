from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
import uuid

import pytest
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embedding import EmbeddingConfigurationError, FastEmbedProvider
from app.ai.embedding.fake import FakeEmbeddingProvider
from app.ai.llm.fake import FakeLLMProvider
from app.config.settings import Settings
from app.data_access.knowledge import get_knowledge_processing_state
from app.data_access.processing_state import mark_processing_success, record_domain_activity
from app.data_access.qdrant import KnowledgeRepository
from app.models.campaign import Campaign
from app.models.knowledge import (
    KnowledgeMaintenanceRun,
    KnowledgeMigrationItem,
    KnowledgeMigrationRun,
    KnowledgeProcessingState,
)
from app.models.merchant import Merchant, Subscription, SubscriptionPlan
from app.models.merchant_health import MerchantHealth
from app.models.metrics import PlatformMetricsDaily
from app.models.profile import MerchantProfile
from app.reference_data.plans import PlanKey
from app.schemas.knowledge import (
    KNOWLEDGE_SCHEMA_VERSION,
    KnowledgeAccessScope,
    KnowledgeQdrantPayload,
    KnowledgeStatus,
    KnowledgeType,
    KnowledgeWorkItem,
)
from app.services.analytics import refresh_aggregate_views
from app.services.knowledge import generate_knowledge_point_id, record_knowledge_failure
from app.services.knowledge_generator import generate_knowledge_item
from app.services.knowledge_incremental import (
    SystemicKnowledgeBatchError,
    run_incremental_knowledge_pipeline,
)
from app.services.knowledge_maintenance import (
    cleanup_knowledge_embedding_migration,
    cutover_knowledge_embedding_migration,
    reconcile_knowledge_corpus,
    rollback_knowledge_embedding_migration,
    run_knowledge_embedding_migration,
    run_knowledge_reindex,
)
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
        await safe_truncate_test_tables(db_session, _ISOLATED_TABLES)
        await refresh_aggregate_views(db_session)


@pytest.fixture
async def in_memory_qdrant():
    client = AsyncQdrantClient(location=":memory:")
    repo = KnowledgeRepository(
        client=client,
        collection_name=f"test_u59_{uuid.uuid4().hex[:8]}",
    )
    yield repo
    await client.close()


async def _seed_ready_merchant(
    session: AsyncSession,
    *,
    name: str,
    created_at: datetime,
    activity_at: datetime,
) -> Merchant:
    await initialize_reference_data(session)
    m_id = uuid.uuid4()
    merchant = Merchant(
        merchant_id=m_id,
        shopify_store_id=f"u59-{m_id.hex[:8]}.myshopify.com",
        merchant_name=name,
        email=f"u59-{m_id.hex[:8]}@test.com",
        country="US",
        timezone="UTC",
        store_currency="USD",
        app_install_status="installed",
        created_at=created_at,
        last_active_at=activity_at,
    )
    session.add(merchant)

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
            started_at=created_at,
        )
    )
    session.add(
        MerchantProfile(
            merchant_id=m_id,
            total_shoppers=10,
            total_products=5,
            total_orders=25,
            total_revenue=2500.0,
            average_order_value=100.0,
            conversion_rate=0.25,
            total_campaigns=1,
            active_campaign_count=1,
            enabled_feature_count=1,
            generated_at=activity_at,
        )
    )
    session.add(
        MerchantHealth(
            merchant_id=m_id,
            health_score=85.0,
            health_status="HEALTHY",
            churn_risk_score=10.0,
            engagement_score=85.0,
            feature_adoption_score=75.0,
            business_performance_score=88.0,
            calculated_at=activity_at,
        )
    )
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_PROFILE, activity_at)
    await mark_processing_success(session, "merchant", m_id, TARGET_MERCHANT_HEALTH, activity_at)
    await record_domain_activity(session, "merchant", m_id, "profile", activity_at)
    await record_domain_activity(session, "merchant", m_id, "health", activity_at)
    return merchant


def test_fastembed_provider_rejects_unknown_model_fail_fast():
    with pytest.raises(EmbeddingConfigurationError, match="Unsupported or unknown FastEmbed model"):
        FastEmbedProvider(model_name="nonexistent/invalid-embedding-model-v99")


@pytest.mark.asyncio
async def test_provenance_recorded_and_legacy_null_preserved_on_failure(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    merchant = await _seed_ready_merchant(
        session,
        name="Provenance Shop",
        created_at=now - timedelta(days=30),
        activity_at=now - timedelta(hours=1),
    )
    await session.commit()

    emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small")
    llm = FakeLLMProvider()
    work_item = KnowledgeWorkItem(
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY,
        entity_id=merchant.merchant_id,
        merchant_id=merchant.merchant_id,
        is_current=True,
        as_of=now,
        source_watermark=now - timedelta(hours=1),
    )

    result = await generate_knowledge_item(
        work_item,
        session_factory=TestAsyncSessionLocal,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
    )
    assert result.status == KnowledgeStatus.SUCCESS

    async with TestAsyncSessionLocal() as check_sess:
        kps = await get_knowledge_processing_state(check_sess, result.point_id)
        assert kps is not None
        assert kps.llm_provider == "fake"
        assert kps.llm_model == llm.model
        assert kps.prompt_version == "1.0"
        assert kps.schema_version == KNOWLEDGE_SCHEMA_VERSION
        assert kps.embedding_model == "fake-bge-small"

    pt = await in_memory_qdrant.get_knowledge_point(result.point_id)
    assert pt is not None
    assert pt["payload"]["llm_provider"] == "fake"
    assert pt["payload"]["llm_model"] == llm.model
    assert pt["payload"]["embedding_model"] == "fake-bge-small"

    # Legacy row with NULL provenance must remain NULL after a transient failure
    legacy_pid = uuid.uuid4()
    async with TestAsyncSessionLocal() as leg_sess:
        leg_sess.add(
            KnowledgeProcessingState(
                point_id=legacy_pid,
                knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
                entity_type="merchant",
                entity_id=uuid.uuid4(),
                merchant_id=merchant.merchant_id,
                is_current=True,
                status=KnowledgeStatus.SUCCESS.value,
                schema_version=1,
                prompt_version="1.0",
                llm_provider=None,
                llm_model=None,
                embedding_model="BAAI/bge-small-en-v1.5",
            )
        )
        await leg_sess.commit()

    async with TestAsyncSessionLocal() as fail_sess:
        updated_leg = await record_knowledge_failure(
            fail_sess,
            point_id=legacy_pid,
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            error_message="Transient failure",
        )
        await fail_sess.commit()
        assert updated_leg.llm_provider is None
        assert updated_leg.llm_model is None


@pytest.mark.asyncio
async def test_reindex_version_mismatch_and_checkpointed_force_resumability(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    m1 = await _seed_ready_merchant(session, name="Reindex M1", created_at=now - timedelta(days=40), activity_at=now - timedelta(hours=4))
    m2 = await _seed_ready_merchant(session, name="Reindex M2", created_at=now - timedelta(days=40), activity_at=now - timedelta(hours=3))
    m3 = await _seed_ready_merchant(session, name="Reindex M3", created_at=now - timedelta(days=40), activity_at=now - timedelta(hours=2))
    await session.commit()

    emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small")
    llm = FakeLLMProvider()
    cfg = Settings(
        embedding_provider="fake",
        embedding_model="fake-bge-small",
        embedding_dimension=384,
        llm_provider="fake",
    )

    # Initial population via incremental pipeline
    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        as_of=now - timedelta(minutes=30),
    )

    # Simulate legacy/older prompt version on M1 only
    pid1 = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id)
    async with TestAsyncSessionLocal() as edit_sess:
        kps1 = await get_knowledge_processing_state(edit_sess, pid1)
        assert kps1 is not None
        kps1.prompt_version = "0.9"
        await edit_sess.commit()

    # Dry-run version_mismatch sees only M1
    preview = await run_knowledge_reindex(
        reason="version_mismatch",
        dry_run=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        embedding_provider=emb,
        active_settings=cfg,
        evaluation_time=now,
    )
    assert preview.dry_run is True
    assert preview.candidate_count == 1
    assert preview.point_ids == [str(pid1)]

    # Apply version_mismatch upgrades M1 without touching M2/M3
    applied = await run_knowledge_reindex(
        reason="version_mismatch",
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        evaluation_time=now,
    )
    assert applied.succeeded == 1
    assert applied.corpus_complete is True

    # Forced checkpointed regeneration with bounded max_items=1
    force_part1 = await run_knowledge_reindex(
        reason="force",
        batch_size=1,
        max_batches=1,
        max_items=1,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        evaluation_time=now + timedelta(minutes=1),
    )
    assert force_part1.succeeded == 1
    assert force_part1.corpus_complete is False
    assert force_part1.remaining_eligible_count == 2
    assert force_part1.run_id is not None

    # Simulate concurrent incremental regeneration of another un-reindexed merchant BEFORE resume!
    concurrent_m = m2 if str(generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m2.merchant_id)) not in force_part1.point_ids else m3
    await record_domain_activity(
        session,
        "merchant",
        concurrent_m.merchant_id,
        "profile",
        now + timedelta(minutes=2),
    )
    await mark_processing_success(
        session,
        "merchant",
        concurrent_m.merchant_id,
        TARGET_MERCHANT_PROFILE,
        now + timedelta(minutes=2),
    )
    await mark_processing_success(
        session,
        "merchant",
        concurrent_m.merchant_id,
        TARGET_MERCHANT_HEALTH,
        now + timedelta(minutes=2),
    )
    await session.commit()
    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        as_of=now + timedelta(minutes=3),
    )

    # Resuming checkpointed run must skip concurrent_m (already newer than checkpoint) and regenerate remaining 1
    force_part2 = await run_knowledge_reindex(
        reason="force",
        resume_run_id=uuid.UUID(force_part1.run_id),
        batch_size=10,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        evaluation_time=now + timedelta(minutes=4),
    )
    assert force_part2.succeeded == 1
    assert force_part2.corpus_complete is True
    assert force_part2.remaining_eligible_count == 0


@pytest.mark.asyncio
async def test_reconciliation_classifications_safe_orphan_confirmation_and_repair(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    m_missing = await _seed_ready_merchant(session, name="Missing Pt", created_at=now - timedelta(days=20), activity_at=now - timedelta(hours=2))
    m_drift = await _seed_ready_merchant(session, name="Auth Drift Pt", created_at=now - timedelta(days=20), activity_at=now - timedelta(hours=2))
    m_failed_non_orphan = await _seed_ready_merchant(session, name="Failed State Pt", created_at=now - timedelta(days=20), activity_at=now - timedelta(hours=2))
    await session.commit()

    emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small")
    llm = FakeLLMProvider()
    cfg = Settings(
        embedding_provider="fake",
        embedding_model="fake-bge-small",
        embedding_dimension=384,
        llm_provider="fake",
    )

    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        as_of=now,
    )

    pid_missing = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_missing.merchant_id)
    pid_drift = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_drift.merchant_id)
    pid_failed = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m_failed_non_orphan.merchant_id)
    pid_orphan = uuid.uuid4()

    # 1. Missing point: delete from Qdrant while KPS=SUCCESS
    await in_memory_qdrant.delete_knowledge_points_batch([pid_missing])

    # 2. Critical auth mismatch: corrupt merchant_id in Qdrant payload
    await in_memory_qdrant.upsert_knowledge_point(
        point_id=pid_drift,
        vector=(await emb.embed_documents(["Corrupted auth"]))[0],
        payload=KnowledgeQdrantPayload(
            point_id=str(pid_drift),
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=str(m_drift.merchant_id),
            merchant_id=str(uuid.uuid4()),  # Wrong merchant!
            access_scope=KnowledgeAccessScope.MERCHANT.value,
            is_current=True,
            as_of=now.isoformat(),
            generated_at=now.isoformat(),
            schema_version=KNOWLEDGE_SCHEMA_VERSION,
            prompt_version="1.0",
            llm_provider="fake",
            llm_model=llm.model,
            embedding_model=emb.model_name,
            summary="Corrupted tenant payload.",
        ),
    )

    # 3. Recoverable inconsistency: Qdrant exists & valid, KPS=FAILED (MUST NOT be treated as orphan!)
    async with TestAsyncSessionLocal() as edit_sess:
        kps_failed = await get_knowledge_processing_state(edit_sess, pid_failed)
        assert kps_failed is not None
        kps_failed.status = KnowledgeStatus.FAILED.value
        kps_failed.last_error = "transient glitch"
        await edit_sess.commit()

    # 4. Genuine orphan: non-existent entity in Qdrant + KPS row (merchant_id=None satisfies FK cleanly)
    async with TestAsyncSessionLocal() as orph_sess:
        orph_sess.add(
            KnowledgeProcessingState(
                point_id=pid_orphan,
                knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
                entity_type="merchant",
                entity_id=uuid.uuid4(),
                merchant_id=None,
                is_current=True,
                status=KnowledgeStatus.SUCCESS.value,
                schema_version=1,
                prompt_version="1.0",
                embedding_model=emb.model_name,
            )
        )
        await orph_sess.commit()
    await in_memory_qdrant.upsert_knowledge_point(
        point_id=pid_orphan,
        vector=(await emb.embed_documents(["Orphan"]))[0],
        payload=KnowledgeQdrantPayload(
            point_id=str(pid_orphan),
            knowledge_type=KnowledgeType.MERCHANT_SUMMARY.value,
            entity_type="merchant",
            entity_id=str(uuid.uuid4()),
            merchant_id=str(uuid.uuid4()),
            access_scope=KnowledgeAccessScope.MERCHANT.value,
            is_current=True,
            as_of=now.isoformat(),
            generated_at=now.isoformat(),
            schema_version=KNOWLEDGE_SCHEMA_VERSION,
            prompt_version="1.0",
            llm_provider="fake",
            llm_model=llm.model,
            embedding_model=emb.model_name,
            summary="Orphan summary",
        ),
    )

    dry_summary = await reconcile_knowledge_corpus(
        dry_run=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        embedding_provider=emb,
        active_settings=cfg,
        evaluation_time=now,
    )
    assert str(pid_missing) in dry_summary.missing_point_ids
    assert str(pid_drift) in dry_summary.critical_auth_mismatch_ids
    assert str(pid_failed) in dry_summary.recoverable_state_inconsistency_ids
    assert str(pid_failed) not in dry_summary.genuine_orphan_ids
    assert str(pid_orphan) in dry_summary.genuine_orphan_ids
    assert dry_summary.deleted_orphan_count == 0

    # Safety: refusing orphan deletion without confirm_delete_orphans=True
    with pytest.raises(ValueError, match="confirm_delete_orphans=True"):
        await reconcile_knowledge_corpus(
            delete_orphans=True,
            confirm_delete_orphans=False,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg,
        )

    # Full apply repair + orphan deletion
    repaired = await reconcile_knowledge_corpus(
        repair_missing=True,
        repair_drift=True,
        delete_orphans=True,
        confirm_delete_orphans=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=emb,
        active_settings=cfg,
        evaluation_time=now,
    )
    assert repaired.repaired_count == 3
    assert repaired.deleted_orphan_count == 1
    assert await in_memory_qdrant.get_knowledge_point(pid_orphan) is None
    fixed_drift_pt = await in_memory_qdrant.get_knowledge_point(pid_drift)
    assert fixed_drift_pt is not None
    assert fixed_drift_pt["payload"]["merchant_id"] == str(m_drift.merchant_id)

    async with TestAsyncSessionLocal() as check_sess:
        kps_orph_after = await get_knowledge_processing_state(check_sess, pid_orphan)
        assert kps_orph_after is not None  # Audit history preserved!
        assert kps_orph_after.last_error == "ORPHAN_RECONCILED_DELETED"
        kps_rec_after = await get_knowledge_processing_state(check_sess, pid_failed)
        assert kps_rec_after is not None and kps_rec_after.status == KnowledgeStatus.SUCCESS.value


@pytest.mark.asyncio
async def test_blue_green_migration_reembed_interrupted_cutover_rollback_and_cleanup(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    """End-to-end blue-green embedding migration lifecycle using isolated in-memory Qdrant + test PG."""
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    m1 = await _seed_ready_merchant(session, name="Mig M1", created_at=now - timedelta(days=30), activity_at=now - timedelta(hours=3))
    m2 = await _seed_ready_merchant(session, name="Mig M2", created_at=now - timedelta(days=30), activity_at=now - timedelta(hours=2))
    await session.commit()

    src_emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small")
    llm = FakeLLMProvider()
    cfg_src = Settings(
        embedding_provider="fake",
        embedding_model="fake-bge-small",
        embedding_dimension=384,
        llm_provider="fake",
    )

    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=src_emb,
        active_settings=cfg_src,
        as_of=now - timedelta(minutes=10),
    )

    # Set M1 provenance to NULL (legacy) to prove reembed preserves legacy unknown provenance
    pid1 = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id)
    pid2 = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m2.merchant_id)
    src_pt1 = await in_memory_qdrant.get_knowledge_point(pid1)
    assert src_pt1 is not None
    await in_memory_qdrant.upsert_knowledge_point(
        point_id=pid1,
        vector=(await src_emb.embed_documents([src_pt1["payload"]["summary"]]))[0],
        payload=KnowledgeQdrantPayload.model_validate(
            {**src_pt1["payload"], "llm_provider": None, "llm_model": None}
        ),
    )
    async with TestAsyncSessionLocal() as leg_sess:
        k1 = await get_knowledge_processing_state(leg_sess, pid1)
        assert k1 is not None
        k1.llm_provider = None
        k1.llm_model = None
        await leg_sess.commit()

    # Step 1: Migrate to different dimension (128) using reembed_only=True & NO LLM initialization
    tgt_emb = FakeEmbeddingProvider(dimension=128, model_name="fake-bge-compact-128")
    mig_preview = await run_knowledge_embedding_migration(
        target_embedding_model="fake-bge-compact-128",
        target_embedding_dimension=128,
        reembed_only=True,
        dry_run=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        embedding_provider=tgt_emb,
        active_settings=cfg_src,
    )
    assert mig_preview.dry_run is True
    assert mig_preview.total_items == 2

    mig_apply = await run_knowledge_embedding_migration(
        target_embedding_model="fake-bge-compact-128",
        target_embedding_dimension=128,
        reembed_only=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=None,  # Proves reembed_only does not require/call LLM
        embedding_provider=tgt_emb,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert mig_apply.status == "READY_FOR_CUTOVER"
    assert mig_apply.reembedded_in_run == 2
    assert mig_apply.regenerated_in_run == 0
    mig_id = uuid.UUID(mig_apply.migration_id)  # type: ignore[arg-type]

    # Active KPS still reflects old embedding model until explicit cutover!
    async with TestAsyncSessionLocal() as pre_cut_sess:
        k1_pre = await get_knowledge_processing_state(pre_cut_sess, pid1)
        assert k1_pre is not None and k1_pre.embedding_model == "fake-bge-small"

    # Legacy physical collection adoption refuses without confirm_destructive=True
    with pytest.raises(ValueError, match="confirm_destructive=True"):
        await cutover_knowledge_embedding_migration(
            migration_id=mig_id,
            confirm_destructive=False,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg_src,
        )

    # Simulate interrupted cutover recovery (CUTTING_OVER_LEDGER after Qdrant alias swap)
    # First perform explicit cutover with confirm_destructive=True
    cut_res = await cutover_knowledge_embedding_migration(
        migration_id=mig_id,
        confirm_destructive=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert cut_res.status == "CUTOVER_COMPLETE"
    assert cut_res.backup_verified_points == 2
    assert await in_memory_qdrant.get_alias_target(in_memory_qdrant.collection_name) == mig_apply.target_collection

    # Verify M1 legacy NULL provenance remained NULL while M2 kept original provenance fields across re-embed
    tgt_repo_verify = KnowledgeRepository(
        client=in_memory_qdrant.client,
        settings=cfg_src,
        collection_name=mig_apply.target_collection,
    )
    src_pt2_ref = await in_memory_qdrant.get_knowledge_point(
        pid2,
        collection_name=cut_res.previous_collection_backup,
    )
    tgt_pt2 = await tgt_repo_verify.get_knowledge_point(pid2)
    assert src_pt2_ref is not None and tgt_pt2 is not None
    assert tgt_pt2["payload"]["as_of"] == src_pt2_ref["payload"]["as_of"]
    assert tgt_pt2["payload"]["generated_at"] == src_pt2_ref["payload"]["generated_at"]
    assert tgt_pt2["payload"]["prompt_version"] == src_pt2_ref["payload"]["prompt_version"]
    assert tgt_pt2["payload"]["schema_version"] == src_pt2_ref["payload"]["schema_version"]
    assert tgt_pt2["payload"]["llm_provider"] == src_pt2_ref["payload"]["llm_provider"]
    assert tgt_pt2["payload"]["llm_model"] == src_pt2_ref["payload"]["llm_model"]
    assert tgt_pt2["payload"]["embedding_model"] == "fake-bge-compact-128"

    async with TestAsyncSessionLocal() as post_cut_sess:
        k1_post = await get_knowledge_processing_state(post_cut_sess, pid1)
        k2_post = await get_knowledge_processing_state(post_cut_sess, pid2)
        assert k1_post is not None
        assert k1_post.embedding_model == "fake-bge-compact-128"
        assert k1_post.llm_provider is None
        assert k2_post is not None
        assert k2_post.llm_provider == "fake"

    # Verify mismatched embedding settings are blocked after cutover
    with pytest.raises(SystemicKnowledgeBatchError, match="conflicts with cutover target"):
        await run_incremental_knowledge_pipeline(
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            llm_provider=llm,
            embedding_provider=src_emb,
            active_settings=cfg_src,
            as_of=now + timedelta(minutes=1),
        )

    # Simulate interrupted CUTTING_OVER_LEDGER state -> blocks incremental, resumes cleanly
    async with TestAsyncSessionLocal() as sim_sess:
        mr = await sim_sess.get(KnowledgeMigrationRun, mig_id)
        assert mr is not None
        mr.status = "CUTTING_OVER_LEDGER"
        await sim_sess.commit()

    with pytest.raises(SystemicKnowledgeBatchError, match="unresolved state"):
        await run_incremental_knowledge_pipeline(
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            llm_provider=llm,
            embedding_provider=tgt_emb,
            active_settings=cfg_src.model_copy(update={"embedding_model": "fake-bge-compact-128", "embedding_dimension": 128}),
            as_of=now + timedelta(minutes=2),
        )

    resumed_cut = await cutover_knowledge_embedding_migration(
        migration_id=mig_id,
        confirm_destructive=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert resumed_cut.status == "CUTOVER_COMPLETE"

    # Simulate post-cutover knowledge write -> rollback must refuse unless allow_post_cutover_loss=True
    cfg_tgt = Settings(
        embedding_provider="fake",
        embedding_model="fake-bge-compact-128",
        embedding_dimension=128,
        llm_provider="fake",
    )
    await record_domain_activity(
        session,
        "merchant",
        m2.merchant_id,
        "profile",
        now + timedelta(minutes=5),
    )
    await mark_processing_success(
        session,
        "merchant",
        m2.merchant_id,
        TARGET_MERCHANT_PROFILE,
        now + timedelta(minutes=5),
    )
    await mark_processing_success(
        session,
        "merchant",
        m2.merchant_id,
        TARGET_MERCHANT_HEALTH,
        now + timedelta(minutes=5),
    )
    await session.commit()
    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=tgt_emb,
        active_settings=cfg_tgt,
        as_of=now + timedelta(minutes=6),
    )

    with pytest.raises(ValueError, match="allow_post_cutover_loss=True"):
        await rollback_knowledge_embedding_migration(
            migration_id=mig_id,
            allow_post_cutover_loss=False,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg_tgt,
        )

    rb_res = await rollback_knowledge_embedding_migration(
        migration_id=mig_id,
        allow_post_cutover_loss=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        active_settings=cfg_tgt,
    )
    assert rb_res.status == "ROLLED_BACK"
    assert await in_memory_qdrant.get_alias_target(in_memory_qdrant.collection_name) == cut_res.previous_collection_backup

    async with TestAsyncSessionLocal() as rb_sess:
        k2_rb = await get_knowledge_processing_state(rb_sess, pid2)
        assert k2_rb is not None and k2_rb.embedding_model == "fake-bge-small"

    # Cleanup requires explicit confirm_delete_previous=True
    with pytest.raises(ValueError, match="confirm_delete_previous=True"):
        await cleanup_knowledge_embedding_migration(
            migration_id=mig_id,
            confirm_delete_previous=False,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg_src,
        )

    cleaned = await cleanup_knowledge_embedding_migration(
        migration_id=mig_id,
        confirm_delete_previous=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        active_settings=cfg_src,
    )
    assert cleaned.status == "CLEANED_UP"
    assert not await in_memory_qdrant.is_physical_collection(mig_apply.target_collection)


@pytest.mark.asyncio
async def test_migration_same_dim_incompatible_model_stale_fallback_and_qdrant_cutover_resume(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    m1 = await _seed_ready_merchant(session, name="SameDim M1", created_at=now - timedelta(days=30), activity_at=now - timedelta(hours=3))
    await session.commit()

    src_emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small-v1")
    llm = FakeLLMProvider()
    cfg_src = Settings(
        embedding_provider="fake",
        embedding_model="fake-bge-small-v1",
        embedding_dimension=384,
        llm_provider="fake",
    )
    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=src_emb,
        active_settings=cfg_src,
        as_of=now - timedelta(minutes=10),
    )

    # Make source stale via newer domain activity + ready prerequisites
    await record_domain_activity(session, "merchant", m1.merchant_id, "profile", now - timedelta(minutes=1))
    await mark_processing_success(session, "merchant", m1.merchant_id, TARGET_MERCHANT_PROFILE, now - timedelta(minutes=1))
    await mark_processing_success(session, "merchant", m1.merchant_id, TARGET_MERCHANT_HEALTH, now - timedelta(minutes=1))
    await session.commit()

    # Incompatible same-dimension model (384 -> 384 different model)
    tgt_emb = FakeEmbeddingProvider(dimension=384, model_name="fake-e5-small-384")
    reembed_reject = await run_knowledge_embedding_migration(
        target_embedding_model="fake-e5-small-384",
        target_embedding_dimension=384,
        reembed_only=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        embedding_provider=tgt_emb,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert reembed_reject.status == "BACKFILLING"
    assert reembed_reject.failed_count == 1
    mig_id = uuid.UUID(reembed_reject.migration_id)  # type: ignore[arg-type]

    # Resume with reembed_only=False falls back to full regeneration using LLM
    resumed = await run_knowledge_embedding_migration(
        migration_id=mig_id,
        reembed_only=False,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=tgt_emb,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert resumed.status == "READY_FOR_CUTOVER"
    assert resumed.regenerated_in_run == 1
    assert resumed.reembedded_in_run == 0

    # Simulate genuine interrupted CUTTING_OVER_QDRANT *after* alias swap & physical delete,
    # before KPS was updated and before status reached CUTTING_OVER_LEDGER
    await in_memory_qdrant.copy_collection_with_integrity_verification(
        source_collection=in_memory_qdrant.collection_name,
        backup_collection=f"{in_memory_qdrant.collection_name}__backup_{mig_id.hex[:8]}",
    )
    await in_memory_qdrant.delete_collection_by_name(in_memory_qdrant.collection_name)
    await in_memory_qdrant.set_collection_alias(
        target_collection=resumed.target_collection,
        alias_name=in_memory_qdrant.collection_name,
    )
    async with TestAsyncSessionLocal() as sim_sess:
        mr = await sim_sess.get(KnowledgeMigrationRun, mig_id)
        assert mr is not None
        mr.status = "CUTTING_OVER_QDRANT"
        mr.cutover_started_at = now
        mr.previous_collection_backup = f"{mr.source_collection}__backup_{mr.migration_id.hex[:8]}"
        await sim_sess.commit()

    cut_done = await cutover_knowledge_embedding_migration(
        migration_id=mig_id,
        confirm_destructive=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert cut_done.status == "CUTOVER_COMPLETE"
    assert await in_memory_qdrant.get_alias_target(in_memory_qdrant.collection_name) == resumed.target_collection
    async with TestAsyncSessionLocal() as post_sess:
        k_done = await get_knowledge_processing_state(
            post_sess,
            generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id),
        )
        assert k_done is not None and k_done.embedding_model == "fake-e5-small-384"

    # Also simulate interrupted CUTTING_OVER_LEDGER with KPS still holding pre-cutover model
    async with TestAsyncSessionLocal() as sim_ledger_sess:
        mr2 = await sim_ledger_sess.get(KnowledgeMigrationRun, mig_id)
        assert mr2 is not None
        mr2.status = "CUTTING_OVER_LEDGER"
        k_stale_ledger = await get_knowledge_processing_state(
            sim_ledger_sess,
            generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id),
        )
        assert k_stale_ledger is not None
        k_stale_ledger.embedding_model = "fake-bge-small-v1"
        await sim_ledger_sess.commit()

    resumed_ledger = await cutover_knowledge_embedding_migration(
        migration_id=mig_id,
        confirm_destructive=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert resumed_ledger.status == "CUTOVER_COMPLETE"
    async with TestAsyncSessionLocal() as post_ledger_sess:
        k_done2 = await get_knowledge_processing_state(
            post_ledger_sess,
            generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id),
        )
        assert k_done2 is not None and k_done2.embedding_model == "fake-e5-small-384"


@pytest.mark.asyncio
async def test_legacy_unmigrated_physical_collection_blocks_incompatible_same_dim_writes(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    """Ensure legacy physical collections without prior migrations reject same-dimension model changes."""
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    m1 = await _seed_ready_merchant(session, name="Legacy Phys M1", created_at=now - timedelta(days=30), activity_at=now - timedelta(hours=2))
    await session.commit()

    legacy_emb = FakeEmbeddingProvider(dimension=384, model_name="BAAI/bge-small-en-v1.5")
    llm = FakeLLMProvider()
    cfg_legacy = Settings(
        embedding_provider="fake",
        embedding_model="BAAI/bge-small-en-v1.5",
        embedding_dimension=384,
        llm_provider="fake",
    )
    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=legacy_emb,
        active_settings=cfg_legacy,
        as_of=now - timedelta(minutes=5),
    )

    same_dim_other_emb = FakeEmbeddingProvider(dimension=384, model_name="sentence-transformers/all-MiniLM-L6-v2")
    cfg_other = Settings(
        embedding_provider="fake",
        embedding_model="sentence-transformers/all-MiniLM-L6-v2",
        embedding_dimension=384,
        llm_provider="fake",
    )

    # Case A: Blocked via KPS.embedding_model mismatch (no migration ever run)
    with pytest.raises(SystemicKnowledgeBatchError, match="incompatible with existing corpus model"):
        await run_incremental_knowledge_pipeline(
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            llm_provider=llm,
            embedding_provider=same_dim_other_emb,
            active_settings=cfg_other,
            as_of=now,
        )

    # Case B: Even when KPS.embedding_model is NULL (pre-tracking legacy rows) and the incompatible
    # point lies past page 1 (> 100 points deep), the one-time bounded paginated audit scans all pages,
    # persists an authoritative KnowledgeMaintenanceRun record, and subsequent checks reuse it without rescanning.
    pid1 = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id)
    async with TestAsyncSessionLocal() as null_sess:
        kps1 = await get_knowledge_processing_state(null_sess, pid1)
        assert kps1 is not None
        kps1.embedding_model = None
        await null_sess.commit()

    pt1_existing = await in_memory_qdrant.get_knowledge_point(pid1)
    assert pt1_existing is not None
    base_pl = dict(pt1_existing["payload"])
    base_vec = list(pt1_existing["vector"])
    extra_points = []
    for idx in range(119):
        epid = uuid.uuid4()
        model_val = (
            "sentence-transformers/all-MiniLM-L6-v2"
            if idx == 118
            else "BAAI/bge-small-en-v1.5"
        )
        extra_points.append(
            (
                epid,
                base_vec,
                {**base_pl, "point_id": str(epid), "embedding_model": model_val},
            )
        )
    await in_memory_qdrant.upsert_knowledge_points_batch(extra_points)
    assert await in_memory_qdrant.count_knowledge_points() == 120

    # Check against BAAI/bge-small-en-v1.5: page 2 contains all-MiniLM-L6-v2 -> must reject!
    with patch.object(
        in_memory_qdrant,
        "scroll_knowledge_points",
        wraps=in_memory_qdrant.scroll_knowledge_points,
    ) as scroll_spy:
        with pytest.raises(SystemicKnowledgeBatchError, match="incompatible with Qdrant collection"):
            await run_incremental_knowledge_pipeline(
                session_factory=TestAsyncSessionLocal,
                lock_engine=test_engine,
                qdrant_repo=in_memory_qdrant,
                llm_provider=llm,
                embedding_provider=legacy_emb,
                active_settings=cfg_legacy,
                as_of=now,
            )
        # Bounded pagination (limit=100) scanned all 120 points in 2 pages
        assert scroll_spy.await_count == 2

    # Persisted authoritative audit row exists in PostgreSQL
    async with TestAsyncSessionLocal() as audit_chk_sess:
        audits = list(
            (
                await audit_chk_sess.scalars(
                    select(KnowledgeMaintenanceRun).where(
                        KnowledgeMaintenanceRun.operation == "legacy_embedding_audit",
                        KnowledgeMaintenanceRun.reason == in_memory_qdrant.collection_name,
                    )
                )
            ).all()
        )
        assert len(audits) == 1
        assert audits[0].scope_json["scanned_points"] == 120
        assert "sentence-transformers/all-MiniLM-L6-v2" in audits[0].scope_json["observed_models"]
        assert "BAAI/bge-small-en-v1.5" in audits[0].scope_json["observed_models"]

    # Subsequent compatibility check reuses persisted audit without re-scanning Qdrant
    with patch.object(
        in_memory_qdrant,
        "scroll_knowledge_points",
        wraps=in_memory_qdrant.scroll_knowledge_points,
    ) as scroll_spy_cached:
        with pytest.raises(SystemicKnowledgeBatchError, match="incompatible with Qdrant collection"):
            await run_incremental_knowledge_pipeline(
                session_factory=TestAsyncSessionLocal,
                lock_engine=test_engine,
                qdrant_repo=in_memory_qdrant,
                llm_provider=llm,
                embedding_provider=same_dim_other_emb,
                active_settings=cfg_other,
                as_of=now,
            )
        assert scroll_spy_cached.await_count == 0


@pytest.mark.asyncio
async def test_cutover_rejects_identity_metadata_and_stale_source_despite_equal_count(
    session: AsyncSession,
    in_memory_qdrant: KnowledgeRepository,
):
    """Prove cutover checks point identities, metadata/auth, and source freshness rather than point counts."""
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    m1 = await _seed_ready_merchant(session, name="CutVal M1", created_at=now - timedelta(days=30), activity_at=now - timedelta(hours=3))
    await session.commit()

    src_emb = FakeEmbeddingProvider(dimension=384, model_name="fake-bge-small")
    tgt_emb = FakeEmbeddingProvider(dimension=128, model_name="fake-bge-128")
    llm = FakeLLMProvider()
    cfg_src = Settings(
        embedding_provider="fake",
        embedding_model="fake-bge-small",
        embedding_dimension=384,
        llm_provider="fake",
    )
    await run_incremental_knowledge_pipeline(
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        llm_provider=llm,
        embedding_provider=src_emb,
        active_settings=cfg_src,
        as_of=now - timedelta(minutes=10),
    )

    mig = await run_knowledge_embedding_migration(
        target_embedding_model="fake-bge-128",
        target_embedding_dimension=128,
        reembed_only=True,
        dry_run=False,
        apply=True,
        session_factory=TestAsyncSessionLocal,
        lock_engine=test_engine,
        qdrant_repo=in_memory_qdrant,
        embedding_provider=tgt_emb,
        active_settings=cfg_src,
        evaluation_time=now,
    )
    assert mig.status == "READY_FOR_CUTOVER"
    mig_id = uuid.UUID(mig.migration_id)  # type: ignore[arg-type]

    pid1 = generate_knowledge_point_id(KnowledgeType.MERCHANT_SUMMARY, m1.merchant_id)
    tgt_pt = await in_memory_qdrant.get_knowledge_point(pid1, collection_name=mig.target_collection)
    assert tgt_pt is not None
    orig_payload = dict(tgt_pt["payload"])
    orig_vec = list(tgt_pt["vector"])

    # 1. Replace target point with a different UUID -> total count is still 1, must fail identity completeness!
    fake_pid = uuid.uuid4()
    await in_memory_qdrant.delete_knowledge_points_batch([pid1], collection_name=mig.target_collection)
    await in_memory_qdrant.upsert_knowledge_point(
        point_id=fake_pid,
        vector=orig_vec,
        payload={**orig_payload, "point_id": str(fake_pid)},
        collection_name=mig.target_collection,
    )
    assert await in_memory_qdrant.count_knowledge_points(mig.target_collection) == 1
    with pytest.raises(ValueError, match="missing in target"):
        await cutover_knowledge_embedding_migration(
            migration_id=mig_id,
            confirm_destructive=True,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg_src,
            evaluation_time=now,
        )

    # 2. Restore pid1 (removing fake_pid) but corrupt merchant_id/metadata -> count is 1, must fail metadata check!
    await in_memory_qdrant.delete_knowledge_points_batch([fake_pid], collection_name=mig.target_collection)
    await in_memory_qdrant.upsert_knowledge_point(
        point_id=pid1,
        vector=orig_vec,
        payload={**orig_payload, "merchant_id": str(uuid.uuid4())},
        collection_name=mig.target_collection,
    )
    with pytest.raises(ValueError, match="auth/metadata mismatch"):
        await cutover_knowledge_embedding_migration(
            migration_id=mig_id,
            confirm_destructive=True,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg_src,
            evaluation_time=now,
        )

    # 3. Restore valid payload, then trigger newer domain activity -> must reject stale source!
    await in_memory_qdrant.upsert_knowledge_point(
        point_id=pid1,
        vector=orig_vec,
        payload=orig_payload,
        collection_name=mig.target_collection,
    )
    await record_domain_activity(session, "merchant", m1.merchant_id, "profile", now + timedelta(minutes=1))
    await mark_processing_success(session, "merchant", m1.merchant_id, TARGET_MERCHANT_PROFILE, now + timedelta(minutes=1))
    await mark_processing_success(session, "merchant", m1.merchant_id, TARGET_MERCHANT_HEALTH, now + timedelta(minutes=1))
    await session.commit()

    with pytest.raises(ValueError, match="source-stale"):
        await cutover_knowledge_embedding_migration(
            migration_id=mig_id,
            confirm_destructive=True,
            dry_run=False,
            apply=True,
            session_factory=TestAsyncSessionLocal,
            lock_engine=test_engine,
            qdrant_repo=in_memory_qdrant,
            active_settings=cfg_src,
            evaluation_time=now + timedelta(minutes=2),
        )

