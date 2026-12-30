"""add_llm_provenance_and_knowledge_maintenance_tables

Revision ID: e9b4f12c3d04
Revises: c4f8e21a9b03
Create Date: 2026-12-29 01:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "e9b4f12c3d04"
down_revision: Union[str, Sequence[str], None] = "c4f8e21a9b03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_processing_states",
        sa.Column("llm_provider", sa.String(), nullable=True),
    )
    op.add_column(
        "knowledge_processing_states",
        sa.Column("llm_model", sa.String(), nullable=True),
    )

    op.create_table(
        "knowledge_migration_runs",
        sa.Column("migration_id", sa.UUID(), nullable=False),
        sa.Column("alias_name", sa.String(), nullable=False),
        sa.Column("source_collection", sa.String(), nullable=False),
        sa.Column("target_collection", sa.String(), nullable=False),
        sa.Column("previous_collection_backup", sa.String(), nullable=True),
        sa.Column("source_embedding_model", sa.String(), nullable=True),
        sa.Column("source_embedding_dimension", sa.Integer(), nullable=True),
        sa.Column("source_distance_metric", sa.String(), server_default="Cosine", nullable=False),
        sa.Column("target_embedding_model", sa.String(), nullable=False),
        sa.Column("target_embedding_dimension", sa.Integer(), nullable=False),
        sa.Column("target_distance_metric", sa.String(), server_default="Cosine", nullable=False),
        sa.Column("target_schema_version", sa.Integer(), nullable=False),
        sa.Column("target_prompt_version", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("cutover_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cutover_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rolled_back_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleaned_up_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("migration_id"),
    )
    op.create_index(
        "ix_knowledge_migration_runs_alias_status",
        "knowledge_migration_runs",
        ["alias_name", "status"],
    )

    op.create_table(
        "knowledge_migration_items",
        sa.Column("migration_id", sa.UUID(), nullable=False),
        sa.Column("point_id", sa.UUID(), nullable=False),
        sa.Column("knowledge_type", sa.String(), nullable=False),
        sa.Column("entity_type", sa.String(), nullable=False),
        sa.Column("entity_id", sa.UUID(), nullable=True),
        sa.Column("merchant_id", sa.UUID(), nullable=True),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.String(), server_default="PENDING", nullable=False),
        sa.Column("mode_used", sa.String(), nullable=True),
        sa.Column("target_source_watermark", sa.DateTime(timezone=True), nullable=True),
        sa.Column("target_generated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("target_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("target_schema_version", sa.Integer(), nullable=True),
        sa.Column("target_prompt_version", sa.String(), nullable=True),
        sa.Column("target_llm_provider", sa.String(), nullable=True),
        sa.Column("target_llm_model", sa.String(), nullable=True),
        sa.Column("target_embedding_model", sa.String(), nullable=True),
        sa.Column("prev_status", sa.String(), nullable=True),
        sa.Column("prev_source_watermark", sa.DateTime(timezone=True), nullable=True),
        sa.Column("prev_last_generated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("prev_schema_version", sa.Integer(), nullable=True),
        sa.Column("prev_prompt_version", sa.String(), nullable=True),
        sa.Column("prev_llm_provider", sa.String(), nullable=True),
        sa.Column("prev_llm_model", sa.String(), nullable=True),
        sa.Column("prev_embedding_model", sa.String(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["migration_id"],
            ["knowledge_migration_runs.migration_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("migration_id", "point_id", name="pk_knowledge_migration_items"),
    )
    op.create_index(
        "ix_knowledge_migration_items_status",
        "knowledge_migration_items",
        ["migration_id", "status"],
    )

    op.create_table(
        "knowledge_maintenance_runs",
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("scope_hash", sa.String(), nullable=False),
        sa.Column("scope_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("checkpoint_cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("batches_executed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("succeeded_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("deferred_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index(
        "ix_knowledge_maintenance_runs_scope_status",
        "knowledge_maintenance_runs",
        ["scope_hash", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_knowledge_maintenance_runs_scope_status", table_name="knowledge_maintenance_runs")
    op.drop_table("knowledge_maintenance_runs")
    op.drop_index("ix_knowledge_migration_items_status", table_name="knowledge_migration_items")
    op.drop_table("knowledge_migration_items")
    op.drop_index("ix_knowledge_migration_runs_alias_status", table_name="knowledge_migration_runs")
    op.drop_table("knowledge_migration_runs")
    op.drop_column("knowledge_processing_states", "llm_model")
    op.drop_column("knowledge_processing_states", "llm_provider")
