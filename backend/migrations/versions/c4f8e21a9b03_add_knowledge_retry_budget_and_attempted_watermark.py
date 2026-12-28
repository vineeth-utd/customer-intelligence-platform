"""add_knowledge_retry_budget_and_attempted_watermark

Revision ID: c4f8e21a9b03
Revises: a7e4b91d2f08
Create Date: 2026-12-28 15:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c4f8e21a9b03"
down_revision: Union[str, Sequence[str], None] = "a7e4b91d2f08"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_processing_states",
        sa.Column("consecutive_failures", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "knowledge_processing_states",
        sa.Column("attempted_source_watermark", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        """
        UPDATE knowledge_processing_states
        SET attempted_source_watermark = source_watermark
        WHERE source_watermark IS NOT NULL AND attempted_source_watermark IS NULL
        """
    )


def downgrade() -> None:
    op.drop_column("knowledge_processing_states", "attempted_source_watermark")
    op.drop_column("knowledge_processing_states", "consecutive_failures")
