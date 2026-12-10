import logging

from app.services.incremental import run_incremental_target
from app.services.processing_state import TARGET_SHOPPER_JOURNEY

logger = logging.getLogger(__name__)


async def run_shopper_journey_job() -> None:
    """Transitional APScheduler wrapper for incremental Shopper Journey generation."""
    logger.info("Starting incremental Shopper Journey generation job")
    try:
        await run_incremental_target(TARGET_SHOPPER_JOURNEY, batch_size=100)
    except Exception as e:
        logger.error("Error running shopper journey job", exc_info=e)
        raise
