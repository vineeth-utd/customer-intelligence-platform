import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.data_access.journey import get_qualifying_events_for_shopper as real_get_events
from app.data_access.processing_state import (
    mark_processing_success,
    record_domain_activity,
    upsert_processing_state,
)
from app.data_access.shopper import upsert_shopper
from app.db.locks import (
    LOCK_TARGET_MERCHANT_HEALTH,
    LOCK_TARGET_MERCHANT_JOURNEY,
    LOCK_TARGET_MERCHANT_PROFILE,
    LOCK_TARGET_SEGMENT_MEMBERSHIP,
    LOCK_TARGET_SHOPPER_JOURNEY,
    LOCK_TARGET_SHOPPER_PROFILE,
    AdvisoryLockError,
    try_advisory_lock,
)
from app.models.event import MerchantEvent, ShopperEvent
from app.models.journey import MerchantJourney, ShopperJourney, ShopperJourneyEvent
from app.models.merchant import Merchant
from app.models.merchant_health import MerchantHealth
from app.models.order import Order
from app.models.processing_state import EntityDomainActivity, EntityProcessingState
from app.models.profile import MerchantProfile, ShopperProfile
from app.models.segmentation import ShopperSegmentMember
from app.services.incremental import INCREMENTAL_TARGET_REGISTRY, run_incremental_target
from app.services.journey import (
    generate_shopper_journey_event_id,
    generate_shopper_journey_id,
)
from app.services.processing_state import (
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_JOURNEY,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
    get_eligible_entities_for_target,
)
from app.services.segment import initialize_merchant_segments


@pytest.mark.asyncio
async def test_run_incremental_target_validates_inputs():
    with pytest.raises(ValueError, match="Unsupported incremental target"):
        await run_incremental_target("invalid_target")

    with pytest.raises(ValueError, match="batch_size must be positive"):
        await run_incremental_target(TARGET_SHOPPER_PROFILE, batch_size=0)


@pytest.mark.asyncio
async def test_journey_targets_propagate_job_level_exceptions():
    with patch("app.services.incremental.process_incremental_target", new_callable=AsyncMock) as mock_process:
        mock_process.side_effect = AdvisoryLockError("lock busy")
        with pytest.raises(AdvisoryLockError, match="lock busy"):
            await run_incremental_target(TARGET_SHOPPER_JOURNEY, batch_size=100)

    with patch("app.services.incremental.process_incremental_target", new_callable=AsyncMock) as mock_process:
        mock_process.side_effect = RuntimeError("db offline")
        with pytest.raises(RuntimeError, match="db offline"):
            await run_incremental_target(TARGET_MERCHANT_JOURNEY, batch_size=100)


@pytest.mark.asyncio
async def test_per_target_advisory_locks_allow_parallel_siblings_and_block_same_target(
    test_session_factory,
    test_engine_fixture,
):
    # All four targets running concurrently via run_incremental_target must not
    # contend with each other on shared LOCK_HISTORICAL_BOOTSTRAP guards.
    await asyncio.gather(
        run_incremental_target(TARGET_SHOPPER_PROFILE, session_factory=test_session_factory, lock_engine=test_engine_fixture),
        run_incremental_target(TARGET_SHOPPER_JOURNEY, session_factory=test_session_factory, lock_engine=test_engine_fixture),
        run_incremental_target(TARGET_MERCHANT_PROFILE, session_factory=test_session_factory, lock_engine=test_engine_fixture),
        run_incremental_target(TARGET_MERCHANT_JOURNEY, session_factory=test_session_factory, lock_engine=test_engine_fixture),
    )

    # Overlapping run of the same target fails fast
    async with try_advisory_lock(
        LOCK_TARGET_SHOPPER_PROFILE,
        "incremental_shopper_profile",
        lock_engine=test_engine_fixture,
    ):
        with pytest.raises(AdvisoryLockError, match="already in progress"):
            await run_incremental_target(TARGET_SHOPPER_PROFILE, lock_engine=test_engine_fixture)


@pytest.mark.asyncio
async def test_af4_incremental_targets_preserve_watermarks_skips_and_stable_journey_ids(
    db_session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
):
    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()
    order_id = uuid.uuid4()
    session_id = uuid.uuid4()
    t1 = datetime.now(timezone.utc) - timedelta(days=2)
    t2 = datetime.now(timezone.utc) - timedelta(days=1)

    await db_session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="AF4 Incremental Store",
            email=f"af4-{merchant_id}@example.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    await upsert_shopper(db_session, merchant_id, shopper_id, t1)
    await db_session.execute(
        pg_insert(Order).values(
            order_id=order_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            order_status="completed",
            total_amount=Decimal("80.00"),
            currency="USD",
            placed_at=t2,
            completed_at=t2,
        )
    )
    db_session.add(
        MerchantEvent(
            event_id=uuid.uuid4(),
            merchant_id=merchant_id,
            event_type="APP_INSTALLED",
            event_version=1,
            event_timestamp=t1,
            source="shopify",
            payload={},
        )
    )
    db_session.add_all([
        ShopperEvent(
            event_id=uuid.uuid4(),
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            session_id=session_id,
            event_type="PRODUCT_VIEWED",
            event_version=1,
            event_timestamp=t1,
            source="web",
            payload={},
        ),
        ShopperEvent(
            event_id=uuid.uuid4(),
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            session_id=session_id,
            event_type="PURCHASE_COMPLETED",
            event_version=1,
            event_timestamp=t2,
            source="web",
            payload={"order_id": str(order_id)},
        ),
    ])
    await record_domain_activity(db_session, "merchant", merchant_id, "merchant", t1)
    await record_domain_activity(db_session, "shopper", shopper_id, "shopper", t2)
    await record_domain_activity(db_session, "shopper", shopper_id, "order", t2)
    await record_domain_activity(db_session, "merchant", merchant_id, "order", t2)
    await db_session.commit()

    targets = (
        TARGET_SHOPPER_PROFILE,
        TARGET_SHOPPER_JOURNEY,
        TARGET_MERCHANT_PROFILE,
        TARGET_MERCHANT_JOURNEY,
    )
    for target in targets:
        await run_incremental_target(
            target,
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
        )

    sp = (
        await db_session.execute(select(ShopperProfile).where(ShopperProfile.shopper_id == shopper_id))
    ).scalar_one()
    mp = (
        await db_session.execute(select(MerchantProfile).where(MerchantProfile.merchant_id == merchant_id))
    ).scalar_one()
    sj_list = (
        await db_session.execute(select(ShopperJourney).where(ShopperJourney.shopper_id == shopper_id))
    ).scalars().all()
    mj_list = (
        await db_session.execute(select(MerchantJourney).where(MerchantJourney.merchant_id == merchant_id))
    ).scalars().all()

    assert sp.total_orders == 1
    assert mp.total_orders == 1
    assert len(sj_list) == 1
    assert sj_list[0].journey_status == "CONVERTED"
    first_journey_id = sj_list[0].journey_id
    assert len(mj_list) == 1
    assert mj_list[0].journey_status == "OPEN"

    # Capture watermarks after first run
    states_before = {
        s.target_type: s.last_generated_at
        for s in (
            await db_session.execute(
                select(EntityProcessingState).where(
                    EntityProcessingState.entity_id.in_([merchant_id, shopper_id])
                )
            )
        ).scalars().all()
    }
    assert set(targets).issubset(states_before.keys())

    # Second run with no new activity skips unchanged entities (watermarks stay identical)
    for target in targets:
        await run_incremental_target(
            target,
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
        )

    states_after = {
        s.target_type: s.last_generated_at
        for s in (
            await db_session.execute(
                select(EntityProcessingState).where(
                    EntityProcessingState.entity_id.in_([merchant_id, shopper_id])
                ).execution_options(populate_existing=True)
            )
        ).scalars().all()
    }
    for target in targets:
        assert states_after[target] == states_before[target]

    # Force a shopper_journey regeneration via new activity and verify stable UUIDv5 journey_id persists
    t3 = datetime.now(timezone.utc) + timedelta(seconds=5)
    await record_domain_activity(db_session, "shopper", shopper_id, "shopper", t3)
    await db_session.commit()

    await run_incremental_target(
        TARGET_SHOPPER_JOURNEY,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )
    sj_after = (
        await db_session.execute(
            select(ShopperJourney)
            .where(ShopperJourney.shopper_id == shopper_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(sj_after) == 1
    assert sj_after[0].journey_id == first_journey_id
    assert len(INCREMENTAL_TARGET_REGISTRY) == 6


@pytest.mark.asyncio
async def test_downstream_targets_block_missing_failed_and_stale_prerequisites_and_recover(
    db_session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
):
    merchant_ready = uuid.uuid4()
    merchant_blocked = uuid.uuid4()
    shopper_ready = uuid.uuid4()
    shopper_failed = uuid.uuid4()
    shopper_stale = uuid.uuid4()
    shopper_missing = uuid.uuid4()
    t0 = datetime.now(timezone.utc) - timedelta(hours=2)
    t1 = t0 + timedelta(minutes=10)
    t2 = t1 + timedelta(minutes=10)

    for m_id, name in ((merchant_ready, "Ready Store"), (merchant_blocked, "Blocked Store")):
        await db_session.execute(
            pg_insert(Merchant).values(
                merchant_id=m_id,
                shopify_store_id=f"store-{m_id}",
                merchant_name=name,
                email=f"m-{m_id}@example.com",
                country="US",
                timezone="UTC",
                store_currency="USD",
                app_install_status="installed",
            )
        )
        await initialize_merchant_segments(db_session, m_id)

    for s_id in (shopper_ready, shopper_failed, shopper_stale, shopper_missing):
        await upsert_shopper(db_session, merchant_ready, s_id, t0)
        await record_domain_activity(db_session, "shopper", s_id, "shopper", t0)

    # Ready shopper: profile & journey succeeded (even with zero derived journey rows)
    db_session.add(
        ShopperEvent(
            event_id=uuid.uuid4(),
            shopper_id=shopper_ready,
            merchant_id=merchant_ready,
            session_id=uuid.uuid4(),
            event_type="SESSION_STARTED",
            event_version=1,
            event_timestamp=t0,
            source="web",
            payload={},
        )
    )
    await mark_processing_success(db_session, "shopper", shopper_ready, TARGET_SHOPPER_PROFILE, t1)
    await mark_processing_success(db_session, "shopper", shopper_ready, TARGET_SHOPPER_JOURNEY, t1)
    await record_domain_activity(db_session, "shopper", shopper_ready, "profile", t1)
    await record_domain_activity(db_session, "shopper", shopper_ready, "journey", t1)

    # Failed shopper: profile FAILED, journey SUCCESS
    await upsert_processing_state(
        db_session, "shopper", shopper_failed, TARGET_SHOPPER_PROFILE, "FAILED", error="boom"
    )
    await mark_processing_success(db_session, "shopper", shopper_failed, TARGET_SHOPPER_JOURNEY, t1)

    # Stale shopper: profile succeeded at t0, but new order arrived at t1 (> t0)
    await record_domain_activity(db_session, "shopper", shopper_stale, "order", t1)
    await mark_processing_success(db_session, "shopper", shopper_stale, TARGET_SHOPPER_PROFILE, t0)
    await mark_processing_success(db_session, "shopper", shopper_stale, TARGET_SHOPPER_JOURNEY, t1)

    # Missing shopper: no shopper_profile or shopper_journey state rows at all
    # Ready merchant: both profile and journey succeeded covering merchant activity
    await record_domain_activity(db_session, "merchant", merchant_ready, "merchant", t0)
    await mark_processing_success(db_session, "merchant", merchant_ready, TARGET_MERCHANT_PROFILE, t1)
    await mark_processing_success(db_session, "merchant", merchant_ready, TARGET_MERCHANT_JOURNEY, t1)

    # Blocked merchant: merchant_profile FAILED, merchant_journey missing
    await record_domain_activity(db_session, "merchant", merchant_blocked, "merchant", t0)
    await upsert_processing_state(
        db_session, "merchant", merchant_blocked, TARGET_MERCHANT_PROFILE, "FAILED", error="profile err"
    )
    await db_session.commit()

    # Check eligibility strictly gates on Option B readiness
    eligible_shoppers = await get_eligible_entities_for_target(db_session, "shopper", TARGET_SEGMENT_MEMBERSHIP)
    assert shopper_ready in eligible_shoppers
    assert shopper_failed not in eligible_shoppers
    assert shopper_stale not in eligible_shoppers
    assert shopper_missing not in eligible_shoppers

    eligible_merchants = await get_eligible_entities_for_target(db_session, "merchant", TARGET_MERCHANT_HEALTH)
    assert merchant_ready in eligible_merchants
    assert merchant_blocked not in eligible_merchants

    # Run downstream targets -> only ready entities are processed
    await run_incremental_target(
        TARGET_SEGMENT_MEMBERSHIP,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )
    await run_incremental_target(
        TARGET_MERCHANT_HEALTH,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    # Verify blocked entities have NO downstream state created (neither SUCCESS nor FAILED)
    blocked_states = (
        await db_session.execute(
            select(EntityProcessingState).where(
                EntityProcessingState.entity_id.in_([shopper_failed, shopper_stale, shopper_missing, merchant_blocked]),
                EntityProcessingState.target_type.in_([TARGET_SEGMENT_MEMBERSHIP, TARGET_MERCHANT_HEALTH]),
            )
        )
    ).scalars().all()
    assert blocked_states == []

    # Verify ready entities succeeded and emitted downstream "segment" and "health" activity signals
    ready_seg_state = await db_session.scalar(
        select(EntityProcessingState).where(
            EntityProcessingState.entity_id == shopper_ready,
            EntityProcessingState.target_type == TARGET_SEGMENT_MEMBERSHIP,
        )
    )
    assert ready_seg_state is not None and ready_seg_state.last_generation_status == "SUCCESS"
    seg_signal = await db_session.scalar(
        select(EntityDomainActivity).where(
            EntityDomainActivity.entity_id == shopper_ready,
            EntityDomainActivity.domain == "segment",
        )
    )
    assert seg_signal is not None

    ready_health_state = await db_session.scalar(
        select(EntityProcessingState).where(
            EntityProcessingState.entity_id == merchant_ready,
            EntityProcessingState.target_type == TARGET_MERCHANT_HEALTH,
        )
    )
    assert ready_health_state is not None and ready_health_state.last_generation_status == "SUCCESS"
    health_signal = await db_session.scalar(
        select(EntityDomainActivity).where(
            EntityDomainActivity.entity_id == merchant_ready,
            EntityDomainActivity.domain == "health",
        )
    )
    assert health_signal is not None

    # Automatic recovery: prerequisites succeed for shopper_failed and merchant_blocked
    await mark_processing_success(db_session, "shopper", shopper_failed, TARGET_SHOPPER_PROFILE, t2)
    await mark_processing_success(db_session, "merchant", merchant_blocked, TARGET_MERCHANT_PROFILE, t2)
    await mark_processing_success(db_session, "merchant", merchant_blocked, TARGET_MERCHANT_JOURNEY, t2)
    await db_session.commit()

    await run_incremental_target(
        TARGET_SEGMENT_MEMBERSHIP,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )
    await run_incremental_target(
        TARGET_MERCHANT_HEALTH,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    recovered_seg = await db_session.scalar(
        select(EntityProcessingState).where(
            EntityProcessingState.entity_id == shopper_failed,
            EntityProcessingState.target_type == TARGET_SEGMENT_MEMBERSHIP,
        )
    )
    recovered_health = await db_session.scalar(
        select(EntityProcessingState).where(
            EntityProcessingState.entity_id == merchant_blocked,
            EntityProcessingState.target_type == TARGET_MERCHANT_HEALTH,
        )
    )
    assert recovered_seg is not None and recovered_seg.last_generation_status == "SUCCESS"
    assert recovered_health is not None and recovered_health.last_generation_status == "SUCCESS"
    assert await db_session.scalar(
        select(MerchantHealth).where(MerchantHealth.merchant_id == merchant_blocked)
    ) is not None

    # Verify concurrent advisory lock isolation for new AF.5 targets
    async with try_advisory_lock(
        LOCK_TARGET_SEGMENT_MEMBERSHIP,
        "incremental_segment_membership",
        lock_engine=test_engine_fixture,
    ):
        with pytest.raises(AdvisoryLockError, match="already in progress"):
            await run_incremental_target(TARGET_SEGMENT_MEMBERSHIP, lock_engine=test_engine_fixture)

    async with try_advisory_lock(
        LOCK_TARGET_MERCHANT_HEALTH,
        "incremental_merchant_health",
        lock_engine=test_engine_fixture,
    ):
        with pytest.raises(AdvisoryLockError, match="already in progress"):
            await run_incremental_target(TARGET_MERCHANT_HEALTH, lock_engine=test_engine_fixture)


@pytest.mark.asyncio
async def test_silent_shopper_expired_open_journey_transitions_preserves_id_and_triggers_downstream(
    db_session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
):
    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()
    session_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    t_open = now - timedelta(days=10)
    t_cart = t_open + timedelta(minutes=15)
    t_prev_run = now - timedelta(days=8)

    await db_session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="Silent Expiration Store",
            email=f"silent-{merchant_id}@example.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    await initialize_merchant_segments(db_session, merchant_id)
    await upsert_shopper(db_session, merchant_id, shopper_id, t_open)

    ev_start_id = uuid.uuid4()
    ev_cart_id = uuid.uuid4()
    db_session.add_all([
        ShopperEvent(
            event_id=ev_start_id,
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            session_id=session_id,
            event_type="SESSION_STARTED",
            event_version=1,
            event_timestamp=t_open,
            source="web",
            payload={"referrer": "https://example.com"},
        ),
        ShopperEvent(
            event_id=ev_cart_id,
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            session_id=session_id,
            event_type="ADD_TO_CART",
            event_version=1,
            event_timestamp=t_cart,
            source="web",
            payload={},
        ),
    ])

    expected_journey_id = generate_shopper_journey_id(shopper_id, "shopper", ev_start_id)
    expected_ev1_id = generate_shopper_journey_event_id(expected_journey_id, "shopper", ev_start_id)
    expected_ev2_id = generate_shopper_journey_event_id(expected_journey_id, "shopper", ev_cart_id)

    db_session.add(
        ShopperJourney(
            journey_id=expected_journey_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            started_at=t_open,
            ended_at=None,
            journey_status="OPEN",
            converted=False,
            entry_source="example.com",
            generated_at=t_prev_run,
        )
    )
    await db_session.flush()
    db_session.add_all([
        ShopperJourneyEvent(
            journey_event_id=expected_ev1_id,
            journey_id=expected_journey_id,
            source_event_category="shopper",
            source_event_id=ev_start_id,
            event_type="SESSION_STARTED",
            event_timestamp=t_open,
            sequence_number=1,
        ),
        ShopperJourneyEvent(
            journey_event_id=expected_ev2_id,
            journey_id=expected_journey_id,
            source_event_category="shopper",
            source_event_id=ev_cart_id,
            event_type="ADD_TO_CART",
            event_timestamp=t_cart,
            sequence_number=2,
        ),
    ])

    # No new shopper/campaign activity since t_cart (< t_prev_run), prior run succeeded at t_prev_run
    await record_domain_activity(db_session, "shopper", shopper_id, "shopper", t_cart)
    await record_domain_activity(db_session, "shopper", shopper_id, "profile", t_prev_run)
    await record_domain_activity(db_session, "shopper", shopper_id, "journey", t_prev_run)
    await mark_processing_success(db_session, "shopper", shopper_id, TARGET_SHOPPER_PROFILE, t_prev_run)
    await mark_processing_success(db_session, "shopper", shopper_id, TARGET_SHOPPER_JOURNEY, t_prev_run)
    await mark_processing_success(db_session, "shopper", shopper_id, TARGET_SEGMENT_MEMBERSHIP, t_prev_run)
    await db_session.commit()

    # Silent shopper is eligible for shopper_journey expiration, while segment_membership waits
    assert shopper_id in await get_eligible_entities_for_target(db_session, "shopper", TARGET_SHOPPER_JOURNEY)
    assert shopper_id not in await get_eligible_entities_for_target(
        db_session, "shopper", TARGET_SEGMENT_MEMBERSHIP
    )

    # 1. Run shopper_journey incremental target (same command used by cip_shopper_intelligence)
    await run_incremental_target(
        TARGET_SHOPPER_JOURNEY,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    journeys = (
        await db_session.execute(
            select(ShopperJourney)
            .where(ShopperJourney.shopper_id == shopper_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert len(journeys) == 1
    journey = journeys[0]
    assert journey.journey_id == expected_journey_id
    assert journey.journey_status == "NON_CONVERTING"
    assert journey.converted is False
    assert journey.ended_at == t_cart
    assert journey.generated_at > t_prev_run

    journey_events = (
        await db_session.execute(
            select(ShopperJourneyEvent)
            .where(ShopperJourneyEvent.journey_id == expected_journey_id)
            .order_by(ShopperJourneyEvent.sequence_number.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    assert [e.journey_event_id for e in journey_events] == [expected_ev1_id, expected_ev2_id]

    journey_state = await db_session.scalar(
        select(EntityProcessingState)
        .where(
            EntityProcessingState.entity_id == shopper_id,
            EntityProcessingState.target_type == TARGET_SHOPPER_JOURNEY,
        )
        .execution_options(populate_existing=True)
    )
    assert journey_state is not None
    assert journey_state.last_generation_status == "SUCCESS"
    assert journey_state.last_generated_at > t_prev_run

    journey_signal = await db_session.scalar(
        select(EntityDomainActivity)
        .where(
            EntityDomainActivity.entity_id == shopper_id,
            EntityDomainActivity.domain == "journey",
        )
        .execution_options(populate_existing=True)
    )
    assert journey_signal is not None
    assert journey_signal.last_activity_at >= journey_state.last_generated_at
    assert journey_signal.last_activity_at > t_prev_run

    # 2. Downstream segment_membership is now eligible and runs cleanly
    assert shopper_id in await get_eligible_entities_for_target(
        db_session, "shopper", TARGET_SEGMENT_MEMBERSHIP
    )
    await run_incremental_target(
        TARGET_SEGMENT_MEMBERSHIP,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    seg_state = await db_session.scalar(
        select(EntityProcessingState)
        .where(
            EntityProcessingState.entity_id == shopper_id,
            EntityProcessingState.target_type == TARGET_SEGMENT_MEMBERSHIP,
        )
        .execution_options(populate_existing=True)
    )
    assert seg_state is not None
    assert seg_state.last_generation_status == "SUCCESS"
    assert seg_state.last_generated_at > t_prev_run

    seg_signal = await db_session.scalar(
        select(EntityDomainActivity)
        .where(
            EntityDomainActivity.entity_id == shopper_id,
            EntityDomainActivity.domain == "segment",
        )
        .execution_options(populate_existing=True)
    )
    assert seg_signal is not None and seg_signal.last_activity_at > t_prev_run

    # 3. Subsequent run must skip the shopper (no unnecessary repeated regeneration)
    watermark_after_expiration = journey_state.last_generated_at
    generated_at_after_expiration = journey.generated_at
    signal_after_expiration = journey_signal.last_activity_at

    assert shopper_id not in await get_eligible_entities_for_target(
        db_session, "shopper", TARGET_SHOPPER_JOURNEY
    )
    await run_incremental_target(
        TARGET_SHOPPER_JOURNEY,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    journey_state_repeat = await db_session.scalar(
        select(EntityProcessingState)
        .where(
            EntityProcessingState.entity_id == shopper_id,
            EntityProcessingState.target_type == TARGET_SHOPPER_JOURNEY,
        )
        .execution_options(populate_existing=True)
    )
    journey_repeat = await db_session.scalar(
        select(ShopperJourney)
        .where(ShopperJourney.journey_id == expected_journey_id)
        .execution_options(populate_existing=True)
    )
    journey_signal_repeat = await db_session.scalar(
        select(EntityDomainActivity)
        .where(
            EntityDomainActivity.entity_id == shopper_id,
            EntityDomainActivity.domain == "journey",
        )
        .execution_options(populate_existing=True)
    )
    assert journey_state_repeat.last_generated_at == watermark_after_expiration
    assert journey_repeat.generated_at == generated_at_after_expiration
    assert journey_signal_repeat.last_activity_at == signal_after_expiration


@pytest.mark.asyncio
async def test_silent_shopper_expired_open_journey_failure_recovery(
    db_session: AsyncSession,
    test_session_factory,
    test_engine_fixture,
):
    merchant_id = uuid.uuid4()
    shopper_id = uuid.uuid4()
    session_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    t_open = now - timedelta(days=10)
    t_prev_run = now - timedelta(days=8)

    await db_session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="Silent Failure Recovery Store",
            email=f"silent-fail-{merchant_id}@example.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    await upsert_shopper(db_session, merchant_id, shopper_id, t_open)

    ev_start_id = uuid.uuid4()
    db_session.add(
        ShopperEvent(
            event_id=ev_start_id,
            shopper_id=shopper_id,
            merchant_id=merchant_id,
            session_id=session_id,
            event_type="SESSION_STARTED",
            event_version=1,
            event_timestamp=t_open,
            source="web",
            payload={},
        )
    )
    journey_id = generate_shopper_journey_id(shopper_id, "shopper", ev_start_id)
    db_session.add(
        ShopperJourney(
            journey_id=journey_id,
            merchant_id=merchant_id,
            shopper_id=shopper_id,
            started_at=t_open,
            ended_at=None,
            journey_status="OPEN",
            converted=False,
            entry_source="direct",
            generated_at=t_prev_run,
        )
    )
    await db_session.flush()
    db_session.add(
        ShopperJourneyEvent(
            journey_event_id=generate_shopper_journey_event_id(journey_id, "shopper", ev_start_id),
            journey_id=journey_id,
            source_event_category="shopper",
            source_event_id=ev_start_id,
            event_type="SESSION_STARTED",
            event_timestamp=t_open,
            sequence_number=1,
        )
    )
    await record_domain_activity(db_session, "shopper", shopper_id, "shopper", t_open)
    await record_domain_activity(db_session, "shopper", shopper_id, "profile", t_prev_run)
    await record_domain_activity(db_session, "shopper", shopper_id, "journey", t_prev_run)
    await mark_processing_success(db_session, "shopper", shopper_id, TARGET_SHOPPER_PROFILE, t_prev_run)
    await mark_processing_success(db_session, "shopper", shopper_id, TARGET_SHOPPER_JOURNEY, t_prev_run)
    await mark_processing_success(db_session, "shopper", shopper_id, TARGET_SEGMENT_MEMBERSHIP, t_prev_run)
    await db_session.commit()

    # 1. Inject transient failure for this shopper during expired OPEN journey regeneration
    async def fail_for_shopper(session: AsyncSession, sid: uuid.UUID):
        if sid == shopper_id:
            raise RuntimeError("transient journey failure")
        return await real_get_events(session, sid)

    with patch("app.services.journey.get_qualifying_events_for_shopper", side_effect=fail_for_shopper):
        await run_incremental_target(
            TARGET_SHOPPER_JOURNEY,
            session_factory=test_session_factory,
            lock_engine=test_engine_fixture,
        )

    failed_state = await db_session.scalar(
        select(EntityProcessingState)
        .where(
            EntityProcessingState.entity_id == shopper_id,
            EntityProcessingState.target_type == TARGET_SHOPPER_JOURNEY,
        )
        .execution_options(populate_existing=True)
    )
    assert failed_state is not None
    assert failed_state.last_generation_status == "FAILED"
    assert failed_state.last_error == "transient journey failure"
    assert failed_state.last_generated_at == t_prev_run

    unmodified_journey = await db_session.scalar(
        select(ShopperJourney)
        .where(ShopperJourney.journey_id == journey_id)
        .execution_options(populate_existing=True)
    )
    assert unmodified_journey is not None and unmodified_journey.journey_status == "OPEN"
    assert shopper_id not in await get_eligible_entities_for_target(
        db_session, "shopper", TARGET_SEGMENT_MEMBERSHIP
    )

    # 2. Next run recovers cleanly, closes journey, and stops regenerating afterward
    assert shopper_id in await get_eligible_entities_for_target(db_session, "shopper", TARGET_SHOPPER_JOURNEY)
    await run_incremental_target(
        TARGET_SHOPPER_JOURNEY,
        session_factory=test_session_factory,
        lock_engine=test_engine_fixture,
    )

    recovered_state = await db_session.scalar(
        select(EntityProcessingState)
        .where(
            EntityProcessingState.entity_id == shopper_id,
            EntityProcessingState.target_type == TARGET_SHOPPER_JOURNEY,
        )
        .execution_options(populate_existing=True)
    )
    recovered_journey = await db_session.scalar(
        select(ShopperJourney)
        .where(ShopperJourney.journey_id == journey_id)
        .execution_options(populate_existing=True)
    )
    assert recovered_state is not None and recovered_state.last_generation_status == "SUCCESS"
    assert recovered_state.last_error is None
    assert recovered_state.last_generated_at > t_prev_run
    assert recovered_journey is not None and recovered_journey.journey_status == "NON_CONVERTING"
    assert recovered_journey.ended_at == t_open
    assert shopper_id not in await get_eligible_entities_for_target(db_session, "shopper", TARGET_SHOPPER_JOURNEY)
