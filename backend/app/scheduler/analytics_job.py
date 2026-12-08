from datetime import date
import logging

from app.services.analytics import run_analytics_pipeline

logger = logging.getLogger(__name__)


async def run_analytics_job(
    start_date: date | None = None,
    end_date: date | None = None,
) -> None:
    """Transitional APScheduler wrapper delegating to the scheduler-independent analytics pipeline."""
    logger.info("Starting transitional APScheduler analytics job")
    await run_analytics_pipeline(start_date=start_date, end_date=end_date)
    logger.info("Transitional APScheduler analytics job completed successfully")
