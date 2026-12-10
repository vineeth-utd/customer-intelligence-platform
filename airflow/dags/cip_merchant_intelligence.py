from datetime import datetime, timedelta, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_merchant_intelligence",
    description="AF.5 incremental Merchant intelligence DAG: Merchant Profile + Merchant Journey -> Merchant Health.",
    schedule="*/15 * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["merchant", "incremental", "deterministic", "af5"],
) as dag:
    refresh_merchant_profiles = BashOperator(
        task_id="refresh_merchant_profiles",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli incremental-run --target merchant_profile",
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )

    refresh_merchant_journeys = BashOperator(
        task_id="refresh_merchant_journeys",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli incremental-run --target merchant_journey",
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )

    refresh_merchant_health = BashOperator(
        task_id="refresh_merchant_health",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli incremental-run --target merchant_health",
        cwd=BACKEND_DIR,
        retries=2,
        retry_delay=timedelta(minutes=2),
    )

    [refresh_merchant_profiles, refresh_merchant_journeys] >> refresh_merchant_health
