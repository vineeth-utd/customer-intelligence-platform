import logging

from app.services.incremental import run_incremental_target
from app.services.processing_state import TARGET_MERCHANT_JOURNEY

logger = logging.getLogger(__name__)


async def run_merchant_journey_job() -> None:
    """Transitional APScheduler wrapper for incremental Merchant Journey generation."""
    logger.info("Starting incremental Merchant Journey generation job")
    try:
        await run_incremental_target(TARGET_MERCHANT_JOURNEY, batch_size=100)
    except Exception as e:
        logger.error("Error running merchant journey job", exc_info=e)
        raise
