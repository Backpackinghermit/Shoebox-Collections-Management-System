"""add_controlled_vocabularies

Revision ID: a1b2c3d4e5f6
Revises: 2ed4a1c4ea54
Create Date: 2026-12-19 17:20:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "a1b2c3d4e5f6"
down_revision = "2ed4a1c4ea54"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vocabularies",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("vocab_key", sa.String(length=80), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("target_field", sa.String(length=80), nullable=True),
        sa.Column("mode", sa.String(length=20), nullable=False, server_default="suggested"),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("vocab_key"),
    )
    op.create_index(op.f("ix_vocabularies_vocab_key"), "vocabularies", ["vocab_key"], unique=True)
    op.create_index(op.f("ix_vocabularies_target_field"), "vocabularies", ["target_field"], unique=False)

    op.create_table(
        "vocabulary_terms",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("vocabulary_id", sa.Integer(), nullable=False),
        sa.Column("term", sa.String(length=200), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("code", sa.String(length=80), nullable=True),
        sa.Column("synonyms", sa.String(length=500), nullable=True),
        sa.Column("scope_note", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["parent_id"], ["vocabulary_terms.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["vocabulary_id"], ["vocabularies.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("vocabulary_id", "term", name="uq_vocabulary_term"),
    )
    op.create_index(op.f("ix_vocabulary_terms_vocabulary_id"), "vocabulary_terms", ["vocabulary_id"], unique=False)
    op.create_index(op.f("ix_vocabulary_terms_term"), "vocabulary_terms", ["term"], unique=False)
    op.create_index(op.f("ix_vocabulary_terms_parent_id"), "vocabulary_terms", ["parent_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_vocabulary_terms_parent_id"), table_name="vocabulary_terms")
    op.drop_index(op.f("ix_vocabulary_terms_term"), table_name="vocabulary_terms")
    op.drop_index(op.f("ix_vocabulary_terms_vocabulary_id"), table_name="vocabulary_terms")
    op.drop_table("vocabulary_terms")

    op.drop_index(op.f("ix_vocabularies_target_field"), table_name="vocabularies")
    op.drop_index(op.f("ix_vocabularies_vocab_key"), table_name="vocabularies")
    op.drop_table("vocabularies")
