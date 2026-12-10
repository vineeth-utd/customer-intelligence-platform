"""Unit tests for analytics range backfill and date validation."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.config.settings import settings
from app.services.analytics import run_analytics_pipeline


@pytest.mark.asyncio
async def test_analytics_job_rejects_inverted_dates():
    with pytest.raises(ValueError, match="start_date .* must not be greater than end_date"):
        await run_analytics_pipeline(
            start_date=date(2026, 10, 15),
            end_date=date(2026, 10, 10),
            acquire_lock=False,
        )


@pytest.mark.asyncio
async def test_analytics_job_rejects_single_date():
    with pytest.raises(ValueError, match="Both start_date and end_date must be provided"):
        await run_analytics_pipeline(start_date=date(2026, 10, 10), end_date=None, acquire_lock=False)

    with pytest.raises(ValueError, match="Both start_date and end_date must be provided"):
        await run_analytics_pipeline(start_date=None, end_date=date(2026, 10, 10), acquire_lock=False)


@pytest.mark.asyncio
async def test_analytics_job_computes_ascending_date_sequence():
    start = date(2026, 9, 1)
    end = date(2026, 9, 5)

    computed_dates = []

    async def mock_generate(session, metric_date):
        computed_dates.append(metric_date)

    with (
        patch("app.services.analytics.generate_daily_metrics", side_effect=mock_generate),
        patch("app.services.analytics.refresh_aggregate_views", new_callable=AsyncMock) as mock_refresh,
        patch("app.services.analytics.db_session_mod.AsyncSessionLocal") as mock_session_local,
    ):
        mock_session = AsyncMock()
        mock_session_local.return_value.__aenter__.return_value = mock_session

        await run_analytics_pipeline(start_date=start, end_date=end, acquire_lock=False)

        assert computed_dates == [
            date(2026, 9, 1),
            date(2026, 9, 2),
            date(2026, 9, 3),
            date(2026, 9, 4),
            date(2026, 9, 5),
        ]
        assert mock_refresh.called
        assert mock_session.commit.call_count == 5


@pytest.mark.asyncio
@patch("app.services.analytics._analytics_lock_context")
@patch("app.services.analytics.refresh_aggregate_views")
@patch("app.services.analytics.generate_daily_metrics")
@patch("app.services.analytics.db_session_mod.AsyncSessionLocal")
async def test_run_analytics_pipeline_mocked_success(
    mock_session_maker, mock_generate, mock_refresh, mock_lock, monkeypatch
):
    monkeypatch.setattr(settings, "analytics_job_lookback_days", 1)
    mock_session = AsyncMock()
    mock_session_maker.return_value.__aenter__.return_value = mock_session
    mock_session_maker.return_value.__aexit__.return_value = None
    mock_lock.return_value.__aenter__.return_value = None
    mock_lock.return_value.__aexit__.return_value = None

    reference_time = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    await run_analytics_pipeline(reference_time=reference_time)

    expected_dates = [
        (reference_time - timedelta(days=1)).date(),
        reference_time.date(),
    ]
    assert mock_generate.call_count == 2
    actual_dates = [call[0][1] for call in mock_generate.call_args_list]
    assert actual_dates == expected_dates
    assert mock_session.commit.call_count == 2
    assert mock_refresh.call_count == 1
    assert mock_refresh.call_args[0][0] == mock_session


@pytest.mark.asyncio
@patch("app.services.analytics._analytics_lock_context")
@patch("app.services.analytics.refresh_aggregate_views")
@patch("app.services.analytics.generate_daily_metrics")
@patch("app.services.analytics.db_session_mod.AsyncSessionLocal")
async def test_run_analytics_pipeline_mocked_failure(
    mock_session_maker, mock_generate, mock_refresh, mock_lock, monkeypatch
):
    monkeypatch.setattr(settings, "analytics_job_lookback_days", 1)
    mock_session = AsyncMock()
    mock_session_maker.return_value.__aenter__.return_value = mock_session
    mock_session_maker.return_value.__aexit__.return_value = None
    mock_lock.return_value.__aenter__.return_value = None
    mock_lock.return_value.__aexit__.return_value = None

    mock_generate.side_effect = Exception("Database error")

    with pytest.raises(Exception, match="Database error"):
        await run_analytics_pipeline()

    assert mock_generate.call_count == 1
    mock_refresh.assert_not_called()
