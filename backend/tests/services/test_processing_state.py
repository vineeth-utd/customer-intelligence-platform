import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config.settings import settings
from app.data_access.processing_state import record_domain_activity
from app.models.journey import ShopperJourney
from app.models.merchant import Merchant
from app.models.processing_state import EntityProcessingState
from app.models.shopper import Shopper
from app.services.processing_state import (
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
    get_eligible_entities_for_target,
    record_processing_failure,
    record_processing_success,
)


@pytest.fixture
async def session(db_session):
    await db_session.execute(delete(EntityProcessingState))
    await db_session.commit()
    yield db_session
    await db_session.execute(delete(EntityProcessingState))
    await db_session.commit()


@pytest.mark.asyncio
async def test_record_processing_success(session):
    entity_id = uuid.uuid4()
    generated_at = datetime.now(timezone.utc)
    
    await record_processing_success(
        session,
        entity_type="shopper",
        entity_id=entity_id,
        target_type="profile",
        generated_at=generated_at,
    )
    
    stmt = select(EntityProcessingState).where(
        EntityProcessingState.entity_id == entity_id,
        EntityProcessingState.entity_type == "shopper",
        EntityProcessingState.target_type == "profile"
    ).execution_options(populate_existing=True)
    state = (await session.execute(stmt)).scalar_one()
    
    assert state.last_generation_status == "SUCCESS"
    assert state.last_error is None
    assert state.last_generated_at == generated_at

    # test update
    new_generated_at = generated_at + timedelta(minutes=5)
    await record_processing_success(
        session,
        entity_type="shopper",
        entity_id=entity_id,
        target_type="profile",
        generated_at=new_generated_at,
    )

    state = (await session.execute(stmt)).scalar_one()
    assert state.last_generation_status == "SUCCESS"
    assert state.last_error is None
    assert state.last_generated_at == new_generated_at


@pytest.mark.asyncio
async def test_record_processing_failure(session):
    entity_id = uuid.uuid4()
    
    await record_processing_failure(
        session,
        entity_type="merchant",
        entity_id=entity_id,
        target_type="health",
        error_message="Validation failed",
    )
    
    stmt = select(EntityProcessingState).where(
        EntityProcessingState.entity_id == entity_id,
        EntityProcessingState.entity_type == "merchant",
        EntityProcessingState.target_type == "health"
    ).execution_options(populate_existing=True)
    state = (await session.execute(stmt)).scalar_one()
    
    assert state.last_generation_status == "FAILED"
    assert state.last_error == "Validation failed"
    assert state.last_generated_at is None

    # update from success to failure should preserve last_generated_at
    generated_at = datetime.now(timezone.utc)
    await record_processing_success(
        session,
        entity_type="merchant",
        entity_id=entity_id,
        target_type="health",
        generated_at=generated_at,
    )

    await record_processing_failure(
        session,
        entity_type="merchant",
        entity_id=entity_id,
        target_type="health",
        error_message="Network error",
    )

    state = (await session.execute(stmt)).scalar_one()
    assert state.last_generation_status == "FAILED"
    assert state.last_error == "Network error"
    assert state.last_generated_at == generated_at


@pytest.mark.asyncio
async def test_record_domain_activity_monotonic(session):
    from app.data_access.processing_state import record_domain_activity
    from app.models.processing_state import EntityDomainActivity
    
    entity_id = uuid.uuid4()
    base_time = datetime.now(timezone.utc)
    
    # 1. First activity
    await record_domain_activity(
        session,
        entity_type="merchant",
        entity_id=entity_id,
        domain="shopper",
        activity_timestamp=base_time,
    )
    
    stmt = select(EntityDomainActivity).where(
        EntityDomainActivity.entity_id == entity_id,
        EntityDomainActivity.domain == "shopper"
    ).execution_options(populate_existing=True)
    activity = (await session.execute(stmt)).scalar_one()
    assert activity.last_activity_at == base_time
    
    # 2. Older activity should not overwrite
    older_time = base_time - timedelta(minutes=5)
    await record_domain_activity(
        session,
        entity_type="merchant",
        entity_id=entity_id,
        domain="shopper",
        activity_timestamp=older_time,
    )
    
    activity = (await session.execute(stmt)).scalar_one()
    assert activity.last_activity_at == base_time
    
    # 3. Newer activity should overwrite
    newer_time = base_time + timedelta(minutes=5)
    await record_domain_activity(
        session,
        entity_type="merchant",
        entity_id=entity_id,
        domain="shopper",
        activity_timestamp=newer_time,
    )
    
    activity = (await session.execute(stmt)).scalar_one()
    assert activity.last_activity_at == newer_time


@pytest.mark.asyncio
async def test_get_eligible_entities_for_target(session):
    from app.data_access.processing_state import record_domain_activity
    from app.services.processing_state import get_eligible_entities_for_target
    
    merchant_id = uuid.uuid4()
    base_time = datetime.now(timezone.utc)
    
    # Insert a merchant so the base population query finds it
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from app.models.merchant import Merchant
    await session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="Test Merchant",
            email="test@merchant.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )
    
    # Target: merchant_profile (depends on merchant, shopper, campaign)
    
    # Case 0: Entity exists but has NO processing state and NO activity -> Eligible
    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="merchant",
        target_type="merchant_profile",
    )
    assert merchant_id in eligible
    
    # Case 1: Entity has activity but NO processing state -> Eligible
    await record_domain_activity(
        session,
        entity_type="merchant",
        entity_id=merchant_id,
        domain="shopper",
        activity_timestamp=base_time,
    )
    
    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="merchant",
        target_type="merchant_profile",
    )
    assert merchant_id in eligible
    
    # Case 2: Entity has successful processing state NEWER than activity -> Not Eligible
    await record_processing_success(
        session,
        entity_type="merchant",
        entity_id=merchant_id,
        target_type="merchant_profile",
        generated_at=base_time + timedelta(minutes=5)
    )
    
    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="merchant",
        target_type="merchant_profile",
    )
    assert merchant_id not in eligible
    
    # Case 3: Entity has new activity in a DIFFERENT domain it depends on -> Eligible
    await record_domain_activity(
        session,
        entity_type="merchant",
        entity_id=merchant_id,
        domain="campaign",
        activity_timestamp=base_time + timedelta(minutes=10),
    )
    
    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="merchant",
        target_type="merchant_profile",
    )
    assert merchant_id in eligible
    
    # Case 4: Entity has failed processing state -> Eligible
    await record_processing_failure(
        session,
        entity_type="merchant",
        entity_id=merchant_id,
        target_type="merchant_profile",
        error_message="failed"
    )
    
    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="merchant",
        target_type="merchant_profile",
    )
    assert merchant_id in eligible


@pytest.mark.asyncio
async def test_shopper_journey_eligibility_includes_expired_open_journeys_and_respects_window(
    session, monkeypatch
):
    merchant_id = uuid.uuid4()
    as_of = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    t_gen = as_of - timedelta(days=1)
    t_act = t_gen - timedelta(hours=1)

    await session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="Journey Eligibility Merchant",
            email=f"merchant-{merchant_id}@test.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )

    shopper_expired = uuid.uuid4()
    shopper_boundary = uuid.uuid4()
    shopper_within = uuid.uuid4()
    shopper_non_converting = uuid.uuid4()
    shopper_converted = uuid.uuid4()

    all_shoppers = [
        shopper_expired,
        shopper_boundary,
        shopper_within,
        shopper_non_converting,
        shopper_converted,
    ]
    for s_id in all_shoppers:
        await session.execute(
            pg_insert(Shopper).values(
                shopper_id=s_id,
                merchant_id=merchant_id,
                email=f"shopper-{s_id}@test.com",
                first_seen_at=as_of - timedelta(days=15),
                last_seen_at=t_act,
            )
        )
        await record_domain_activity(session, "shopper", s_id, "shopper", t_act)
        await record_processing_success(session, "shopper", s_id, TARGET_SHOPPER_JOURNEY, t_gen)

    session.add_all([
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_expired,
            started_at=as_of - timedelta(days=settings.journey_max_window_days, seconds=1),
            ended_at=None,
            journey_status="OPEN",
            converted=False,
            generated_at=t_gen,
        ),
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_boundary,
            started_at=as_of - timedelta(days=settings.journey_max_window_days),
            ended_at=None,
            journey_status="OPEN",
            converted=False,
            generated_at=t_gen,
        ),
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_within,
            started_at=as_of - timedelta(days=3),
            ended_at=None,
            journey_status="OPEN",
            converted=False,
            generated_at=t_gen,
        ),
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_non_converting,
            started_at=as_of - timedelta(days=10),
            ended_at=as_of - timedelta(days=9),
            journey_status="NON_CONVERTING",
            converted=False,
            generated_at=t_gen,
        ),
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_converted,
            started_at=as_of - timedelta(days=10),
            ended_at=as_of - timedelta(days=9),
            journey_status="CONVERTED",
            converted=True,
            generated_at=t_gen,
        ),
    ])
    await session.commit()

    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="shopper",
        target_type=TARGET_SHOPPER_JOURNEY,
        as_of=as_of,
    )
    assert shopper_expired in eligible
    assert shopper_boundary not in eligible
    assert shopper_within not in eligible
    assert shopper_non_converting not in eligible
    assert shopper_converted not in eligible

    # Configurable window override is reused directly
    monkeypatch.setattr(settings, "journey_max_window_days", 2)
    eligible_short_window = await get_eligible_entities_for_target(
        session,
        entity_type="shopper",
        target_type=TARGET_SHOPPER_JOURNEY,
        as_of=as_of,
    )
    assert shopper_expired in eligible_short_window
    assert shopper_within in eligible_short_window
    assert shopper_non_converting not in eligible_short_window
    assert shopper_converted not in eligible_short_window


@pytest.mark.asyncio
async def test_segment_membership_prerequisite_blocks_expired_open_shopper_journey(session):
    merchant_id = uuid.uuid4()
    as_of = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    t_gen = as_of - timedelta(days=1)

    await session.execute(
        pg_insert(Merchant).values(
            merchant_id=merchant_id,
            shopify_store_id=f"store-{merchant_id}",
            merchant_name="Segment Prereq Merchant",
            email=f"seg-prereq-{merchant_id}@test.com",
            country="US",
            timezone="UTC",
            store_currency="USD",
            app_install_status="installed",
        )
    )

    shopper_expired = uuid.uuid4()
    shopper_closed = uuid.uuid4()
    for s_id in (shopper_expired, shopper_closed):
        await session.execute(
            pg_insert(Shopper).values(
                shopper_id=s_id,
                merchant_id=merchant_id,
                email=f"shopper-{s_id}@test.com",
                first_seen_at=as_of - timedelta(days=15),
                last_seen_at=t_gen,
            )
        )
        await record_domain_activity(session, "shopper", s_id, "shopper", t_gen - timedelta(days=10))
        await record_domain_activity(session, "shopper", s_id, "profile", t_gen)
        await record_processing_success(session, "shopper", s_id, TARGET_SHOPPER_PROFILE, t_gen)
        await record_processing_success(session, "shopper", s_id, TARGET_SHOPPER_JOURNEY, t_gen)
        await record_processing_success(
            session, "shopper", s_id, TARGET_SEGMENT_MEMBERSHIP, t_gen - timedelta(hours=2)
        )

    session.add_all([
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_expired,
            started_at=as_of - timedelta(days=10),
            ended_at=None,
            journey_status="OPEN",
            converted=False,
            generated_at=t_gen,
        ),
        ShopperJourney(
            journey_id=uuid.uuid4(),
            merchant_id=merchant_id,
            shopper_id=shopper_closed,
            started_at=as_of - timedelta(days=10),
            ended_at=as_of - timedelta(days=9),
            journey_status="NON_CONVERTING",
            converted=False,
            generated_at=t_gen,
        ),
    ])
    await session.commit()

    eligible = await get_eligible_entities_for_target(
        session,
        entity_type="shopper",
        target_type=TARGET_SEGMENT_MEMBERSHIP,
        as_of=as_of,
    )
    assert shopper_expired not in eligible
    assert shopper_closed in eligible
