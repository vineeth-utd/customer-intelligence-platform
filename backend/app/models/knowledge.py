from datetime import date, datetime
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class KnowledgeProcessingState(Base):
    __tablename__ = "knowledge_processing_states"

    point_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    knowledge_type: Mapped[str] = mapped_column(String, nullable=False)
    entity_type: Mapped[str] = mapped_column(String, nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    merchant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.merchant_id"), nullable=True
    )
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(String, nullable=False, server_default="PENDING")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempted_source_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    llm_provider: Mapped[str | None] = mapped_column(String, nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String, nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    merchant: Mapped["Merchant | None"] = relationship()

    __table_args__ = (
        Index("ix_knowledge_processing_states_type_status", "knowledge_type", "status"),
        Index("ix_knowledge_processing_states_entity", "entity_type", "entity_id"),
        Index("ix_knowledge_processing_states_merchant_id", "merchant_id"),
        Index("ix_knowledge_processing_states_current_status", "is_current", "status"),
    )


class KnowledgeMigrationRun(Base):
    __tablename__ = "knowledge_migration_runs"

    migration_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    alias_name: Mapped[str] = mapped_column(String, nullable=False)
    source_collection: Mapped[str] = mapped_column(String, nullable=False)
    target_collection: Mapped[str] = mapped_column(String, nullable=False)
    previous_collection_backup: Mapped[str | None] = mapped_column(String, nullable=True)
    source_embedding_model: Mapped[str | None] = mapped_column(String, nullable=True)
    source_embedding_dimension: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_distance_metric: Mapped[str] = mapped_column(String, nullable=False, server_default="Cosine")
    target_embedding_model: Mapped[str] = mapped_column(String, nullable=False)
    target_embedding_dimension: Mapped[int] = mapped_column(Integer, nullable=False)
    target_distance_metric: Mapped[str] = mapped_column(String, nullable=False, server_default="Cosine")
    target_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    target_prompt_version: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cutover_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cutover_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleaned_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_knowledge_migration_runs_alias_status", "alias_name", "status"),
    )


class KnowledgeMigrationItem(Base):
    __tablename__ = "knowledge_migration_items"

    migration_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    point_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_type: Mapped[str] = mapped_column(String, nullable=False)
    entity_type: Mapped[str] = mapped_column(String, nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    merchant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(String, nullable=False, server_default="PENDING")
    mode_used: Mapped[str | None] = mapped_column(String, nullable=True)
    target_source_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    target_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    target_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    target_schema_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    target_llm_provider: Mapped[str | None] = mapped_column(String, nullable=True)
    target_llm_model: Mapped[str | None] = mapped_column(String, nullable=True)
    target_embedding_model: Mapped[str | None] = mapped_column(String, nullable=True)
    prev_status: Mapped[str | None] = mapped_column(String, nullable=True)
    prev_source_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    prev_last_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    prev_schema_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prev_prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    prev_llm_provider: Mapped[str | None] = mapped_column(String, nullable=True)
    prev_llm_model: Mapped[str | None] = mapped_column(String, nullable=True)
    prev_embedding_model: Mapped[str | None] = mapped_column(String, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        PrimaryKeyConstraint("migration_id", "point_id", name="pk_knowledge_migration_items"),
        ForeignKeyConstraint(
            ["migration_id"],
            ["knowledge_migration_runs.migration_id"],
            ondelete="CASCADE",
        ),
        Index("ix_knowledge_migration_items_status", "migration_id", "status"),
    )


class KnowledgeMaintenanceRun(Base):
    __tablename__ = "knowledge_maintenance_runs"

    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    operation: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    scope_hash: Mapped[str] = mapped_column(String, nullable=False)
    scope_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    checkpoint_cutoff_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    batches_executed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    succeeded_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    deferred_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_knowledge_maintenance_runs_scope_status", "scope_hash", "status"),
    )
