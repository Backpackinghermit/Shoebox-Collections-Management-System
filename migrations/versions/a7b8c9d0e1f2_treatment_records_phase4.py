"""treatment_records_phase4

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-26 22:40:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "treatment_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("object_id", sa.Integer(), nullable=False),
        sa.Column("record_type", sa.String(length=20), nullable=False),
        sa.Column("record_number", sa.String(length=80), nullable=False),
        sa.Column(
            "title",
            sa.String(length=255),
            nullable=False,
            server_default="Treatment Proposal",
        ),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="final"),
        sa.Column("authorization_status", sa.String(length=30), nullable=False, server_default="pending"),
        sa.Column("record_date", sa.Date(), nullable=False),
        sa.Column("conservator", sa.String(length=160), nullable=True),
        sa.Column("condition_report_id", sa.Integer(), nullable=True),
        sa.Column("source_proposal_id", sa.Integer(), nullable=True),
        sa.Column("fee_estimate", sa.String(length=120), nullable=True),
        sa.Column("estimated_timeline", sa.String(length=160), nullable=True),
        sa.Column("treatment_hours", sa.String(length=80), nullable=True),
        sa.Column("post_treatment_condition", sa.String(length=80), nullable=True),
        sa.Column("approved_by", sa.String(length=160), nullable=True),
        sa.Column("approved_date", sa.Date(), nullable=True),
        sa.Column("include_signatures", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("terms_text", sa.Text(), nullable=True),
        sa.Column("summary_text", sa.Text(), nullable=True),
        sa.Column("record_data_json", sa.Text(), nullable=True),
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
        sa.ForeignKeyConstraint(["source_proposal_id"], ["treatment_records.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("treatment_records", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_treatment_records_object_id"), ["object_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_treatment_records_record_type"), ["record_type"], unique=False)
        batch_op.create_index(batch_op.f("ix_treatment_records_record_date"), ["record_date"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_treatment_records_condition_report_id"),
            ["condition_report_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_treatment_records_source_proposal_id"),
            ["source_proposal_id"],
            unique=False,
        )

    with op.batch_alter_table("object_documents", schema=None) as batch_op:
        batch_op.add_column(sa.Column("treatment_record_id", sa.Integer(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_object_documents_treatment_record_id"),
            ["treatment_record_id"],
            unique=False,
        )
        batch_op.create_foreign_key(
            "fk_object_documents_treatment_record_id",
            "treatment_records",
            ["treatment_record_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("object_documents", schema=None) as batch_op:
        batch_op.drop_constraint("fk_object_documents_treatment_record_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_object_documents_treatment_record_id"))
        batch_op.drop_column("treatment_record_id")

    with op.batch_alter_table("treatment_records", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_treatment_records_source_proposal_id"))
        batch_op.drop_index(batch_op.f("ix_treatment_records_condition_report_id"))
        batch_op.drop_index(batch_op.f("ix_treatment_records_record_date"))
        batch_op.drop_index(batch_op.f("ix_treatment_records_record_type"))
        batch_op.drop_index(batch_op.f("ix_treatment_records_object_id"))
    op.drop_table("treatment_records")
