from datetime import datetime, timedelta, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_verification",
    description="AF.2 verification DAG validating Airflow 3 LocalExecutor, isolated Python 3.14 CLI adapter, and retry behavior.",
    schedule=None,
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["verification", "af2"],
    params={
        "simulate_transient_failure": Param(
            False,
            type="boolean",
            description="When true, attempt 1 fails deterministically and attempt 2 succeeds to verify Airflow retries.",
        ),
    },
) as dag:
    check_backend_runtime = BashOperator(
        task_id="check_backend_runtime",
        bash_command=f"{BACKEND_PYTHON} -m app.jobs.cli verify-runtime",
        cwd=BACKEND_DIR,
    )

    controlled_retry_check = BashOperator(
        task_id="controlled_retry_check",
        bash_command=(
            f"{BACKEND_PYTHON} -m app.jobs.cli verify-runtime "
            '--attempt "${CIP_ATTEMPT}" '
            '--simulate-failure "${CIP_SIMULATE_FAILURE}"'
        ),
        env={
            "CIP_ATTEMPT": "{{ ti.try_number }}",
            "CIP_SIMULATE_FAILURE": "{{ params.simulate_transient_failure }}",
        },
        append_env=True,
        cwd=BACKEND_DIR,
        retries=1,
        retry_delay=timedelta(seconds=5),
    )

    verify_dependency_completion = BashOperator(
        task_id="verify_dependency_completion",
        bash_command=(
            f"{BACKEND_PYTHON} -c "
            "\"import sys; print('AF.2 downstream task verified on Python', sys.version.split()[0])\""
        ),
        cwd=BACKEND_DIR,
    )

    check_backend_runtime >> controlled_retry_check >> verify_dependency_completion
