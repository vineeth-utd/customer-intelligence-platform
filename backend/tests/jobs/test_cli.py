from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import inspect
import json
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.config.settings import settings
from app.jobs.cli import main, verify_runtime
from app.schemas.knowledge import KnowledgeType, KnowledgeWorkItem
from app.services.knowledge_bootstrap import (
    KnowledgeBootstrapExecutionSummary,
    KnowledgeTypeStatusSummary,
)
from app.services.knowledge_incremental import (
    KnowledgeBatchExecutionSummary,
    SystemicKnowledgeBatchError,
)
from app.services.knowledge_maintenance import (
    KnowledgeMigrationSummary,
    KnowledgeReconciliationSummary,
    KnowledgeReindexSummary,
)


class _AsyncSessionCtx:
    def __init__(self, row: tuple[str, str]):
        self._row = row

    async def __aenter__(self):
        session = AsyncMock()
        result = MagicMock()
        result.one.return_value = self._row
        session.execute = AsyncMock(return_value=result)
        return session

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_verify_runtime_succeeds(monkeypatch):
    monkeypatch.setattr(settings, "postgres_db", "cip_db")

    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", return_value=_AsyncSessionCtx(("cip_db", "cip_user"))),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        await verify_runtime(attempt=1, simulate_failure=False)
        mock_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_verify_runtime_rejects_unexpected_database(monkeypatch):
    monkeypatch.setattr(settings, "postgres_db", "cip_db")

    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", return_value=_AsyncSessionCtx(("airflow_db", "airflow_user"))),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        with pytest.raises(RuntimeError, match="unexpected database 'airflow_db'"):
            await verify_runtime()
        mock_engine.dispose.assert_awaited_once()


def test_cli_controlled_retry_behavior(monkeypatch):
    monkeypatch.setattr(settings, "postgres_db", "cip_db")

    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", side_effect=[
            _AsyncSessionCtx(("cip_db", "cip_user")),
            _AsyncSessionCtx(("cip_db", "cip_user")),
        ]),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        exit_attempt_1 = main(["verify-runtime", "--attempt", "1", "--simulate-failure", "true"])
        exit_attempt_2 = main(["verify-runtime", "--attempt", "2", "--simulate-failure", "true"])

    assert exit_attempt_1 == 1
    assert exit_attempt_2 == 0


def test_cli_analytics_metrics_forwards_reference_time_and_empty_dates():
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.run_daily_metrics_range", new_callable=AsyncMock) as mock_metrics,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        mock_metrics.return_value = [date(2026, 12, 7), date(2026, 12, 8)]
        exit_code = main([
            "analytics-metrics",
            "--start-date",
            "",
            "--end-date",
            "",
            "--reference-time",
            "2026-12-08T23:59:50+00:00",
        ])

    assert exit_code == 0
    mock_metrics.assert_awaited_once_with(
        start_date=None,
        end_date=None,
        reference_time=datetime(2026, 12, 8, 23, 59, 50, tzinfo=timezone.utc),
    )
    mock_engine.dispose.assert_awaited_once()


def test_cli_analytics_metrics_explicit_dates():
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.run_daily_metrics_range", new_callable=AsyncMock) as mock_metrics,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        mock_metrics.return_value = [date(2026, 10, 1), date(2026, 10, 2)]
        exit_code = main([
            "analytics-metrics",
            "--start-date",
            "2026-10-01",
            "--end-date",
            "2026-10-02",
        ])

    assert exit_code == 0
    mock_metrics.assert_awaited_once_with(
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 2),
        reference_time=None,
    )


def test_cli_analytics_refresh_views():
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.run_refresh_aggregate_views", new_callable=AsyncMock) as mock_refresh,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        exit_code = main(["analytics-refresh-views"])

    assert exit_code == 0
    mock_refresh.assert_awaited_once_with()
    mock_engine.dispose.assert_awaited_once()


@pytest.mark.parametrize(
    "target",
    [
        "merchant_profile",
        "shopper_profile",
        "shopper_journey",
        "merchant_journey",
        "segment_membership",
        "merchant_health",
    ],
)
def test_cli_incremental_run_all_targets(target):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.run_incremental_target", new_callable=AsyncMock) as mock_run,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        exit_code = main(["incremental-run", "--target", target, "--batch-size", "50"])

    assert exit_code == 0
    mock_run.assert_awaited_once_with(target, batch_size=50)
    mock_engine.dispose.assert_awaited_once()


def test_cli_incremental_run_rejects_unknown_target():
    with pytest.raises(SystemExit) as exc_info:
        main(["incremental-run", "--target", "unknown_target"])
    assert exc_info.value.code == 2


def test_cli_historical_bootstrap_forwards_dates_and_as_of():
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.run_historical_bootstrap", new_callable=AsyncMock) as mock_bootstrap,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        exit_code = main([
            "historical-bootstrap",
            "--start-date",
            "2026-09-01",
            "--end-date",
            "2026-10-31",
            "--as-of",
            "2026-10-31T23:59:59Z",
        ])

    assert exit_code == 0
    mock_bootstrap.assert_awaited_once_with(
        start_date=date(2026, 9, 1),
        end_date=date(2026, 10, 31),
        as_of=datetime(2026, 10, 31, 23, 59, 59, tzinfo=timezone.utc),
    )
    mock_engine.dispose.assert_awaited_once()


def test_cli_historical_bootstrap_allows_empty_as_of():
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    with (
        patch("app.jobs.cli.run_historical_bootstrap", new_callable=AsyncMock) as mock_bootstrap,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        exit_code = main([
            "historical-bootstrap",
            "--start-date",
            "2026-09-01",
            "--end-date",
            "2026-10-31",
            "--as-of",
            "",
        ])

    assert exit_code == 0
    mock_bootstrap.assert_awaited_once_with(
        start_date=date(2026, 9, 1),
        end_date=date(2026, 10, 31),
        as_of=None,
    )
    mock_engine.dispose.assert_awaited_once()


@pytest.mark.parametrize(
    ("start_arg", "end_arg"),
    [
        ("", "2026-10-31"),
        ("2026-09-01", ""),
        ("2026-11-01", "2026-10-31"),
    ],
)
def test_cli_historical_bootstrap_rejects_invalid_dates(start_arg, end_arg):
    with patch("app.jobs.cli.run_historical_bootstrap", new_callable=AsyncMock) as mock_bootstrap:
        exit_code = main([
            "historical-bootstrap",
            "--start-date",
            start_arg,
            "--end-date",
            end_arg,
        ])

    assert exit_code == 1
    mock_bootstrap.assert_not_awaited()


def test_jobs_cli_does_not_import_apscheduler():
    import app.jobs.cli as cli_module

    source = inspect.getsource(cli_module)
    assert "apscheduler" not in source
    assert "app.scheduler" not in source


def test_cli_knowledge_discover_outputs_json_batches(capsys):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()

    @asynccontextmanager
    async def _fake_session_ctx():
        yield AsyncMock()

    pid = uuid.uuid4()
    item = KnowledgeWorkItem(
        knowledge_type=KnowledgeType.MERCHANT_SUMMARY,
        entity_id=pid,
        is_current=True,
    )

    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", return_value=_fake_session_ctx()),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
        patch("app.jobs.cli.discover_knowledge_work_items", new_callable=AsyncMock) as mock_discover,
    ):
        mock_discover.return_value = [item]
        exit_code = main([
            "knowledge-discover",
            "--knowledge-types",
            "merchant_summary",
            "--batch-size",
            "10",
            "--max-batches",
            "2",
        ])

    assert exit_code == 0
    out = capsys.readouterr().out.strip()
    batches = json.loads(out)
    assert len(batches) == 1
    decoded = json.loads(batches[0])
    assert decoded[0]["entity_id"] == str(pid)
    assert "summary" not in decoded[0]
    mock_engine.dispose.assert_awaited_once()


def test_cli_knowledge_run_batch_reads_env_and_respects_systemic_failure(monkeypatch):
    eid = uuid.uuid4()
    payload = json.dumps([{"knowledge_type": "merchant_summary", "entity_id": str(eid)}])
    monkeypatch.setenv("CIP_KNOWLEDGE_BATCH_JSON", payload)

    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()

    with (
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
        patch("app.jobs.cli.run_knowledge_batch", new_callable=AsyncMock) as mock_run,
    ):
        mock_run.return_value = KnowledgeBatchExecutionSummary(
            total_items=1,
            succeeded=1,
            failed=0,
            skipped_stale_or_fresh=0,
            skipped_locked=0,
            duration_seconds=0.1,
            point_ids=[str(eid)],
        )
        exit_code = main(["knowledge-run-batch", "--max-concurrency", "2"])

    assert exit_code == 0
    mock_run.assert_awaited_once()
    assert mock_run.await_args.kwargs["max_concurrency"] == 2
    assert mock_engine.dispose.await_count == 1

    with (
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
        patch(
            "app.jobs.cli.run_knowledge_batch",
            new_callable=AsyncMock,
            side_effect=SystemicKnowledgeBatchError("Redis down"),
        ),
    ):
        exit_fail = main(["knowledge-run-batch"])

    assert exit_fail == 1
    assert mock_engine.dispose.await_count == 2


def test_cli_knowledge_reset_failed_forwards_filters(capsys):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    mock_session = AsyncMock()

    @asynccontextmanager
    async def _fake_session_ctx():
        yield mock_session

    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", return_value=_fake_session_ctx()),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
        patch("app.jobs.cli.reset_exhausted_knowledge_items", new_callable=AsyncMock) as mock_reset,
    ):
        mock_reset.return_value = 3
        exit_code = main([
            "knowledge-reset-failed",
            "--knowledge-type",
            "merchant_summary",
            "--min-consecutive-failures",
            "5",
        ])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out.strip()) == {"reset_count": 3}
    mock_session.commit.assert_awaited_once()
    mock_engine.dispose.assert_awaited_once()


def test_cli_knowledge_rejects_excessive_concurrency():
    exit_code = main(["knowledge-run-batch", "--batch-json", "[]", "--max-concurrency", "10"])
    assert exit_code == 1


def test_cli_knowledge_reset_failed_allows_zero_and_rejects_negative(capsys):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    mock_session = AsyncMock()

    @asynccontextmanager
    async def _fake_session_ctx():
        yield mock_session

    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", return_value=_fake_session_ctx()),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
        patch("app.jobs.cli.reset_exhausted_knowledge_items", new_callable=AsyncMock) as mock_reset,
    ):
        mock_reset.return_value = 2
        exit_zero = main(["knowledge-reset-failed", "--min-consecutive-failures", "0"])

    assert exit_zero == 0
    assert json.loads(capsys.readouterr().out.strip()) == {"reset_count": 2}
    mock_reset.assert_awaited_once()
    assert mock_reset.call_args.kwargs["min_consecutive_failures"] == 0
    mock_session.commit.assert_awaited_once()
    mock_engine.dispose.assert_awaited_once()

    # Default remains 1 when omitted
    mock_engine_default = MagicMock()
    mock_engine_default.dispose = AsyncMock()
    mock_session_default = AsyncMock()

    @asynccontextmanager
    async def _fake_session_ctx_default():
        yield mock_session_default

    with (
        patch("app.jobs.cli.db_session_mod.AsyncSessionLocal", return_value=_fake_session_ctx_default()),
        patch("app.jobs.cli.db_session_mod.engine", mock_engine_default),
        patch("app.jobs.cli.reset_exhausted_knowledge_items", new_callable=AsyncMock) as mock_reset_default,
    ):
        mock_reset_default.return_value = 1
        exit_default = main(["knowledge-reset-failed"])

    assert exit_default == 0
    assert mock_reset_default.call_args.kwargs["min_consecutive_failures"] == 1

    # Negative value rejected cleanly
    assert main(["knowledge-reset-failed", "--min-consecutive-failures", "-1"]) == 1


def test_cli_knowledge_bootstrap_forwards_params_and_validates(capsys):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()

    expected_summary = KnowledgeBootstrapExecutionSummary(
        knowledge_types=["merchant_summary", "merchant_performance"],
        start_date=date(2026, 2, 1),
        end_date=date(2026, 3, 31),
        batches_executed=2,
        total_dispatched=4,
        succeeded=4,
        failed=0,
        skipped_stale_or_fresh=0,
        skipped_locked=0,
        discovery_exhausted=True,
        corpus_complete=True,
        stopped_reason="discovery_exhausted",
        succeeded_current_count=4,
        remaining_eligible_count=0,
        deferred_retry_count=0,
        exhausted_failed_count=0,
        processing_count=0,
        blocked_unready_count=0,
        per_type_status={
            "merchant_summary": KnowledgeTypeStatusSummary(
                succeeded_current_count=2,
                remaining_eligible_count=0,
                deferred_retry_count=0,
                exhausted_failed_count=0,
                processing_count=0,
                blocked_unready_count=0,
            )
        },
        duration_seconds=1.25,
    )

    with (
        patch("app.jobs.cli.run_ai_knowledge_bootstrap", new_callable=AsyncMock) as mock_boot,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        mock_boot.return_value = expected_summary
        exit_code = main([
            "knowledge-bootstrap",
            "--knowledge-types",
            "merchant_summary,merchant_performance",
            "--start-date",
            "2026-02-01",
            "--end-date",
            "2026-03-31",
            "--batch-size",
            "10",
            "--max-batches",
            "",
            "--max-items",
            "20",
            "--max-concurrency",
            "2",
        ])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["corpus_complete"] is True
    assert payload["stopped_reason"] == "discovery_exhausted"
    mock_boot.assert_awaited_once_with(
        knowledge_types=("merchant_summary", "merchant_performance"),
        start_date=date(2026, 2, 1),
        end_date=date(2026, 3, 31),
        batch_size=10,
        max_batches=None,
        max_items=20,
        max_concurrency=2,
    )
    mock_engine.dispose.assert_awaited_once()

    # Rejects start_date > end_date and excessive concurrency
    assert main(["knowledge-bootstrap", "--start-date", "2026-04-01", "--end-date", "2026-03-01"]) == 1
    assert main(["knowledge-bootstrap", "--max-concurrency", "10"]) == 1


def test_cli_knowledge_maintenance_reindex_and_reconcile(capsys):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()

    reindex_out = KnowledgeReindexSummary(
        dry_run=True,
        reason="version_mismatch",
        run_id=None,
        checkpoint_cutoff_at=None,
        knowledge_types=["merchant_summary"],
        active_schema_version=1,
        active_prompt_version="1.0",
        active_embedding_model="BAAI/bge-small-en-v1.5",
        batches_executed=0,
        candidate_count=2,
        total_dispatched=0,
        succeeded=0,
        failed=0,
        skipped_stale_or_fresh=0,
        skipped_locked=0,
        discovery_exhausted=False,
        corpus_complete=False,
        stopped_reason="dry_run",
        remaining_eligible_count=2,
        deferred_retry_count=0,
        exhausted_failed_count=0,
        processing_count=0,
        blocked_unready_count=0,
        point_ids=[],
        duration_seconds=0.05,
    )
    reconcile_out = KnowledgeReconciliationSummary(
        dry_run=True,
        collection_name="cip_knowledge",
        scanned_kps_count=5,
        scanned_qdrant_count=5,
        missing_point_ids=[],
        untracked_point_ids=[],
        recoverable_state_inconsistency_ids=[],
        metadata_drift_ids=[],
        critical_auth_mismatch_ids=[],
        genuine_orphan_ids=[],
        repaired_count=0,
        deleted_orphan_count=0,
        failed_repair_count=0,
        duration_seconds=0.03,
    )

    with (
        patch("app.jobs.cli.run_knowledge_reindex", new_callable=AsyncMock) as mock_reindex,
        patch("app.jobs.cli.reconcile_knowledge_corpus", new_callable=AsyncMock) as mock_reconcile,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        mock_reindex.return_value = reindex_out
        mock_reconcile.return_value = reconcile_out

        assert main(["knowledge-reindex", "--reason", "version_mismatch"]) == 0
        payload_r = json.loads(capsys.readouterr().out.strip())
        assert payload_r["dry_run"] is True
        assert mock_reindex.await_args.kwargs["apply"] is False

        assert main(["knowledge-reconcile", "--delete-orphans", "--confirm-delete-orphans", "--apply"]) == 0
        payload_rec = json.loads(capsys.readouterr().out.strip())
        assert payload_rec["collection_name"] == "cip_knowledge"
        assert mock_reconcile.await_args.kwargs["apply"] is True
        assert mock_reconcile.await_args.kwargs["confirm_delete_orphans"] is True

    assert main(["knowledge-reindex", "--start-date", "2026-05-01", "--end-date", "2026-04-01"]) == 1


def test_cli_knowledge_maintenance_migration_commands(capsys):
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    mig_id = uuid.uuid4()

    mig_out = KnowledgeMigrationSummary(
        dry_run=True,
        migration_id=str(mig_id),
        alias_name="cip_knowledge",
        source_collection="cip_knowledge",
        target_collection="cip_knowledge__mig_test",
        previous_collection_backup=None,
        target_embedding_model="fake-128",
        target_embedding_dimension=128,
        target_distance_metric="Cosine",
        target_schema_version=1,
        target_prompt_version="1.0",
        status="DRY_RUN_PREVIEW",
        total_items=2,
        pending_count=2,
        succeeded_count=0,
        failed_count=0,
        reembedded_in_run=0,
        regenerated_in_run=0,
        stale_source_count=0,
        orphan_count=0,
        duration_seconds=0.01,
    )

    with (
        patch("app.jobs.cli.run_knowledge_embedding_migration", new_callable=AsyncMock) as mock_mig,
        patch("app.jobs.cli.cutover_knowledge_embedding_migration", new_callable=AsyncMock) as mock_cut,
        patch("app.jobs.cli.rollback_knowledge_embedding_migration", new_callable=AsyncMock) as mock_rb,
        patch("app.jobs.cli.cleanup_knowledge_embedding_migration", new_callable=AsyncMock) as mock_cln,
        patch("app.jobs.cli.db_session_mod.engine", mock_engine),
    ):
        mock_mig.return_value = mig_out
        mock_cut.return_value = mig_out
        mock_rb.return_value = mig_out
        mock_cln.return_value = mig_out

        assert main(["knowledge-migrate", "--target-embedding-model", "fake-128", "--reembed-only"]) == 0
        capsys.readouterr()
        assert mock_mig.await_args.kwargs["apply"] is False
        assert mock_mig.await_args.kwargs["reembed_only"] is True

        assert main(["knowledge-migrate-cutover", "--migration-id", str(mig_id), "--confirm-destructive", "--apply"]) == 0
        capsys.readouterr()
        assert mock_cut.await_args.kwargs["confirm_destructive"] is True
        assert mock_cut.await_args.kwargs["apply"] is True

        assert main(["knowledge-migrate-rollback", "--migration-id", str(mig_id), "--allow-post-cutover-loss", "--apply"]) == 0
        capsys.readouterr()
        assert mock_rb.await_args.kwargs["allow_post_cutover_loss"] is True

        assert main(["knowledge-migrate-cleanup", "--migration-id", str(mig_id), "--confirm-delete-previous", "--apply"]) == 0
        capsys.readouterr()
        assert mock_cln.await_args.kwargs["confirm_delete_previous"] is True
