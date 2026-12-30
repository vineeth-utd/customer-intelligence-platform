import argparse
import asyncio
from datetime import date, datetime
import json
import logging
import os
import sys
import uuid

from sqlalchemy import text

import app.db.session as db_session_mod
from app.config.settings import settings
from app.schemas.knowledge import KnowledgeType
from app.services.analytics import run_daily_metrics_range, run_refresh_aggregate_views
from app.services.bootstrap import run_historical_bootstrap
from app.services.incremental import REGISTERED_INCREMENTAL_TARGETS, run_incremental_target
from app.services.knowledge import reset_exhausted_knowledge_items
from app.services.knowledge_bootstrap import run_ai_knowledge_bootstrap
from app.services.knowledge_maintenance import (
    VALID_REINDEX_REASONS,
    cleanup_knowledge_embedding_migration,
    cutover_knowledge_embedding_migration,
    reconcile_knowledge_corpus,
    rollback_knowledge_embedding_migration,
    run_knowledge_embedding_migration,
    run_knowledge_reindex,
)
from app.services.knowledge_incremental import (
    chunk_work_items_into_batches,
    deserialize_work_batch,
    discover_knowledge_work_items,
    run_incremental_knowledge_pipeline,
    run_knowledge_batch,
    serialize_work_batches,
    validate_knowledge_execution_params,
)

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


def _parse_optional_int(value: str | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "none":
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid integer value: {value!r}") from exc


def _parse_optional_csv(value: str | None) -> tuple[str, ...] | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "none":
        return None
    items = tuple(part.strip() for part in cleaned.split(",") if part.strip())
    return items or None


def _parse_optional_uuid(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "none":
        return None
    try:
        return uuid.UUID(cleaned)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid UUID value: {value!r}") from exc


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


async def execute_knowledge_discover(
    *,
    knowledge_types: tuple[str, ...] | None = None,
    batch_size: int | None = None,
    max_batches: int | None = None,
    as_of: datetime | None = None,
) -> list[str]:
    """Discover eligible incremental knowledge items and return compact JSON batch payloads."""
    resolved_types, resolved_batch_size, resolved_max_batches, _ = validate_knowledge_execution_params(
        knowledge_types=knowledge_types,
        batch_size=batch_size,
        max_batches=max_batches,
    )
    try:
        async with db_session_mod.AsyncSessionLocal() as session:
            work_items = await discover_knowledge_work_items(
                session,
                knowledge_types=resolved_types,
                batch_size=resolved_batch_size,
                max_batches=resolved_max_batches,
                as_of=as_of,
            )
        batches = chunk_work_items_into_batches(
            work_items,
            resolved_batch_size,
            max_batches=resolved_max_batches,
        )
        serialized = serialize_work_batches(batches)
        logger.info(
            "Knowledge discovery completed: items=%d batches=%d",
            len(work_items),
            len(serialized),
        )
        return serialized
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_run_batch(
    *,
    batch_json: str | None = None,
    max_concurrency: int | None = None,
):
    """Execute one discovered batch of KnowledgeWorkItems."""
    raw_payload = batch_json if batch_json and batch_json.strip() else os.environ.get("CIP_KNOWLEDGE_BATCH_JSON", "")
    if not raw_payload.strip():
        raise ValueError("Batch payload is required via --batch-json or CIP_KNOWLEDGE_BATCH_JSON.")
    work_items = deserialize_work_batch(raw_payload)
    try:
        return await run_knowledge_batch(work_items, max_concurrency=max_concurrency)
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_incremental_run(
    *,
    knowledge_types: tuple[str, ...] | None = None,
    batch_size: int | None = None,
    max_batches: int | None = None,
    max_concurrency: int | None = None,
    as_of: datetime | None = None,
):
    """Execute discovery + batched incremental knowledge generation under one invocation."""
    try:
        return await run_incremental_knowledge_pipeline(
            knowledge_types=knowledge_types,
            batch_size=batch_size,
            max_batches=max_batches,
            max_concurrency=max_concurrency,
            as_of=as_of,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_reset_failed(
    *,
    point_id: uuid.UUID | None = None,
    knowledge_type: str | None = None,
    min_consecutive_failures: int = 1,
) -> int:
    """Reset consecutive failure budgets on failed knowledge items for operator recovery."""
    if min_consecutive_failures < 0:
        raise ValueError("--min-consecutive-failures must be >= 0")
    if knowledge_type is not None:
        KnowledgeType(knowledge_type)

    try:
        async with db_session_mod.AsyncSessionLocal() as session:
            reset_count = await reset_exhausted_knowledge_items(
                session,
                point_id=point_id,
                knowledge_type=knowledge_type,
                min_consecutive_failures=min_consecutive_failures,
            )
            await session.commit()
        logger.info("Operator recovery reset %d failed knowledge item(s).", reset_count)
        return reset_count
    finally:
        await db_session_mod.engine.dispose()


def _parse_bool_flag(value: str | bool) -> bool:
    return _parse_bool(value)


async def execute_knowledge_bootstrap(
    *,
    knowledge_types: tuple[str, ...] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    batch_size: int | None = None,
    max_batches: int | None = None,
    max_items: int | None = None,
    max_concurrency: int | None = None,
):
    """Execute manual historical AI knowledge bootstrap under workflow-level locking."""
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError(f"--start-date ({start_date}) must not be greater than --end-date ({end_date}).")
    try:
        return await run_ai_knowledge_bootstrap(
            knowledge_types=knowledge_types,
            start_date=start_date,
            end_date=end_date,
            batch_size=batch_size,
            max_batches=max_batches,
            max_items=max_items,
            max_concurrency=max_concurrency,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_reindex(
    *,
    reason: str = "version_mismatch",
    knowledge_types: tuple[str, ...] | None = None,
    point_ids: tuple[str, ...] | None = None,
    merchant_id: uuid.UUID | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    batch_size: int | None = None,
    max_batches: int | None = None,
    max_items: int | None = None,
    max_concurrency: int | None = None,
    resume_run_id: uuid.UUID | None = None,
    dry_run: bool = True,
    apply: bool = False,
):
    """Execute targeted or versioned knowledge re-indexing (dry-run by default)."""
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError(f"--start-date ({start_date}) must not be greater than --end-date ({end_date}).")
    try:
        return await run_knowledge_reindex(
            reason=reason,
            knowledge_types=knowledge_types,
            point_ids=point_ids,
            merchant_id=merchant_id,
            start_date=start_date,
            end_date=end_date,
            batch_size=batch_size,
            max_batches=max_batches,
            max_items=max_items,
            max_concurrency=max_concurrency,
            resume_run_id=resume_run_id,
            dry_run=dry_run,
            apply=apply,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_reconcile(
    *,
    knowledge_types: tuple[str, ...] | None = None,
    merchant_id: uuid.UUID | None = None,
    page_size: int = 100,
    max_concurrency: int | None = None,
    repair_missing: bool = False,
    repair_drift: bool = False,
    delete_orphans: bool = False,
    confirm_delete_orphans: bool = False,
    dry_run: bool = True,
    apply: bool = False,
):
    """Inspect and optionally reconcile PostgreSQL KPS against Qdrant (dry-run by default)."""
    try:
        return await reconcile_knowledge_corpus(
            knowledge_types=knowledge_types,
            merchant_id=merchant_id,
            page_size=page_size,
            max_concurrency=max_concurrency,
            repair_missing=repair_missing,
            repair_drift=repair_drift,
            delete_orphans=delete_orphans,
            confirm_delete_orphans=confirm_delete_orphans,
            dry_run=dry_run,
            apply=apply,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_migrate(
    *,
    migration_id: uuid.UUID | None = None,
    target_embedding_model: str | None = None,
    target_embedding_dimension: int | None = None,
    target_distance_metric: str = "Cosine",
    target_collection_name: str | None = None,
    reembed_only: bool = False,
    batch_size: int = 25,
    max_batches: int | None = None,
    max_items: int | None = None,
    max_concurrency: int | None = None,
    dry_run: bool = True,
    apply: bool = False,
):
    """Prepare or backfill a blue-green replacement Qdrant collection without auto-cutover."""
    try:
        return await run_knowledge_embedding_migration(
            migration_id=migration_id,
            target_embedding_model=target_embedding_model,
            target_embedding_dimension=target_embedding_dimension,
            target_distance_metric=target_distance_metric,
            target_collection_name=target_collection_name,
            reembed_only=reembed_only,
            batch_size=batch_size,
            max_batches=max_batches,
            max_items=max_items,
            max_concurrency=max_concurrency,
            dry_run=dry_run,
            apply=apply,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_migrate_cutover(
    *,
    migration_id: uuid.UUID,
    confirm_destructive: bool = False,
    dry_run: bool = True,
    apply: bool = False,
):
    """Explicitly promote a READY_FOR_CUTOVER migration via recoverable two-phase cutover."""
    try:
        return await cutover_knowledge_embedding_migration(
            migration_id=migration_id,
            confirm_destructive=confirm_destructive,
            dry_run=dry_run,
            apply=apply,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_migrate_rollback(
    *,
    migration_id: uuid.UUID,
    allow_post_cutover_loss: bool = False,
    dry_run: bool = True,
    apply: bool = False,
):
    """Safely roll back an embedding migration, restoring previous collection alias and ledger."""
    try:
        return await rollback_knowledge_embedding_migration(
            migration_id=migration_id,
            allow_post_cutover_loss=allow_post_cutover_loss,
            dry_run=dry_run,
            apply=apply,
        )
    finally:
        await db_session_mod.engine.dispose()


async def execute_knowledge_migrate_cleanup(
    *,
    migration_id: uuid.UUID,
    confirm_delete_previous: bool = False,
    dry_run: bool = True,
    apply: bool = False,
):
    """Delete an obsolete physical collection after cutover or rollback with explicit confirmation."""
    try:
        return await cleanup_knowledge_embedding_migration(
            migration_id=migration_id,
            confirm_delete_previous=confirm_delete_previous,
            dry_run=dry_run,
            apply=apply,
        )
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

    k_discover_parser = subparsers.add_parser(
        "knowledge-discover",
        help="Discover eligible incremental knowledge work batches and emit compact JSON on stdout.",
    )
    k_discover_parser.add_argument(
        "--knowledge-types",
        type=_parse_optional_csv,
        default=None,
        help="Optional comma-separated KnowledgeType values to filter discovery.",
    )
    k_discover_parser.add_argument(
        "--batch-size",
        type=_parse_optional_int,
        default=None,
        help="Items per batch (1..200).",
    )
    k_discover_parser.add_argument(
        "--max-batches",
        type=_parse_optional_int,
        default=None,
        help="Maximum batches per run (1..50).",
    )
    k_discover_parser.add_argument(
        "--as-of",
        type=_parse_optional_datetime,
        default=None,
        help="Optional ISO-8601 UTC evaluation timestamp.",
    )

    k_batch_parser = subparsers.add_parser(
        "knowledge-run-batch",
        help="Execute a serialized batch of knowledge work items.",
    )
    k_batch_parser.add_argument(
        "--batch-json",
        default=None,
        help="JSON batch array (defaults to CIP_KNOWLEDGE_BATCH_JSON env var).",
    )
    k_batch_parser.add_argument(
        "--max-concurrency",
        type=_parse_optional_int,
        default=None,
        help="Bounded concurrency within this batch (1..5).",
    )

    k_incr_parser = subparsers.add_parser(
        "knowledge-incremental-run",
        help="Run incremental knowledge discovery and execution in a single invocation.",
    )
    k_incr_parser.add_argument(
        "--knowledge-types",
        type=_parse_optional_csv,
        default=None,
        help="Optional comma-separated KnowledgeType values.",
    )
    k_incr_parser.add_argument(
        "--batch-size",
        type=_parse_optional_int,
        default=None,
        help="Items per batch (1..200).",
    )
    k_incr_parser.add_argument(
        "--max-batches",
        type=_parse_optional_int,
        default=None,
        help="Maximum batches per run (1..50).",
    )
    k_incr_parser.add_argument(
        "--max-concurrency",
        type=_parse_optional_int,
        default=None,
        help="Bounded concurrency per batch (1..5).",
    )
    k_incr_parser.add_argument(
        "--as-of",
        type=_parse_optional_datetime,
        default=None,
        help="Optional ISO-8601 UTC evaluation timestamp.",
    )

    k_reset_parser = subparsers.add_parser(
        "knowledge-reset-failed",
        help="Operator recovery: reset consecutive_failures on FAILED knowledge items.",
    )
    k_reset_parser.add_argument(
        "--point-id",
        type=_parse_optional_uuid,
        default=None,
        help="Optional specific knowledge point UUID to reset.",
    )
    k_reset_parser.add_argument(
        "--knowledge-type",
        choices=[kt.value for kt in KnowledgeType],
        default=None,
        help="Optional KnowledgeType filter.",
    )
    k_reset_parser.add_argument(
        "--min-consecutive-failures",
        type=int,
        default=1,
        help="Minimum consecutive_failures threshold to reset (default: 1; pass 0 to include systemic FAILED items).",
    )

    k_boot_parser = subparsers.add_parser(
        "knowledge-bootstrap",
        help="Execute historical AI knowledge bootstrap from settled deterministic state.",
    )
    k_boot_parser.add_argument(
        "--knowledge-types",
        type=_parse_optional_csv,
        default=None,
        help="Optional comma-separated KnowledgeType values.",
    )
    k_boot_parser.add_argument(
        "--start-date",
        type=_parse_optional_date,
        default=None,
        help="Optional inclusive UTC historical start date (YYYY-MM-DD).",
    )
    k_boot_parser.add_argument(
        "--end-date",
        type=_parse_optional_date,
        default=None,
        help="Optional inclusive UTC historical end date (YYYY-MM-DD).",
    )
    k_boot_parser.add_argument(
        "--batch-size",
        type=_parse_optional_int,
        default=None,
        help="Items per batch (1..200).",
    )
    k_boot_parser.add_argument(
        "--max-batches",
        type=_parse_optional_int,
        default=None,
        help="Optional maximum batches in this invocation (omit to drain eligible items).",
    )
    k_boot_parser.add_argument(
        "--max-items",
        type=_parse_optional_int,
        default=None,
        help="Optional maximum items to dispatch in this invocation.",
    )
    k_boot_parser.add_argument(
        "--max-concurrency",
        type=_parse_optional_int,
        default=None,
        help="Bounded concurrency per batch (1..5).",
    )

    # Unit 5.9 Maintenance Commands (dry-run by default)
    k_reindex_parser = subparsers.add_parser(
        "knowledge-reindex",
        help="Targeted or versioned knowledge re-indexing (dry-run by default unless --apply).",
    )
    k_reindex_parser.add_argument(
        "--reason",
        choices=list(VALID_REINDEX_REASONS),
        default="version_mismatch",
        help="Re-index reason filter.",
    )
    k_reindex_parser.add_argument(
        "--knowledge-types",
        type=_parse_optional_csv,
        default=None,
        help="Optional comma-separated KnowledgeType values.",
    )
    k_reindex_parser.add_argument(
        "--point-ids",
        type=_parse_optional_csv,
        default=None,
        help="Optional comma-separated point UUIDs.",
    )
    k_reindex_parser.add_argument(
        "--merchant-id",
        type=_parse_optional_uuid,
        default=None,
        help="Optional merchant UUID filter.",
    )
    k_reindex_parser.add_argument(
        "--start-date",
        type=_parse_optional_date,
        default=None,
        help="Optional inclusive UTC start date (YYYY-MM-DD).",
    )
    k_reindex_parser.add_argument(
        "--end-date",
        type=_parse_optional_date,
        default=None,
        help="Optional inclusive UTC end date (YYYY-MM-DD).",
    )
    k_reindex_parser.add_argument(
        "--batch-size",
        type=_parse_optional_int,
        default=None,
        help="Items per batch (1..200).",
    )
    k_reindex_parser.add_argument(
        "--max-batches",
        type=_parse_optional_int,
        default=None,
        help="Optional maximum batches in this invocation.",
    )
    k_reindex_parser.add_argument(
        "--max-items",
        type=_parse_optional_int,
        default=None,
        help="Optional maximum items in this invocation.",
    )
    k_reindex_parser.add_argument(
        "--max-concurrency",
        type=_parse_optional_int,
        default=None,
        help="Bounded concurrency per batch (1..5).",
    )
    k_reindex_parser.add_argument(
        "--resume-run-id",
        type=_parse_optional_uuid,
        default=None,
        help="Optional existing KnowledgeMaintenanceRun UUID to resume.",
    )
    k_reindex_parser.add_argument(
        "--dry-run",
        type=_parse_bool_flag,
        default=True,
        help="Preview eligible counts without executing (default: true).",
    )
    k_reindex_parser.add_argument(
        "--apply",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Execute mutations (required to leave dry-run mode).",
    )

    k_reconcile_parser = subparsers.add_parser(
        "knowledge-reconcile",
        help="Reconcile PostgreSQL KnowledgeProcessingState against Qdrant (dry-run by default).",
    )
    k_reconcile_parser.add_argument(
        "--knowledge-types",
        type=_parse_optional_csv,
        default=None,
        help="Optional comma-separated KnowledgeType values.",
    )
    k_reconcile_parser.add_argument(
        "--merchant-id",
        type=_parse_optional_uuid,
        default=None,
        help="Optional merchant UUID scope filter.",
    )
    k_reconcile_parser.add_argument(
        "--page-size",
        type=int,
        default=100,
        help="Bounded scan page size (1..500).",
    )
    k_reconcile_parser.add_argument(
        "--max-concurrency",
        type=_parse_optional_int,
        default=None,
        help="Bounded concurrency during repairs (1..5).",
    )
    k_reconcile_parser.add_argument(
        "--repair-missing",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Regenerate missing Qdrant points and sync untracked/recoverable states.",
    )
    k_reconcile_parser.add_argument(
        "--repair-drift",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Regenerate critical auth mismatches and metadata drift.",
    )
    k_reconcile_parser.add_argument(
        "--delete-orphans",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Delete confirmed genuine Qdrant orphans (requires --confirm-delete-orphans).",
    )
    k_reconcile_parser.add_argument(
        "--confirm-delete-orphans",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Explicit destructive confirmation for genuine orphan deletion.",
    )
    k_reconcile_parser.add_argument(
        "--dry-run",
        type=_parse_bool_flag,
        default=True,
        help="Report discrepancies only without mutating PG/Qdrant (default: true).",
    )
    k_reconcile_parser.add_argument(
        "--apply",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Apply requested reconciliation repairs/deletions.",
    )

    k_migrate_parser = subparsers.add_parser(
        "knowledge-migrate",
        help="Build/backfill a blue-green replacement Qdrant collection (dry-run by default).",
    )
    k_migrate_parser.add_argument(
        "--migration-id",
        type=_parse_optional_uuid,
        default=None,
        help="Existing KnowledgeMigrationRun UUID to resume.",
    )
    k_migrate_parser.add_argument(
        "--target-embedding-model",
        default=None,
        help="Target embedding model name.",
    )
    k_migrate_parser.add_argument(
        "--target-embedding-dimension",
        type=_parse_optional_int,
        default=None,
        help="Optional explicit target vector dimension.",
    )
    k_migrate_parser.add_argument(
        "--target-distance-metric",
        default="Cosine",
        help="Target Qdrant distance metric (Cosine, Dot, Euclid, Manhattan).",
    )
    k_migrate_parser.add_argument(
        "--target-collection-name",
        default=None,
        help="Optional explicit physical target collection name.",
    )
    k_migrate_parser.add_argument(
        "--reembed-only",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Reuse existing valid summaries without calling LLM; reject stale/mismatched items.",
    )
    k_migrate_parser.add_argument(
        "--batch-size",
        type=int,
        default=25,
        help="Items per batch (1..200).",
    )
    k_migrate_parser.add_argument(
        "--max-batches",
        type=_parse_optional_int,
        default=None,
        help="Optional maximum batches in this invocation.",
    )
    k_migrate_parser.add_argument(
        "--max-items",
        type=_parse_optional_int,
        default=None,
        help="Optional maximum items in this invocation.",
    )
    k_migrate_parser.add_argument(
        "--max-concurrency",
        type=_parse_optional_int,
        default=None,
        help="Bounded concurrency per batch (1..5).",
    )
    k_migrate_parser.add_argument(
        "--dry-run",
        type=_parse_bool_flag,
        default=True,
        help="Preview migration plan without mutating PG/Qdrant (default: true).",
    )
    k_migrate_parser.add_argument(
        "--apply",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Create/backfill replacement collection.",
    )

    k_cutover_parser = subparsers.add_parser(
        "knowledge-migrate-cutover",
        help="Explicitly cut over a READY_FOR_CUTOVER migration (dry-run by default).",
    )
    k_cutover_parser.add_argument(
        "--migration-id",
        required=True,
        type=uuid.UUID,
        help="Migration UUID to cut over.",
    )
    k_cutover_parser.add_argument(
        "--confirm-destructive",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Confirm verified backup + legacy physical collection deletion during first-time alias adoption.",
    )
    k_cutover_parser.add_argument(
        "--dry-run",
        type=_parse_bool_flag,
        default=True,
        help="Validate cutover readiness without mutating alias/ledger (default: true).",
    )
    k_cutover_parser.add_argument(
        "--apply",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Execute cutover.",
    )

    k_rollback_parser = subparsers.add_parser(
        "knowledge-migrate-rollback",
        help="Safely roll back an embedding migration (dry-run by default).",
    )
    k_rollback_parser.add_argument(
        "--migration-id",
        required=True,
        type=uuid.UUID,
        help="Migration UUID to roll back.",
    )
    k_rollback_parser.add_argument(
        "--allow-post-cutover-loss",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Explicitly allow rolling back even if post-cutover knowledge writes occurred.",
    )
    k_rollback_parser.add_argument(
        "--dry-run",
        type=_parse_bool_flag,
        default=True,
        help="Preview rollback impact without mutating alias/ledger (default: true).",
    )
    k_rollback_parser.add_argument(
        "--apply",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Execute rollback.",
    )

    k_cleanup_parser = subparsers.add_parser(
        "knowledge-migrate-cleanup",
        help="Delete obsolete physical collection after migration cutover/rollback (dry-run by default).",
    )
    k_cleanup_parser.add_argument(
        "--migration-id",
        required=True,
        type=uuid.UUID,
        help="Migration UUID to clean up.",
    )
    k_cleanup_parser.add_argument(
        "--confirm-delete-previous",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Explicit destructive confirmation to drop the obsolete physical collection.",
    )
    k_cleanup_parser.add_argument(
        "--dry-run",
        type=_parse_bool_flag,
        default=True,
        help="Preview obsolete collection deletion without deleting (default: true).",
    )
    k_cleanup_parser.add_argument(
        "--apply",
        nargs="?",
        const=True,
        type=_parse_bool_flag,
        default=False,
        help="Delete obsolete physical collection.",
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
        elif args.command == "knowledge-discover":
            batches = asyncio.run(
                execute_knowledge_discover(
                    knowledge_types=args.knowledge_types,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    as_of=args.as_of,
                )
            )
            print(json.dumps(batches, separators=(",", ":")))
        elif args.command == "knowledge-run-batch":
            summary = asyncio.run(
                execute_knowledge_run_batch(
                    batch_json=args.batch_json,
                    max_concurrency=args.max_concurrency,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-incremental-run":
            summaries = asyncio.run(
                execute_knowledge_incremental_run(
                    knowledge_types=args.knowledge_types,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    max_concurrency=args.max_concurrency,
                    as_of=args.as_of,
                )
            )
            print(json.dumps([s.model_dump(mode="json") for s in summaries]))
        elif args.command == "knowledge-reset-failed":
            count = asyncio.run(
                execute_knowledge_reset_failed(
                    point_id=args.point_id,
                    knowledge_type=args.knowledge_type,
                    min_consecutive_failures=args.min_consecutive_failures,
                )
            )
            print(json.dumps({"reset_count": count}))
        elif args.command == "knowledge-bootstrap":
            summary = asyncio.run(
                execute_knowledge_bootstrap(
                    knowledge_types=args.knowledge_types,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    max_items=args.max_items,
                    max_concurrency=args.max_concurrency,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-reindex":
            summary = asyncio.run(
                execute_knowledge_reindex(
                    reason=args.reason,
                    knowledge_types=args.knowledge_types,
                    point_ids=args.point_ids,
                    merchant_id=args.merchant_id,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    max_items=args.max_items,
                    max_concurrency=args.max_concurrency,
                    resume_run_id=args.resume_run_id,
                    dry_run=args.dry_run,
                    apply=args.apply,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-reconcile":
            summary = asyncio.run(
                execute_knowledge_reconcile(
                    knowledge_types=args.knowledge_types,
                    merchant_id=args.merchant_id,
                    page_size=args.page_size,
                    max_concurrency=args.max_concurrency,
                    repair_missing=args.repair_missing,
                    repair_drift=args.repair_drift,
                    delete_orphans=args.delete_orphans,
                    confirm_delete_orphans=args.confirm_delete_orphans,
                    dry_run=args.dry_run,
                    apply=args.apply,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-migrate":
            summary = asyncio.run(
                execute_knowledge_migrate(
                    migration_id=args.migration_id,
                    target_embedding_model=args.target_embedding_model,
                    target_embedding_dimension=args.target_embedding_dimension,
                    target_distance_metric=args.target_distance_metric,
                    target_collection_name=args.target_collection_name,
                    reembed_only=args.reembed_only,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    max_items=args.max_items,
                    max_concurrency=args.max_concurrency,
                    dry_run=args.dry_run,
                    apply=args.apply,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-migrate-cutover":
            summary = asyncio.run(
                execute_knowledge_migrate_cutover(
                    migration_id=args.migration_id,
                    confirm_destructive=args.confirm_destructive,
                    dry_run=args.dry_run,
                    apply=args.apply,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-migrate-rollback":
            summary = asyncio.run(
                execute_knowledge_migrate_rollback(
                    migration_id=args.migration_id,
                    allow_post_cutover_loss=args.allow_post_cutover_loss,
                    dry_run=args.dry_run,
                    apply=args.apply,
                )
            )
            print(summary.model_dump_json())
        elif args.command == "knowledge-migrate-cleanup":
            summary = asyncio.run(
                execute_knowledge_migrate_cleanup(
                    migration_id=args.migration_id,
                    confirm_delete_previous=args.confirm_delete_previous,
                    dry_run=args.dry_run,
                    apply=args.apply,
                )
            )
            print(summary.model_dump_json())
        return 0
    except Exception as exc:
        logger.error("Job command '%s' failed: %s", args.command, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
