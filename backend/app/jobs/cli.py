import argparse
import asyncio
from datetime import date, datetime
import logging
import sys

from sqlalchemy import text

import app.db.session as db_session_mod
from app.config.settings import settings
from app.services.analytics import run_daily_metrics_range, run_refresh_aggregate_views
from app.services.bootstrap import run_historical_bootstrap
from app.services.incremental import REGISTERED_INCREMENTAL_TARGETS, run_incremental_target

logger = logging.getLogger(__name__)


def _parse_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y"}:
        return True
    if normalized in {"0", "false", "no", "n", ""}:
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean value: {value!r}")


def _parse_optional_date(value: str | None) -> date | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "none":
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid ISO date: {value!r}") from exc


def _parse_optional_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "none":
        return None
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid ISO datetime: {value!r}") from exc


async def verify_runtime(
    *,
    attempt: int = 1,
    simulate_failure: bool = False,
    fail_until_attempt: int = 1,
) -> None:
    """Validate isolated Python 3.14 backend runtime and CIP database access."""
    if sys.version_info < (3, 14):
        raise RuntimeError(f"Expected Python >= 3.14 for backend runtime, got {sys.version.split()[0]}")

    try:
        async with db_session_mod.AsyncSessionLocal() as session:
            row = (await session.execute(text("SELECT current_database(), current_user"))).one()
            current_db, current_user = row[0], row[1]

        if current_db != settings.postgres_db:
            raise RuntimeError(
                f"Connected to unexpected database '{current_db}'; expected '{settings.postgres_db}'."
            )

        logger.info(
            "Backend runtime verified: python=%s database=%s user=%s attempt=%d",
            sys.version.split()[0],
            current_db,
            current_user,
            attempt,
        )

        if simulate_failure and attempt <= fail_until_attempt:
            raise RuntimeError(
                f"Simulated transient failure on attempt {attempt} (fail_until_attempt={fail_until_attempt})."
            )
    finally:
        await db_session_mod.engine.dispose()


async def execute_analytics_metrics(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    reference_time: datetime | None = None,
) -> list[date]:
    """Execute daily metrics calculation for Airflow."""
    try:
        computed_dates = await run_daily_metrics_range(
            start_date=start_date,
            end_date=end_date,
            reference_time=reference_time,
        )
        logger.info("Analytics metrics completed for %d date(s): %s", len(computed_dates), computed_dates)
        return computed_dates
    finally:
        await db_session_mod.engine.dispose()


async def execute_analytics_refresh_views() -> None:
    """Execute aggregate materialized view refresh for Airflow."""
    try:
        await run_refresh_aggregate_views()
    finally:
        await db_session_mod.engine.dispose()


async def execute_incremental_run(*, target: str, batch_size: int = 100) -> None:
    """Execute a registered incremental derived-product target for Airflow."""
    try:
        await run_incremental_target(target, batch_size=batch_size)
        logger.info("Incremental job completed for target=%s", target)
    finally:
        await db_session_mod.engine.dispose()


async def execute_historical_bootstrap(
    *,
    start_date: date | None,
    end_date: date | None,
    as_of: datetime | None = None,
) -> None:
    """Execute cohesive historical derived-product bootstrap for Airflow."""
    if start_date is None or end_date is None:
        raise ValueError("Both --start-date and --end-date must be provided as YYYY-MM-DD.")
    if start_date > end_date:
        raise ValueError(f"--start-date ({start_date}) must not be greater than --end-date ({end_date}).")

    try:
        await run_historical_bootstrap(start_date=start_date, end_date=end_date, as_of=as_of)
        logger.info("Historical bootstrap completed for range [%s, %s]", start_date, end_date)
    finally:
        await db_session_mod.engine.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.jobs.cli",
        description="Scheduler-independent backend job execution adapter for Apache Airflow.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    verify_parser = subparsers.add_parser(
        "verify-runtime",
        help="Verify Python 3.14 runtime and CIP PostgreSQL connectivity.",
    )
    verify_parser.add_argument(
        "--attempt",
        type=int,
        default=1,
        help="Current task execution attempt number (1-based).",
    )
    verify_parser.add_argument(
        "--simulate-failure",
        type=_parse_bool,
        default=False,
        help="Simulate a transient failure when attempt <= --fail-until-attempt.",
    )
    verify_parser.add_argument(
        "--fail-until-attempt",
        type=int,
        default=1,
        help="Maximum attempt number that fails when --simulate-failure is true.",
    )

    metrics_parser = subparsers.add_parser(
        "analytics-metrics",
        help="Compute daily analytics tables across the configured lookback or explicit date range.",
    )
    metrics_parser.add_argument(
        "--start-date",
        type=_parse_optional_date,
        default=None,
        help="Optional inclusive UTC start date (YYYY-MM-DD).",
    )
    metrics_parser.add_argument(
        "--end-date",
        type=_parse_optional_date,
        default=None,
        help="Optional inclusive UTC end date (YYYY-MM-DD).",
    )
    metrics_parser.add_argument(
        "--reference-time",
        type=_parse_optional_datetime,
        default=None,
        help="Stable UTC reference timestamp (ISO-8601) for lookback window calculation across retries.",
    )

    subparsers.add_parser(
        "analytics-refresh-views",
        help="Refresh aggregate analytics materialized views.",
    )

    incremental_parser = subparsers.add_parser(
        "incremental-run",
        help="Execute incremental derived-product maintenance for a registered target.",
    )
    incremental_parser.add_argument(
        "--target",
        required=True,
        choices=REGISTERED_INCREMENTAL_TARGETS,
        help="Canonical derived-product target identifier.",
    )
    incremental_parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Entity batch size per incremental poll.",
    )

    bootstrap_parser = subparsers.add_parser(
        "historical-bootstrap",
        help="Execute cohesive deterministic historical derived-product bootstrap.",
    )
    bootstrap_parser.add_argument(
        "--start-date",
        required=True,
        type=_parse_optional_date,
        help="Required inclusive UTC start date (YYYY-MM-DD).",
    )
    bootstrap_parser.add_argument(
        "--end-date",
        required=True,
        type=_parse_optional_date,
        help="Required inclusive UTC end date (YYYY-MM-DD).",
    )
    bootstrap_parser.add_argument(
        "--as-of",
        type=_parse_optional_datetime,
        default=None,
        help="Optional ISO-8601 UTC evaluation timestamp (defaults to end of end_date).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "verify-runtime":
            asyncio.run(
                verify_runtime(
                    attempt=args.attempt,
                    simulate_failure=args.simulate_failure,
                    fail_until_attempt=args.fail_until_attempt,
                )
            )
        elif args.command == "analytics-metrics":
            asyncio.run(
                execute_analytics_metrics(
                    start_date=args.start_date,
                    end_date=args.end_date,
                    reference_time=args.reference_time,
                )
            )
        elif args.command == "analytics-refresh-views":
            asyncio.run(execute_analytics_refresh_views())
        elif args.command == "incremental-run":
            asyncio.run(
                execute_incremental_run(
                    target=args.target,
                    batch_size=args.batch_size,
                )
            )
        elif args.command == "historical-bootstrap":
            asyncio.run(
                execute_historical_bootstrap(
                    start_date=args.start_date,
                    end_date=args.end_date,
                    as_of=args.as_of,
                )
            )
        return 0
    except Exception as exc:
        logger.error("Job command '%s' failed: %s", args.command, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
