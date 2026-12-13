"""fixity problem

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-13 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("files") as batch:
        batch.add_column(sa.Column("fixity_problem", sa.String(length=16), nullable=True))
    # Failures found before this column existed: the kind is unknown until checked again.
    op.execute("UPDATE files SET fixity_problem = 'changed' WHERE fixity_failed_at IS NOT NULL")


def downgrade() -> None:
    with op.batch_alter_table("files") as batch:
        batch.drop_column("fixity_problem")
