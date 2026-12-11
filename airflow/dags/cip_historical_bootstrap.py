from datetime import datetime, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_historical_bootstrap",
    description=(
        "AF.6 manual, parameterized, exclusive deterministic historical bootstrap DAG "
        "invoking app.services.bootstrap.run_historical_bootstrap."
    ),
    schedule=None,
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["bootstrap", "historical", "deterministic", "af6"],
    params={
        "start_date": Param(
            None,
            type=["null", "string"],
            description="Required inclusive UTC start date (YYYY-MM-DD).",
        ),
        "end_date": Param(
            None,
            type=["null", "string"],
            description="Required inclusive UTC end date (YYYY-MM-DD).",
        ),
        "as_of": Param(
            None,
            type=["null", "string"],
            description="Optional ISO-8601 UTC evaluation timestamp; defaults to end of end_date.",
        ),
    },
) as dag:
    run_historical_bootstrap = BashOperator(
        task_id="run_historical_bootstrap",
        bash_command=(
            f"{BACKEND_PYTHON} -m app.jobs.cli historical-bootstrap "
            '--start-date "${CIP_START_DATE}" '
            '--end-date "${CIP_END_DATE}" '
            '--as-of "${CIP_AS_OF}"'
        ),
        env={
            "CIP_START_DATE": "{{ params.start_date or '' }}",
            "CIP_END_DATE": "{{ params.end_date or '' }}",
            "CIP_AS_OF": "{{ params.as_of or '' }}",
        },
        append_env=True,
        cwd=BACKEND_DIR,
        retries=0,
    )
