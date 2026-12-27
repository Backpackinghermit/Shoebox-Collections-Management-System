"""condition_report_builder_phase2

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-26 14:40:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("condition_reports", schema=None) as batch_op:
        batch_op.add_column(sa.Column("report_number", sa.String(length=80), nullable=True))
        batch_op.add_column(sa.Column("title", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("reason", sa.String(length=255), nullable=True))
        batch_op.add_column(
            sa.Column("status", sa.String(length=30), nullable=False, server_default="final")
        )
        batch_op.add_column(sa.Column("report_data_json", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("search_text", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("condition_reports", schema=None) as batch_op:
        batch_op.drop_column("updated_at")
        batch_op.drop_column("search_text")
        batch_op.drop_column("report_data_json")
        batch_op.drop_column("status")
        batch_op.drop_column("reason")
        batch_op.drop_column("title")
        batch_op.drop_column("report_number")
