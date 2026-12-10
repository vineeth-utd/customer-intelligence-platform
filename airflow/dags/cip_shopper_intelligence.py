from datetime import datetime, timedelta, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_shopper_intelligence",
    description="AF.4 incremental Shopper intelligence DAG: parallel Shopper Profile and Shopper Journey maintenance.",
    schedule="*/15 * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["shopper", "incremental", "deterministic", "af4"],
) as dag:
    refresh_shopper_profiles = BashOperator(
        task_id="refresh_shopper_profiles",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli incremental-run --target shopper_profile",
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )

    refresh_shopper_journeys = BashOperator(
        task_id="refresh_shopper_journeys",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli incremental-run --target shopper_journey",
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )
