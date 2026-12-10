from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import app.db.session as db_session_mod
from app.db.locks import (
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_TARGET_MERCHANT_HEALTH,
    LOCK_TARGET_MERCHANT_JOURNEY,
    LOCK_TARGET_MERCHANT_PROFILE,
    LOCK_TARGET_SEGMENT_MEMBERSHIP,
    LOCK_TARGET_SHOPPER_JOURNEY,
    LOCK_TARGET_SHOPPER_PROFILE,
    try_advisory_lock,
)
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
    get_eligible_entities_for_target,
    record_processing_failure,
    record_processing_success,
)
from app.services.profile import (
    generate_merchant_profile_callback,
    generate_shopper_profile_callback,
)
from app.services.segment import refresh_shopper_segment_membership_callback

logger = logging.getLogger(__name__)

# GeneratorCallback receives an active database session and the entity ID.
# It must use this session for its transactional work.
GeneratorCallback = Callable[[AsyncSession, uuid.UUID], Awaitable[None]]


@dataclass(frozen=True)
class IncrementalTargetSpec:
    entity_type: str
    generator: GeneratorCallback
    lock_id: int
    lock_name: str


INCREMENTAL_TARGET_REGISTRY: dict[str, IncrementalTargetSpec] = {
    TARGET_MERCHANT_PROFILE: IncrementalTargetSpec(
        entity_type="merchant",
        generator=generate_merchant_profile_callback,
        lock_id=LOCK_TARGET_MERCHANT_PROFILE,
        lock_name="incremental_merchant_profile",
    ),
    TARGET_SHOPPER_PROFILE: IncrementalTargetSpec(
        entity_type="shopper",
        generator=generate_shopper_profile_callback,
        lock_id=LOCK_TARGET_SHOPPER_PROFILE,
        lock_name="incremental_shopper_profile",
    ),
    TARGET_SHOPPER_JOURNEY: IncrementalTargetSpec(
        entity_type="shopper",
        generator=generate_shopper_journeys_for_shopper,
        lock_id=LOCK_TARGET_SHOPPER_JOURNEY,
        lock_name="incremental_shopper_journey",
    ),
    TARGET_MERCHANT_JOURNEY: IncrementalTargetSpec(
        entity_type="merchant",
        generator=generate_merchant_journeys_for_merchant,
        lock_id=LOCK_TARGET_MERCHANT_JOURNEY,
        lock_name="incremental_merchant_journey",
    ),
    TARGET_SEGMENT_MEMBERSHIP: IncrementalTargetSpec(
        entity_type="shopper",
        generator=refresh_shopper_segment_membership_callback,
        lock_id=LOCK_TARGET_SEGMENT_MEMBERSHIP,
        lock_name="incremental_segment_membership",
    ),
    TARGET_MERCHANT_HEALTH: IncrementalTargetSpec(
        entity_type="merchant",
        generator=generate_merchant_health_callback,
        lock_id=LOCK_TARGET_MERCHANT_HEALTH,
        lock_name="incremental_merchant_health",
    ),
}

REGISTERED_INCREMENTAL_TARGETS: tuple[str, ...] = tuple(INCREMENTAL_TARGET_REGISTRY.keys())


@asynccontextmanager
async def _target_lock_context(
    lock_id: int | None,
    lock_name: str | None,
    lock_engine: AsyncEngine | None,
):
    if lock_id is None:
        yield
        return
    async with try_advisory_lock(
        lock_id,
        lock_name or f"incremental_{lock_id}",
        shared_guards=(LOCK_HISTORICAL_BOOTSTRAP,),
        lock_engine=lock_engine,
    ):
        yield


async def process_incremental_target(
    entity_type: str,
    target_type: str,
    generator: GeneratorCallback,
    batch_size: int = 100,
    *,
    lock_id: int | None = None,
    lock_name: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    lock_engine: AsyncEngine | None = None,
) -> None:
    """
    Reusable workflow for generating derived products incrementally.

    Identifies eligible entities based on processing state and source activity,
    and invokes the provided generator callback for each.

    Failed entities are recorded but not retried in the same run to prevent
    infinite loops. Their state ensures they will be eligible for retry on
    the next scheduled run.
    """
    logger.info("Starting incremental job for %s", target_type)
    active_session_factory = session_factory or db_session_mod.AsyncSessionLocal

    async with _target_lock_context(lock_id, lock_name, lock_engine):
        processed_this_run: set[uuid.UUID] = set()

        while True:
            # 1. Identify eligible entities
            async with active_session_factory() as read_session:
                eligible_ids = await get_eligible_entities_for_target(
                    read_session, entity_type, target_type, limit=batch_size
                )

            # Filter out entities we already attempted this run to prevent infinite loop
            # on failed entities (which remain eligible since their state doesn't advance)
            batch = [eid for eid in eligible_ids if eid not in processed_this_run]

            if not batch:
                break

            for entity_id in batch:
                processed_this_run.add(entity_id)

                # 2. Capture generation start time before generation so concurrent
                # activity arriving during execution keeps the entity eligible.
                generation_start_time = datetime.now(timezone.utc)

                try:
                    # 3. Process in isolation
                    async with active_session_factory() as write_session:
                        await generator(write_session, entity_id)

                        # Update processing state within the same transaction so it commits atomically
                        await record_processing_success(
                            write_session,
                            entity_type=entity_type,
                            entity_id=entity_id,
                            target_type=target_type,
                            generated_at=generation_start_time,
                        )
                        await write_session.commit()

                except Exception as e:
                    logger.error(
                        "Generation failed for %s %s target %s",
                        entity_type,
                        entity_id,
                        target_type,
                        exc_info=e,
                    )

                    # 4. Record failure gracefully in a new transaction
                    try:
                        async with active_session_factory() as failure_session:
                            await record_processing_failure(
                                failure_session,
                                entity_type=entity_type,
                                entity_id=entity_id,
                                target_type=target_type,
                                error_message=str(e),
                            )
                            await failure_session.commit()
                    except Exception as secondary_error:
                        logger.critical(
                            "Failed to record processing failure for %s",
                            entity_id,
                            exc_info=secondary_error,
                        )


async def run_incremental_target(
    target_type: str,
    *,
    batch_size: int = 100,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    lock_engine: AsyncEngine | None = None,
) -> None:
    """Execute a registered incremental target under its non-blocking PostgreSQL advisory lock."""
    spec = INCREMENTAL_TARGET_REGISTRY.get(target_type)
    if not spec:
        raise ValueError(
            f"Unsupported incremental target {target_type!r}. "
            f"Expected one of: {', '.join(REGISTERED_INCREMENTAL_TARGETS)}"
        )
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")

    await process_incremental_target(
        entity_type=spec.entity_type,
        target_type=target_type,
        generator=spec.generator,
        batch_size=batch_size,
        lock_id=spec.lock_id,
        lock_name=spec.lock_name,
        session_factory=session_factory,
        lock_engine=lock_engine,
    )
