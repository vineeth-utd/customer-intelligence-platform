import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import logging
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import app.db.session as db_session_mod

logger = logging.getLogger(__name__)

# Stable 64-bit PostgreSQL advisory lock keys.
# Operation-level locks coordinate concurrent executions of the same pipeline stage;
# LOCK_HISTORICAL_BOOTSTRAP is reserved for full workflow-level exclusivity in AF.6.
LOCK_ANALYTICS_PIPELINE = 7_100_001
LOCK_HISTORICAL_BOOTSTRAP = 7_100_002
LOCK_TARGET_MERCHANT_PROFILE = 7_100_011
LOCK_TARGET_SHOPPER_PROFILE = 7_100_012
LOCK_TARGET_SHOPPER_JOURNEY = 7_100_013
LOCK_TARGET_MERCHANT_JOURNEY = 7_100_014
LOCK_TARGET_SEGMENT_MEMBERSHIP = 7_100_015
LOCK_TARGET_MERCHANT_HEALTH = 7_100_016
LOCK_KNOWLEDGE_INCREMENTAL = 7_100_021
LOCK_KNOWLEDGE_MAINTENANCE = 7_100_022
# Backward-compatible alias for LOCK_KNOWLEDGE_MAINTENANCE (same numeric key 7_100_022).
LOCK_KNOWLEDGE_BOOTSTRAP = LOCK_KNOWLEDGE_MAINTENANCE

# Fixed global acquisition order for workflow-level shared guards prevents AB-BA deadlocks
# between deterministic bootstrap (AF.6) and AI bootstrap/maintenance workflows (Units 5.8-5.9).
KNOWLEDGE_WORKFLOW_SHARED_GUARDS: tuple[int, ...] = (
    LOCK_HISTORICAL_BOOTSTRAP,
    LOCK_KNOWLEDGE_MAINTENANCE,
)


def knowledge_point_lock_id(point_id: uuid.UUID) -> int:
    """Map a deterministic knowledge point UUID into a disjoint negative signed 64-bit
    advisory lock key space ([-2^62, -1]) so item locks never collide with workflow keys.
    """
    raw = int.from_bytes(point_id.bytes[:8], "big", signed=False) & ((1 << 62) - 1)
    return -(raw + 1)


class AdvisoryLockError(RuntimeError):
    """Raised when a non-blocking PostgreSQL advisory lock cannot be acquired."""


@asynccontextmanager
async def try_advisory_lock(
    lock_id: int,
    lock_name: str,
    *,
    shared_guards: tuple[int, ...] = (),
    lock_engine: AsyncEngine | None = None,
) -> AsyncGenerator[None]:
    """Acquire a non-blocking session-level PostgreSQL advisory lock.

    Uses a dedicated connection outside inner business transactions so the lock
    remains held across multi-session operations and is released deterministically
    on exit. Optional ``shared_guards`` are acquired in shared mode
    (``pg_try_advisory_lock_shared``) and held for the full context so parallel
    sibling tasks never contend with each other while still respecting exclusive
    workflow locks (such as ``LOCK_HISTORICAL_BOOTSTRAP``).
    """
    active_engine = lock_engine or db_session_mod.engine
    async with active_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired_shared: list[int] = []
        acquired_exclusive = False
        body_exc: BaseException | None = None
        invalidate_conn = False
        cancelled_during_cleanup: asyncio.CancelledError | None = None

        try:
            for guard_id in shared_guards:
                guard_ok = bool(
                    (
                        await conn.execute(
                            text("SELECT pg_try_advisory_lock_shared(:guard_id)"),
                            {"guard_id": guard_id},
                        )
                    ).scalar()
                )
                if not guard_ok:
                    raise AdvisoryLockError(
                        f"Cannot proceed with '{lock_name}' ({lock_id}) while exclusive lock "
                        f"{guard_id} is held."
                    )
                acquired_shared.append(guard_id)

            acquired_exclusive = bool(
                (
                    await conn.execute(
                        text("SELECT pg_try_advisory_lock(:lock_id)"),
                        {"lock_id": lock_id},
                    )
                ).scalar()
            )
            if not acquired_exclusive:
                raise AdvisoryLockError(
                    f"Could not acquire PostgreSQL advisory lock '{lock_name}' ({lock_id}); "
                    "another overlapping execution is already in progress."
                )

            yield
        except BaseException as exc:
            body_exc = exc
            raise
        finally:
            if acquired_exclusive:
                try:
                    unlocked = bool(
                        (
                            await conn.execute(
                                text("SELECT pg_advisory_unlock(:lock_id)"),
                                {"lock_id": lock_id},
                            )
                        ).scalar()
                    )
                    if not unlocked:
                        invalidate_conn = True
                        logger.warning(
                            "Advisory unlock returned false for '%s' (%d); invalidating pooled connection.",
                            lock_name,
                            lock_id,
                        )
                except asyncio.CancelledError as ce:
                    invalidate_conn = True
                    cancelled_during_cleanup = ce
                    logger.warning(
                        "Cancelled while unlocking advisory lock '%s' (%d); invalidating pooled connection.",
                        lock_name,
                        lock_id,
                    )
                except Exception:
                    invalidate_conn = True
                    logger.warning(
                        "Failed to explicitly unlock advisory lock '%s' (%d); invalidating pooled connection.",
                        lock_name,
                        lock_id,
                        exc_info=True,
                    )

            for guard_id in reversed(acquired_shared):
                try:
                    unlocked_guard = bool(
                        (
                            await conn.execute(
                                text("SELECT pg_advisory_unlock_shared(:guard_id)"),
                                {"guard_id": guard_id},
                            )
                        ).scalar()
                    )
                    if not unlocked_guard:
                        invalidate_conn = True
                        logger.warning(
                            "Shared advisory unlock returned false for guard %d; invalidating pooled connection.",
                            guard_id,
                        )
                except asyncio.CancelledError as ce:
                    invalidate_conn = True
                    cancelled_during_cleanup = ce
                    logger.warning(
                        "Cancelled while unlocking shared guard %d; invalidating pooled connection.",
                        guard_id,
                    )
                except Exception:
                    invalidate_conn = True
                    logger.warning(
                        "Failed to explicitly unlock shared guard %d; invalidating pooled connection.",
                        guard_id,
                        exc_info=True,
                    )

            if invalidate_conn:
                try:
                    await conn.invalidate()
                except asyncio.CancelledError as ce:
                    cancelled_during_cleanup = ce
                    logger.warning(
                        "Cancelled while invalidating connection for '%s' (%d).",
                        lock_name,
                        lock_id,
                    )
                except Exception:
                    logger.warning(
                        "Failed to invalidate connection for '%s' (%d) after unlock failure.",
                        lock_name,
                        lock_id,
                        exc_info=True,
                    )

            if body_exc is None and cancelled_during_cleanup is not None:
                raise cancelled_during_cleanup
