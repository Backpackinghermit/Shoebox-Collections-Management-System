"""custody_receipts_phase3

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-26 19:40:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "custody_receipts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("object_id", sa.Integer(), nullable=False),
        sa.Column("receipt_type", sa.String(length=20), nullable=False),
        sa.Column("receipt_number", sa.String(length=80), nullable=False),
        sa.Column(
            "title",
            sa.String(length=255),
            nullable=False,
            server_default="Object Drop-Off Receipt",
        ),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="final"),
        sa.Column("receipt_date", sa.Date(), nullable=False),
        sa.Column("receipt_time", sa.String(length=40), nullable=True),
        sa.Column("location_text", sa.String(length=255), nullable=True),
        sa.Column("condition_report_id", sa.Integer(), nullable=True),
        sa.Column("accompanying_items", sa.Text(), nullable=True),
        sa.Column("condition_summary", sa.Text(), nullable=True),
        sa.Column("terms_text", sa.Text(), nullable=True),
        sa.Column("exceptions_notes", sa.Text(), nullable=True),
        sa.Column("client_printed_name", sa.String(length=160), nullable=True),
        sa.Column("client_title", sa.String(length=120), nullable=True),
        sa.Column("conservator_printed_name", sa.String(length=160), nullable=True),
        sa.Column("conservator_title", sa.String(length=120), nullable=True),
        sa.Column("receipt_data_json", sa.Text(), nullable=True),
        sa.Column("search_text", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(["condition_report_id"], ["condition_reports.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["object_id"], ["objects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("custody_receipts", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_custody_receipts_object_id"), ["object_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_custody_receipts_receipt_type"), ["receipt_type"], unique=False)
        batch_op.create_index(batch_op.f("ix_custody_receipts_receipt_date"), ["receipt_date"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_custody_receipts_condition_report_id"),
            ["condition_report_id"],
            unique=False,
        )

    with op.batch_alter_table("object_documents", schema=None) as batch_op:
        batch_op.add_column(sa.Column("custody_receipt_id", sa.Integer(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_object_documents_custody_receipt_id"),
            ["custody_receipt_id"],
            unique=False,
        )
        batch_op.create_foreign_key(
            "fk_object_documents_custody_receipt_id",
            "custody_receipts",
            ["custody_receipt_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("object_documents", schema=None) as batch_op:
        batch_op.drop_constraint("fk_object_documents_custody_receipt_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_object_documents_custody_receipt_id"))
        batch_op.drop_column("custody_receipt_id")

    with op.batch_alter_table("custody_receipts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_custody_receipts_condition_report_id"))
        batch_op.drop_index(batch_op.f("ix_custody_receipts_receipt_date"))
        batch_op.drop_index(batch_op.f("ix_custody_receipts_receipt_type"))
        batch_op.drop_index(batch_op.f("ix_custody_receipts_object_id"))
    op.drop_table("custody_receipts")
