import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.data_access.processing_state import record_domain_activity
from app.data_access.shopper import upsert_shopper
from app.db.locks import (
    LOCK_TARGET_MERCHANT_JOURNEY,
    LOCK_TARGET_MERCHANT_PROFILE,
    LOCK_TARGET_SHOPPER_JOURNEY,
    LOCK_TARGET_SHOPPER_PROFILE,
    AdvisoryLockError,
    try_advisory_lock,
)
from app.models.event import MerchantEvent, ShopperEvent
from app.models.journey import MerchantJourney, ShopperJourney
from app.models.merchant import Merchant
from app.models.order import Order
from app.models.processing_state import EntityProcessingState
from app.models.profile import MerchantProfile, ShopperProfile
from app.scheduler.journey_job import run_shopper_journey_job
from app.scheduler.merchant_journey_job import run_merchant_journey_job
from app.services.incremental import INCREMENTAL_TARGET_REGISTRY, run_incremental_target
from app.services.processing_state import (
    TARGET_MERCHANT_JOURNEY,
    TARGET_MERCHANT_PROFILE,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
)


@pytest.mark.asyncio
async def test_run_incremental_target_validates_inputs():
    with pytest.raises(ValueError, match="Unsupported incremental target"):
        await run_incremental_target("invalid_target")

    with pytest.raises(ValueError, match="batch_size must be positive"):
        await run_incremental_target(TARGET_SHOPPER_PROFILE, batch_size=0)


@pytest.mark.asyncio
async def test_journey_jobs_propagate_job_level_exceptions():
    with patch("app.scheduler.journey_job.run_incremental_target", new_callable=AsyncMock) as mock_run:
        mock_run.side_effect = AdvisoryLockError("lock busy")
        with pytest.raises(AdvisoryLockError, match="lock busy"):
            await run_shopper_journey_job()

    with patch("app.scheduler.merchant_journey_job.run_incremental_target", new_callable=AsyncMock) as mock_run:
        mock_run.side_effect = RuntimeError("db offline")
        with pytest.raises(RuntimeError, match="db offline"):
            await run_merchant_journey_job()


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
    assert len(INCREMENTAL_TARGET_REGISTRY) == 4
