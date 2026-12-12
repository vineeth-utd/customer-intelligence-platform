import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import settings
from app.data_access.processing_state import (
    get_eligible_entities,
    mark_processing_success,
    upsert_processing_state,
)

# Canonical processing target identifiers
TARGET_MERCHANT_PROFILE = "merchant_profile"
TARGET_SHOPPER_PROFILE = "shopper_profile"
TARGET_CAMPAIGN_ANALYTICS = "campaign_analytics"
TARGET_SHOPPER_JOURNEY = "shopper_journey"
TARGET_MERCHANT_JOURNEY = "merchant_journey"
TARGET_SEGMENT_MEMBERSHIP = "segment_membership"
TARGET_MERCHANT_HEALTH = "merchant_health"
async def record_processing_failure(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
    target_type: str,
    error_message: str,
) -> None:
    """Records a failure state for a derived product.
    
    This updates the status to FAILED and stores the error message, but does 
    NOT advance last_generated_at. This ensures the entity remains eligible 
    for retry on the next scheduled run.
    """
    await upsert_processing_state(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        target_type=target_type,
        status="FAILED",
        error=error_message,
    )


async def record_processing_success(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
    target_type: str,
    generated_at: datetime,
) -> None:
    """Records successful generation of a derived product.
    
    This updates the status to SUCCESS and advances last_generated_at to the
    provided timestamp, preventing unnecessary regeneration until the underlying
    source data changes again.
    """
    await mark_processing_success(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        target_type=target_type,
        generated_at=generated_at,
    )


TARGET_DEPENDENCIES: dict[str, list[str]] = {
    # These are currently established minimal mappings for initial generation testing.
    # Complete dependencies should be finalized alongside each actual derived-product implementation.
    TARGET_MERCHANT_PROFILE: ["merchant", "shopper", "product", "order", "campaign", "analytics"],
    TARGET_SHOPPER_PROFILE: ["shopper", "order", "campaign"],
    TARGET_CAMPAIGN_ANALYTICS: ["campaign", "shopper"],
    TARGET_SHOPPER_JOURNEY: ["shopper", "campaign"],
    TARGET_MERCHANT_JOURNEY: ["merchant", "campaign"],
    TARGET_SEGMENT_MEMBERSHIP: ["profile", "journey", "shopper"],
    TARGET_MERCHANT_HEALTH: ["merchant", "profile", "journey", "analytics"],
}

TARGET_PREREQUISITES: dict[str, tuple[str, ...]] = {
    TARGET_SEGMENT_MEMBERSHIP: (TARGET_SHOPPER_PROFILE, TARGET_SHOPPER_JOURNEY),
    TARGET_MERCHANT_HEALTH: (TARGET_MERCHANT_PROFILE, TARGET_MERCHANT_JOURNEY),
}


async def get_eligible_entities_for_target(
    session: AsyncSession,
    entity_type: str,
    target_type: str,
    limit: int = 1000,
    as_of: datetime | None = None,
) -> list[uuid.UUID]:
    """Get a batch of eligible entities for a given target."""
    dependencies = TARGET_DEPENDENCIES.get(target_type, [])
    if not dependencies:
        return []

    eval_time = as_of or datetime.now(timezone.utc)
    if eval_time.tzinfo is None:
        eval_time = eval_time.replace(tzinfo=timezone.utc)

    journey_expiration_cutoff = eval_time - timedelta(days=settings.journey_max_window_days)
    expired_open_journey_before = (
        journey_expiration_cutoff if target_type == TARGET_SHOPPER_JOURNEY else None
    )

    prereq_targets = TARGET_PREREQUISITES.get(target_type, ())
    prerequisite_dependencies = {
        prereq: TARGET_DEPENDENCIES.get(prereq, [])
        for prereq in prereq_targets
    }
    prerequisite_expired_open_journey_before = {
        prereq: journey_expiration_cutoff
        for prereq in prereq_targets
        if prereq == TARGET_SHOPPER_JOURNEY
    }

    return await get_eligible_entities(
        session,
        entity_type=entity_type,
        target_type=target_type,
        depends_on_domains=dependencies,
        limit=limit,
        prerequisite_dependencies=prerequisite_dependencies,
        expired_open_journey_before=expired_open_journey_before,
        prerequisite_expired_open_journey_before=prerequisite_expired_open_journey_before or None,
    )
