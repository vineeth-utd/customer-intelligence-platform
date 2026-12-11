from datetime import date, datetime, timezone
import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.settings import settings
from app.jobs.cli import main, verify_runtime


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
