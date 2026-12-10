"""concepts

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import pixelarchive.db.types

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UTC = pixelarchive.db.types.UTCDateTime(timezone=True)
JSON = pixelarchive.db.types.JSONType


def upgrade() -> None:
    op.create_table(
        "concepts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("tag", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("positives", JSON, nullable=False),
        sa.Column("negatives", JSON, nullable=False),
        sa.Column("model", sa.String(length=200), nullable=True),
        sa.Column("weights", JSON, nullable=True),
        sa.Column("bias", sa.Float(), nullable=True),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stats", JSON, nullable=False),
        sa.Column("trained_at", UTC, nullable=True),
        sa.Column("applied_version", sa.Integer(), nullable=True),
        sa.Column("applied_model", sa.String(length=200), nullable=True),
        sa.Column("applied_weights", JSON, nullable=True),
        sa.Column("applied_bias", sa.Float(), nullable=True),
        sa.Column("applied_threshold", sa.Float(), nullable=True),
        sa.Column("applied_at", UTC, nullable=True),
        sa.Column("matched", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UTC, nullable=False),
        sa.Column("updated_at", UTC, nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tag"),
    )


def downgrade() -> None:
    op.drop_table("concepts")
