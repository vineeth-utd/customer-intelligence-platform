import argparse
import asyncio
import logging
import sys

from sqlalchemy import text

from app.config.settings import settings
from app.db.session import AsyncSessionLocal, engine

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


async def verify_runtime(
    *,
    attempt: int = 1,
    simulate_failure: bool = False,
    fail_until_attempt: int = 1,
) -> None:
    """Validate isolated Python 3.14 backend runtime, scheduler guard, and CIP database access."""
    if sys.version_info < (3, 14):
        raise RuntimeError(f"Expected Python >= 3.14 for backend runtime, got {sys.version.split()[0]}")

    if settings.enable_background_scheduler:
        raise RuntimeError(
            "ENABLE_BACKGROUND_SCHEDULER must be false when running backend jobs from Airflow."
        )

    try:
        async with AsyncSessionLocal() as session:
            row = (await session.execute(text("SELECT current_database(), current_user"))).one()
            current_db, current_user = row[0], row[1]

        if current_db != settings.postgres_db:
            raise RuntimeError(
                f"Connected to unexpected database '{current_db}'; expected '{settings.postgres_db}'."
            )

        logger.info(
            "Backend runtime verified: python=%s database=%s user=%s enable_background_scheduler=%s attempt=%d",
            sys.version.split()[0],
            current_db,
            current_user,
            settings.enable_background_scheduler,
            attempt,
        )

        if simulate_failure and attempt <= fail_until_attempt:
            raise RuntimeError(
                f"Simulated transient failure on attempt {attempt} (fail_until_attempt={fail_until_attempt})."
            )
    finally:
        await engine.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.jobs.cli",
        description="Scheduler-independent backend job execution adapter for Apache Airflow.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    verify_parser = subparsers.add_parser(
        "verify-runtime",
        help="Verify Python 3.14 runtime, scheduler guard, and CIP PostgreSQL connectivity.",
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
        return 0
    except Exception as exc:
        logger.error("Job command '%s' failed: %s", args.command, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
