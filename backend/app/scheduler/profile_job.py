import logging

from app.services.incremental import run_incremental_target
from app.services.processing_state import TARGET_MERCHANT_PROFILE, TARGET_SHOPPER_PROFILE

logger = logging.getLogger(__name__)


async def run_merchant_profile_job() -> None:
    """Transitional APScheduler wrapper for incremental Merchant Profile generation."""
    logger.info("Starting scheduled merchant profile job")
    try:
        await run_incremental_target(TARGET_MERCHANT_PROFILE, batch_size=100)
        logger.info("Merchant profile job completed successfully")
    except Exception as e:
        logger.error("Failed during merchant profile generation", exc_info=e)
        raise


async def run_shopper_profile_job() -> None:
    """Transitional APScheduler wrapper for incremental Shopper Profile generation."""
    logger.info("Starting scheduled shopper profile job")
    try:
        await run_incremental_target(TARGET_SHOPPER_PROFILE, batch_size=100)
        logger.info("Shopper profile job completed successfully")
    except Exception as e:
        logger.error("Failed during shopper profile generation", exc_info=e)
        raise
