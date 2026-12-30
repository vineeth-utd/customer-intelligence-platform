from datetime import datetime, timezone

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param

BACKEND_PYTHON = "/opt/cip-backend/.venv/bin/python"
BACKEND_DIR = "/opt/cip-backend"

with DAG(
    dag_id="cip_knowledge_maintenance",
    description=(
        "Unit 5.9 manual, workflow-locked knowledge maintenance DAG supporting dry-run-first "
        "reindex, reconciliation, and blue-green embedding migration lifecycle."
    ),
    schedule=None,
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["knowledge", "ai", "maintenance", "reconcile", "migration", "unit59"],
    params={
        "mode": Param(
            "reconcile",
            type="string",
            enum=[
                "reindex",
                "reconcile",
                "migrate",
                "migrate_cutover",
                "migrate_rollback",
                "migrate_cleanup",
            ],
            description="Maintenance operation to execute (default: reconcile).",
        ),
        "apply": Param(
            False,
            type="boolean",
            description="Set true to execute mutations; false runs read-only dry-run.",
        ),
        "reason": Param(
            "version_mismatch",
            type="string",
            enum=[
                "version_mismatch",
                "embedding",
                "schema",
                "prompt",
                "force",
                "historical_correction",
            ],
            description="Re-index reason (when mode=reindex).",
        ),
        "knowledge_types": Param(
            None,
            type=["null", "string"],
            description="Optional comma-separated KnowledgeType values.",
        ),
        "merchant_id": Param(
            None,
            type=["null", "string"],
            description="Optional merchant UUID filter.",
        ),
        "start_date": Param(
            None,
            type=["null", "string"],
            description="Optional inclusive UTC start date (YYYY-MM-DD).",
        ),
        "end_date": Param(
            None,
            type=["null", "string"],
            description="Optional inclusive UTC end date (YYYY-MM-DD).",
        ),
        "point_ids": Param(
            None,
            type=["null", "string"],
            description="Optional comma-separated point UUIDs (reindex mode).",
        ),
        "resume_run_id": Param(
            None,
            type=["null", "string"],
            description="Optional KnowledgeMaintenanceRun UUID to resume (reindex mode).",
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
            description="Optional maximum batches per invocation.",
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
        "repair_missing": Param(
            False,
            type="boolean",
            description="Reconcile: repair missing Qdrant points and untracked/recoverable ledger entries.",
        ),
        "repair_drift": Param(
            False,
            type="boolean",
            description="Reconcile: repair critical authorization mismatches and metadata drift.",
        ),
        "delete_orphans": Param(
            False,
            type="boolean",
            description="Reconcile: delete confirmed genuine Qdrant orphans.",
        ),
        "confirm_delete_orphans": Param(
            False,
            type="boolean",
            description="Reconcile: explicit confirmation required to delete genuine orphans.",
        ),
        "migration_id": Param(
            None,
            type=["null", "string"],
            description="KnowledgeMigrationRun UUID for migrate/cutover/rollback/cleanup.",
        ),
        "target_embedding_model": Param(
            None,
            type=["null", "string"],
            description="Target embedding model for migrate mode.",
        ),
        "target_embedding_dimension": Param(
            None,
            type=["null", "integer"],
            minimum=1,
            description="Optional target embedding dimension for migrate mode.",
        ),
        "target_distance_metric": Param(
            "Cosine",
            type="string",
            enum=["Cosine", "Dot", "Euclid", "Manhattan"],
            description="Target Qdrant distance metric for migrate mode.",
        ),
        "reembed_only": Param(
            False,
            type="boolean",
            description="Migrate: re-embed valid summaries without calling LLM.",
        ),
        "confirm_destructive": Param(
            False,
            type="boolean",
            description="Cutover: confirm backup + legacy physical collection deletion.",
        ),
        "allow_post_cutover_loss": Param(
            False,
            type="boolean",
            description="Rollback: override refusal if post-cutover writes occurred.",
        ),
        "confirm_delete_previous": Param(
            False,
            type="boolean",
            description="Cleanup: confirm dropping obsolete physical collection.",
        ),
    },
) as dag:
    run_knowledge_maintenance = BashOperator(
        task_id="run_knowledge_maintenance",
        bash_command="""
set -euo pipefail
case "${CIP_MAINT_MODE}" in
  reindex)
    exec """ + BACKEND_PYTHON + """ -m app.jobs.cli knowledge-reindex \
      --reason "${CIP_REASON}" \
      --knowledge-types "${CIP_KNOWLEDGE_TYPES}" \
      --point-ids "${CIP_POINT_IDS}" \
      --merchant-id "${CIP_MERCHANT_ID}" \
      --start-date "${CIP_START_DATE}" \
      --end-date "${CIP_END_DATE}" \
      --batch-size "${CIP_BATCH_SIZE}" \
      --max-batches "${CIP_MAX_BATCHES}" \
      --max-items "${CIP_MAX_ITEMS}" \
      --max-concurrency "${CIP_MAX_CONCURRENCY}" \
      --resume-run-id "${CIP_RESUME_RUN_ID}" \
      --apply "${CIP_APPLY}"
    ;;
  reconcile)
    exec """ + BACKEND_PYTHON + """ -m app.jobs.cli knowledge-reconcile \
      --knowledge-types "${CIP_KNOWLEDGE_TYPES}" \
      --merchant-id "${CIP_MERCHANT_ID}" \
      --max-concurrency "${CIP_MAX_CONCURRENCY}" \
      --repair-missing "${CIP_REPAIR_MISSING}" \
      --repair-drift "${CIP_REPAIR_DRIFT}" \
      --delete-orphans "${CIP_DELETE_ORPHANS}" \
      --confirm-delete-orphans "${CIP_CONFIRM_DELETE_ORPHANS}" \
      --apply "${CIP_APPLY}"
    ;;
  migrate)
    exec """ + BACKEND_PYTHON + """ -m app.jobs.cli knowledge-migrate \
      --migration-id "${CIP_MIGRATION_ID}" \
      --target-embedding-model "${CIP_TARGET_EMBEDDING_MODEL}" \
      --target-embedding-dimension "${CIP_TARGET_EMBEDDING_DIMENSION}" \
      --target-distance-metric "${CIP_TARGET_DISTANCE_METRIC}" \
      --reembed-only "${CIP_REEMBED_ONLY}" \
      --batch-size "${CIP_BATCH_SIZE}" \
      --max-batches "${CIP_MAX_BATCHES}" \
      --max-items "${CIP_MAX_ITEMS}" \
      --max-concurrency "${CIP_MAX_CONCURRENCY}" \
      --apply "${CIP_APPLY}"
    ;;
  migrate_cutover)
    exec """ + BACKEND_PYTHON + """ -m app.jobs.cli knowledge-migrate-cutover \
      --migration-id "${CIP_MIGRATION_ID}" \
      --confirm-destructive "${CIP_CONFIRM_DESTRUCTIVE}" \
      --apply "${CIP_APPLY}"
    ;;
  migrate_rollback)
    exec """ + BACKEND_PYTHON + """ -m app.jobs.cli knowledge-migrate-rollback \
      --migration-id "${CIP_MIGRATION_ID}" \
      --allow-post-cutover-loss "${CIP_ALLOW_POST_CUTOVER_LOSS}" \
      --apply "${CIP_APPLY}"
    ;;
  migrate_cleanup)
    exec """ + BACKEND_PYTHON + """ -m app.jobs.cli knowledge-migrate-cleanup \
      --migration-id "${CIP_MIGRATION_ID}" \
      --confirm-delete-previous "${CIP_CONFIRM_DELETE_PREVIOUS}" \
      --apply "${CIP_APPLY}"
    ;;
  *)
    echo "Unsupported CIP_MAINT_MODE: ${CIP_MAINT_MODE}" >&2
    exit 1
    ;;
esac
""",
        env={
            "CIP_MAINT_MODE": "{{ params.mode }}",
            "CIP_APPLY": "{{ params.apply | lower }}",
            "CIP_REASON": "{{ params.reason }}",
            "CIP_KNOWLEDGE_TYPES": "{{ params.knowledge_types or '' }}",
            "CIP_POINT_IDS": "{{ params.point_ids or '' }}",
            "CIP_MERCHANT_ID": "{{ params.merchant_id or '' }}",
            "CIP_START_DATE": "{{ params.start_date or '' }}",
            "CIP_END_DATE": "{{ params.end_date or '' }}",
            "CIP_BATCH_SIZE": "{{ params.batch_size }}",
            "CIP_MAX_BATCHES": "{{ '' if params.max_batches is none else params.max_batches }}",
            "CIP_MAX_ITEMS": "{{ '' if params.max_items is none else params.max_items }}",
            "CIP_MAX_CONCURRENCY": "{{ params.max_concurrency }}",
            "CIP_RESUME_RUN_ID": "{{ params.resume_run_id or '' }}",
            "CIP_REPAIR_MISSING": "{{ params.repair_missing | lower }}",
            "CIP_REPAIR_DRIFT": "{{ params.repair_drift | lower }}",
            "CIP_DELETE_ORPHANS": "{{ params.delete_orphans | lower }}",
            "CIP_CONFIRM_DELETE_ORPHANS": "{{ params.confirm_delete_orphans | lower }}",
            "CIP_MIGRATION_ID": "{{ params.migration_id or '' }}",
            "CIP_TARGET_EMBEDDING_MODEL": "{{ params.target_embedding_model or '' }}",
            "CIP_TARGET_EMBEDDING_DIMENSION": (
                "{{ '' if params.target_embedding_dimension is none else params.target_embedding_dimension }}"
            ),
            "CIP_TARGET_DISTANCE_METRIC": "{{ params.target_distance_metric }}",
            "CIP_REEMBED_ONLY": "{{ params.reembed_only | lower }}",
            "CIP_CONFIRM_DESTRUCTIVE": "{{ params.confirm_destructive | lower }}",
            "CIP_ALLOW_POST_CUTOVER_LOSS": "{{ params.allow_post_cutover_loss | lower }}",
            "CIP_CONFIRM_DELETE_PREVIOUS": "{{ params.confirm_delete_previous | lower }}",
        },
        append_env=True,
        cwd=BACKEND_DIR,
        retries=0,
    )
