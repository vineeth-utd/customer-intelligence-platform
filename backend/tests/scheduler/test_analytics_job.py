from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from apscheduler.triggers.cron import CronTrigger
import pytest

from app.config.settings import settings
from app.scheduler.analytics_job import run_analytics_job
from app.scheduler.main import scheduler, setup_scheduler


@pytest.fixture
def mock_settings(monkeypatch):
    monkeypatch.setattr(settings, "analytics_job_lookback_days", 1)
    monkeypatch.setattr(settings, "enable_background_scheduler", True)
    return settings


@pytest.mark.asyncio
@patch("app.services.analytics._analytics_lock_context")
@patch("app.services.analytics.refresh_aggregate_views")
@patch("app.services.analytics.generate_daily_metrics")
@patch("app.services.analytics.db_session_mod.AsyncSessionLocal")
async def test_run_analytics_job_success(
    mock_session_maker, mock_generate, mock_refresh, mock_lock, mock_settings
):
    mock_session = AsyncMock()
    mock_session_maker.return_value.__aenter__.return_value = mock_session
    mock_session_maker.return_value.__aexit__.return_value = None
    mock_lock.return_value.__aenter__.return_value = None
    mock_lock.return_value.__aexit__.return_value = None

    await run_analytics_job()

    now_utc = datetime.now(timezone.utc)
    expected_dates = [
        (now_utc - timedelta(days=1)).date(),
        now_utc.date(),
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
async def test_run_analytics_job_failure(
    mock_session_maker, mock_generate, mock_refresh, mock_lock, mock_settings
):
    mock_session = AsyncMock()
    mock_session_maker.return_value.__aenter__.return_value = mock_session
    mock_session_maker.return_value.__aexit__.return_value = None
    mock_lock.return_value.__aenter__.return_value = None
    mock_lock.return_value.__aexit__.return_value = None

    mock_generate.side_effect = Exception("Database error")

    with pytest.raises(Exception, match="Database error"):
        await run_analytics_job()

    assert mock_generate.call_count == 1
    mock_refresh.assert_not_called()


@patch("app.scheduler.main.scheduler.start")
def test_scheduler_registration_post_af4_cutover(mock_start, mock_settings, monkeypatch):
    monkeypatch.setattr(settings, "enable_analytics_scheduler_job", False)
    monkeypatch.setattr(settings, "enable_merchant_profile_scheduler_job", False)
    monkeypatch.setattr(settings, "enable_shopper_profile_scheduler_job", False)
    monkeypatch.setattr(settings, "enable_shopper_journey_scheduler_job", False)
    monkeypatch.setattr(settings, "enable_merchant_journey_scheduler_job", False)
    scheduler.remove_all_jobs()

    setup_scheduler()

    jobs = scheduler.get_jobs()
    assert len(jobs) == 2
    for disabled_id in (
        "analytics_job",
        "merchant_profile_job",
        "shopper_profile_job",
        "shopper_journey_job",
        "merchant_journey_job",
    ):
        assert scheduler.get_job(disabled_id) is None

    for job_id in (
        "shopper_segment_membership_job",
        "merchant_health_job",
    ):
        job = scheduler.get_job(job_id)
        assert job is not None
        assert job.max_instances == 1

    mock_start.assert_called_once()
    scheduler.remove_all_jobs()


@patch("app.scheduler.main.scheduler.start")
def test_scheduler_registration_with_all_rollback_flags_enabled(mock_start, mock_settings, monkeypatch):
    monkeypatch.setattr(settings, "enable_analytics_scheduler_job", True)
    monkeypatch.setattr(settings, "enable_merchant_profile_scheduler_job", True)
    monkeypatch.setattr(settings, "enable_shopper_profile_scheduler_job", True)
    monkeypatch.setattr(settings, "enable_shopper_journey_scheduler_job", True)
    monkeypatch.setattr(settings, "enable_merchant_journey_scheduler_job", True)
    scheduler.remove_all_jobs()

    setup_scheduler()

    jobs = scheduler.get_jobs()
    assert len(jobs) == 7

    analytics_job = scheduler.get_job("analytics_job")
    assert analytics_job is not None
    assert analytics_job.max_instances == 1
    assert analytics_job.coalesce is True
    assert isinstance(analytics_job.trigger, CronTrigger)

    for job_id in (
        "merchant_profile_job",
        "shopper_profile_job",
        "shopper_journey_job",
        "merchant_journey_job",
        "shopper_segment_membership_job",
        "merchant_health_job",
    ):
        assert scheduler.get_job(job_id) is not None

    mock_start.assert_called_once()
    scheduler.remove_all_jobs()
