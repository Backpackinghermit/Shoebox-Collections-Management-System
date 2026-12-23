"""link_documents_to_condition_reports

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-22 20:50:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("object_documents", schema=None) as batch_op:
        batch_op.add_column(sa.Column("condition_report_id", sa.Integer(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_object_documents_condition_report_id"),
            ["condition_report_id"],
            unique=False,
        )
        batch_op.create_foreign_key(
            "fk_object_documents_condition_report_id",
            "condition_reports",
            ["condition_report_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("object_documents", schema=None) as batch_op:
        batch_op.drop_constraint("fk_object_documents_condition_report_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_object_documents_condition_report_id"))
        batch_op.drop_column("condition_report_id")
