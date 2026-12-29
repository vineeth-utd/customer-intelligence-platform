from datetime import datetime, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_knowledge_bootstrap",
    description=(
        "Unit 5.8 manual, parameterized, workflow-locked historical AI knowledge bootstrap DAG "
        "invoking app.services.knowledge_bootstrap.run_ai_knowledge_bootstrap."
    ),
    schedule=None,
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["knowledge", "ai", "bootstrap", "historical", "unit58"],
    params={
        "knowledge_types": Param(
            None,
            type=["null", "string"],
            description="Optional comma-separated KnowledgeType values.",
        ),
        "start_date": Param(
            None,
            type=["null", "string"],
            description="Optional inclusive UTC historical start date (YYYY-MM-DD).",
        ),
        "end_date": Param(
            None,
            type=["null", "string"],
            description="Optional inclusive UTC historical end date (YYYY-MM-DD).",
        ),
        "batch_size": Param(
            25,
            type="integer",
            minimum=1,
            maximum=200,
            description="Maximum items per batch (1..200).",
        ),
        "max_batches": Param(
            None,
            type=["null", "integer"],
            minimum=1,
            description="Optional maximum batches per invocation; leave null to drain all eligible work.",
        ),
        "max_items": Param(
            None,
            type=["null", "integer"],
            minimum=1,
            description="Optional maximum items per invocation.",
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
    run_ai_knowledge_bootstrap = BashOperator(
        task_id="run_ai_knowledge_bootstrap",
        bash_command=(
            f"{BACKEND_PYTHON} -m app.jobs.cli knowledge-bootstrap "
            '--knowledge-types "${CIP_KNOWLEDGE_TYPES}" '
            '--start-date "${CIP_START_DATE}" '
            '--end-date "${CIP_END_DATE}" '
            '--batch-size "${CIP_BATCH_SIZE}" '
            '--max-batches "${CIP_MAX_BATCHES}" '
            '--max-items "${CIP_MAX_ITEMS}" '
            '--max-concurrency "${CIP_MAX_CONCURRENCY}"'
        ),
        env={
            "CIP_KNOWLEDGE_TYPES": "{{ params.knowledge_types or '' }}",
            "CIP_START_DATE": "{{ params.start_date or '' }}",
            "CIP_END_DATE": "{{ params.end_date or '' }}",
            "CIP_BATCH_SIZE": "{{ params.batch_size }}",
            "CIP_MAX_BATCHES": "{{ '' if params.max_batches is none else params.max_batches }}",
            "CIP_MAX_ITEMS": "{{ '' if params.max_items is none else params.max_items }}",
            "CIP_MAX_CONCURRENCY": "{{ params.max_concurrency }}",
        },
        append_env=True,
        cwd=BACKEND_DIR,
        retries=0,
    )
