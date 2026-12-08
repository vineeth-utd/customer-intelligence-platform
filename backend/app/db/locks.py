from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import app.db.session as db_session_mod

logger = logging.getLogger(__name__)

# Stable 64-bit PostgreSQL advisory lock keys.
# Operation-level locks coordinate concurrent executions of the same pipeline stage;
# LOCK_HISTORICAL_BOOTSTRAP is reserved for full workflow-level exclusivity in AF.6.
LOCK_ANALYTICS_PIPELINE = 7_100_001
LOCK_HISTORICAL_BOOTSTRAP = 7_100_002


class AdvisoryLockError(RuntimeError):
    """Raised when a non-blocking PostgreSQL advisory lock cannot be acquired."""


@asynccontextmanager
async def try_advisory_lock(
    lock_id: int,
    lock_name: str,
    *,
    blocked_by: tuple[int, ...] = (),
    lock_engine: AsyncEngine | None = None,
) -> AsyncGenerator[None]:
    """Acquire a non-blocking session-level PostgreSQL advisory lock.

    Uses a dedicated connection outside inner business transactions so the lock
    remains held across multi-session operations (e.g., per-date commits and
    AUTOCOMMIT materialized-view refreshes) and is released deterministically on exit.
    """
    active_engine = lock_engine or db_session_mod.engine
    async with active_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired = bool(
            (await conn.execute(text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_id})).scalar()
        )
        if not acquired:
            raise AdvisoryLockError(
                f"Could not acquire PostgreSQL advisory lock '{lock_name}' ({lock_id}); "
                "another overlapping execution is already in progress."
            )

        try:
            for blocker_id in blocked_by:
                blocker_free = bool(
                    (
                        await conn.execute(
                            text("SELECT pg_try_advisory_lock(:blocker_id)"),
                            {"blocker_id": blocker_id},
                        )
                    ).scalar()
                )
                if not blocker_free:
                    raise AdvisoryLockError(
                        f"Cannot proceed with '{lock_name}' ({lock_id}) while exclusive lock "
                        f"{blocker_id} is held."
                    )
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:blocker_id)"),
                    {"blocker_id": blocker_id},
                )

            yield
        finally:
            try:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": lock_id},
                )
            except Exception:
                logger.warning(
                    "Failed to explicitly unlock advisory lock '%s' (%d); closing connection.",
                    lock_name,
                    lock_id,
                    exc_info=True,
                )
