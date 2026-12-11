"""sensitive data kind on OCR lines

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ocr_blocks") as batch:
        batch.add_column(
            sa.Column("sensitive", sa.String(length=16), server_default="", nullable=False)
        )
    # Lines read before this release: check them once with the same rules new lines get.
    from pixelarchive.services.sensitive import kind_of

    bind = op.get_bind()
    blocks = sa.table(
        "ocr_blocks", sa.column("id", sa.Uuid()), sa.column("text"), sa.column("sensitive")
    )
    found = [
        (row.id, kind)
        for row in bind.execute(sa.select(blocks.c.id, blocks.c.text))
        if (kind := kind_of(row.text or ""))
    ]
    for block_id, kind in found:
        bind.execute(blocks.update().where(blocks.c.id == block_id).values(sensitive=kind))


def downgrade() -> None:
    with op.batch_alter_table("ocr_blocks") as batch:
        batch.drop_column("sensitive")
