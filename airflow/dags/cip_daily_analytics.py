from datetime import datetime, timedelta, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_daily_analytics",
    description="AF.3 deterministic daily analytics DAG: daily metrics generation followed by materialized view refresh.",
    schedule="15 * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["analytics", "deterministic", "af3"],
    params={
        "start_date": Param(
            None,
            type=["null", "string"],
            description="Optional inclusive UTC start date (YYYY-MM-DD). Must be paired with end_date.",
        ),
        "end_date": Param(
            None,
            type=["null", "string"],
            description="Optional inclusive UTC end date (YYYY-MM-DD). Must be paired with start_date.",
        ),
    },
) as dag:
    generate_daily_metrics = BashOperator(
        task_id="generate_daily_metrics",
        bash_command=(
            f"{BACKEND_PYTHON} -m app.jobs.cli analytics-metrics "
            '--start-date "${CIP_START_DATE}" '
            '--end-date "${CIP_END_DATE}" '
            '--reference-time "${CIP_REFERENCE_TIME}"'
        ),
        env={
            "CIP_START_DATE": "{{ params.start_date or '' }}",
            "CIP_END_DATE": "{{ params.end_date or '' }}",
            "CIP_REFERENCE_TIME": (
                "{{ (dag_run.run_after or dag_run.logical_date).isoformat() "
                "if (dag_run.run_after or dag_run.logical_date) else '' }}"
            ),
        },
        append_env=True,
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )

    refresh_aggregate_views = BashOperator(
        task_id="refresh_aggregate_views",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli analytics-refresh-views",
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )

    generate_daily_metrics >> refresh_aggregate_views
