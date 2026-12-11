from datetime import date, datetime, timezone
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.data_access.merchant import list_installed_merchants
from app.data_access.shopper import list_merchant_shoppers
from app.db.locks import LOCK_HISTORICAL_BOOTSTRAP, try_advisory_lock
from app.db.session import AsyncSessionLocal
from app.kafka.drain import verify_no_unprocessed_events
from app.services.analytics import run_analytics_pipeline
from app.services.journey import generate_shopper_journeys_for_shopper
from app.services.merchant_health import generate_merchant_health_callback
from app.services.merchant_journey import generate_merchant_journeys_for_merchant
from app.services.processing_state import (
    TARGET_MERCHANT_HEALTH,
    TARGET_MERCHANT_JOURNEY,
    TARGET_MERCHANT_PROFILE,
    TARGET_SEGMENT_MEMBERSHIP,
    TARGET_SHOPPER_JOURNEY,
    TARGET_SHOPPER_PROFILE,
    record_processing_success,
)
from app.services.profile import (
    generate_merchant_profile_callback,
    generate_shopper_profile_callback,
)
from app.services.segment import (
    initialize_merchant_segments,
    refresh_shopper_segment_membership_callback,
)

logger = logging.getLogger(__name__)


async def run_historical_bootstrap(
    start_date: date,
    end_date: date,
    as_of: datetime | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    lock_engine: AsyncEngine | None = None,
) -> None:
    """Execute authoritative historical derived-product bootstrap.

    Follows the strict derived dependency graph:
    1. Verify operational ingestion complete (no failed/unprocessed event records).
    2. Initialize canonical shopper segments for installed merchants.
    3. Analytics Range Backfill: recompute daily metrics across [start_date, end_date]
       in ascending chronological order, followed by aggregate materialized-view refresh.
    4. Journeys & Profiles:
       - Shopper Journeys & Merchant Journeys as of as_of.
       - Shopper Profiles & Merchant Profiles (operational aggregations).
    5. Shopper Segment Memberships:
       - Evaluated after Shopper Profiles and Shopper Journeys as of as_of.
    6. Merchant Health:
       - Evaluated after Analytics, Merchant Profiles, and Merchant Journeys as of as_of.
    7. Processing State Watermarks:
       - Record EntityProcessingState.last_generated_at = as_of for each target type.

    Acquires the exclusive ``LOCK_HISTORICAL_BOOTSTRAP`` PostgreSQL advisory lock for the
    entire workflow so participating analytics and incremental jobs cannot overlap.
    """
    if start_date > end_date:
        raise ValueError(f"start_date ({start_date}) must not be greater than end_date ({end_date})")

    if as_of is None:
        as_of = datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc)
    elif as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)

    active_session_factory = session_factory or AsyncSessionLocal

    logger.info(
        "Starting historical bootstrap for range [%s, %s] as of %s",
        start_date,
        end_date,
        as_of.isoformat(),
    )

    async with try_advisory_lock(
        LOCK_HISTORICAL_BOOTSTRAP,
        "historical_bootstrap",
        lock_engine=lock_engine,
    ):
        # 1. Verify operational ingestion complete
        async with active_session_factory() as session:
            is_clean, unprocessed = await verify_no_unprocessed_events(session)
            if not is_clean:
                raise RuntimeError(
                    f"Cannot bootstrap historical dataset: unprocessed event rows exist: {unprocessed}"
                )

            merchants = await list_installed_merchants(session)
            if not merchants:
                logger.warning("No installed merchants found in operational database. Nothing to bootstrap.")
                return

            # 2. Ensure canonical shopper segments exist for each installed merchant
            for m in merchants:
                await initialize_merchant_segments(session, m.merchant_id)
            await session.commit()

            # Collect all shopper IDs
            all_shopper_ids: list[tuple[uuid.UUID, uuid.UUID]] = []  # (shopper_id, merchant_id)
            for m in merchants:
                shoppers = await list_merchant_shoppers(session, m.merchant_id)
                for s_id in shoppers:
                    all_shopper_ids.append((s_id, m.merchant_id))

        # 3. Analytics Range Backfill & Materialized View Refresh
        # Protected exclusively by the outer LOCK_HISTORICAL_BOOTSTRAP guard, so skip inner
        # LOCK_ANALYTICS_PIPELINE shared-guard acquisition to avoid self-conflict on the guard lock.
        logger.info("Executing analytics range backfill from %s to %s...", start_date, end_date)
        if session_factory is None:
            await run_analytics_pipeline(start_date=start_date, end_date=end_date, acquire_lock=False)
        else:
            await run_analytics_pipeline(
                start_date=start_date,
                end_date=end_date,
                acquire_lock=False,
                session_factory=session_factory,
            )
        logger.info("Analytics range backfill and materialized views refreshed.")

        # 4. Journeys and Profiles
        logger.info("Generating Shopper & Merchant Journeys as of %s...", as_of.isoformat())
        async with active_session_factory() as session:
            for shopper_id, _m_id in all_shopper_ids:
                await generate_shopper_journeys_for_shopper(session, shopper_id, as_of=as_of)
                await record_processing_success(session, "shopper", shopper_id, TARGET_SHOPPER_JOURNEY, as_of)

            for m in merchants:
                await generate_merchant_journeys_for_merchant(session, m.merchant_id, as_of=as_of)
                await record_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_JOURNEY, as_of)
            await session.commit()

        logger.info("Generating Shopper & Merchant Profiles...")
        async with active_session_factory() as session:
            for shopper_id, _m_id in all_shopper_ids:
                await generate_shopper_profile_callback(session, shopper_id)
                await record_processing_success(session, "shopper", shopper_id, TARGET_SHOPPER_PROFILE, as_of)

            for m in merchants:
                await generate_merchant_profile_callback(session, m.merchant_id)
                await record_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_PROFILE, as_of)
            await session.commit()

        # 5. Shopper Segment Membership (depends on Shopper Profiles + Shopper Journeys)
        logger.info("Evaluating Shopper Segment Memberships as of %s...", as_of.isoformat())
        async with active_session_factory() as session:
            for shopper_id, _m_id in all_shopper_ids:
                await refresh_shopper_segment_membership_callback(session, shopper_id, as_of=as_of)
                await record_processing_success(session, "shopper", shopper_id, TARGET_SEGMENT_MEMBERSHIP, as_of)
            await session.commit()

        # 6. Merchant Health (depends on Analytics + Merchant Profiles + Merchant Journeys)
        logger.info("Calculating Merchant Health scores as of %s...", as_of.isoformat())
        async with active_session_factory() as session:
            for m in merchants:
                await generate_merchant_health_callback(session, m.merchant_id, evaluation_time=as_of)
                await record_processing_success(session, "merchant", m.merchant_id, TARGET_MERCHANT_HEALTH, as_of)
            await session.commit()

    logger.info("Historical bootstrap completed successfully as of %s.", as_of.isoformat())

