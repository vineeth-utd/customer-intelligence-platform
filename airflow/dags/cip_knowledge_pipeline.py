from datetime import datetime, timedelta, timezone
import json
import os
import subprocess

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param, task

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_knowledge_pipeline",
    description=(
        "Unit 5.7 incremental AI knowledge discovery and generation DAG: "
        "discover_knowledge_batches >> process_knowledge_batch (mapped)."
    ),
    schedule="5,20,35,50 * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["knowledge", "ai", "incremental", "unit57"],
    params={
        "knowledge_types": Param(
            None,
            type=["null", "string"],
            description="Optional comma-separated knowledge types filter.",
        ),
        "batch_size": Param(
            25,
            type="integer",
            minimum=1,
            maximum=200,
            description="Maximum items per mapped batch (1..200).",
        ),
        "max_batches": Param(
            8,
            type="integer",
            minimum=1,
            maximum=50,
            description="Maximum mapped batches per DAG run (1..50).",
        ),
        "max_concurrency": Param(
            3,
            type="integer",
            minimum=1,
            maximum=5,
            description="Bounded item concurrency inside each batch (1..5).",
        ),
    },
) as dag:

    @task
    def discover_knowledge_batches(**context) -> list[dict[str, str]]:
        """Discover eligible knowledge work batches and return lightweight XCom env payloads."""
        params = context.get("params") or {}
        dag_run = context.get("dag_run")
        ref_dt = getattr(dag_run, "run_after", None) or getattr(dag_run, "logical_date", None)

        cmd = [
            BACKEND_PYTHON,
            "-m",
            "app.jobs.cli",
            "knowledge-discover",
            "--batch-size",
            str(params.get("batch_size", 25)),
            "--max-batches",
            str(params.get("max_batches", 8)),
        ]
        if params.get("knowledge_types"):
            cmd.extend(["--knowledge-types", str(params["knowledge_types"])])
        if ref_dt is not None:
            cmd.extend(["--as-of", ref_dt.isoformat()])

        proc = subprocess.run(
            cmd,
            cwd=BACKEND_DIR,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"knowledge-discover exited with code {proc.returncode}: {proc.stderr.strip()}"
            )

        raw_stdout = proc.stdout.strip()
        batches = json.loads(raw_stdout) if raw_stdout else []
        max_concurrency = str(params.get("max_concurrency", 3))
        return [
            {
                "CIP_KNOWLEDGE_BATCH_JSON": batch_json,
                "CIP_MAX_CONCURRENCY": max_concurrency,
            }
            for batch_json in batches
        ]

    batch_envs = discover_knowledge_batches()

    process_knowledge_batch = BashOperator.partial(
        task_id="process_knowledge_batch",
        bash_command=(
            f"{BACKEND_PYTHON} -m app.jobs.cli knowledge-run-batch "
            '--max-concurrency "${CIP_MAX_CONCURRENCY}"'
        ),
        append_env=True,
        cwd=BACKEND_DIR,
        max_active_tis_per_dag=1,
        retries=1,
        retry_delay=timedelta(minutes=5),
    ).expand(env=batch_envs)

    batch_envs >> process_knowledge_batch
