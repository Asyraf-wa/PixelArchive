"""session keys and invitations

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-24 16:00:00.000000
"""

import secrets
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import pixelarchive.db.types

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "invites",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("invited_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", pixelarchive.db.types.UTCDateTime(timezone=True), nullable=False),
        sa.Column("expires_at", pixelarchive.db.types.UTCDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["invited_by"],
            ["users.id"],
            name=op.f("fk_invites_invited_by_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invites")),
        sa.UniqueConstraint("email", name=op.f("uq_invites_email")),
    )
    op.add_column(
        "users",
        sa.Column("session_key", sa.String(length=64), server_default="", nullable=False),
    )
    # A random key each: everyone signs in once more after this upgrade.
    users = sa.table("users", sa.column("id", sa.Uuid()), sa.column("session_key", sa.String()))
    bind = op.get_bind()
    for (user_id,) in bind.execute(sa.select(users.c.id)).all():
        bind.execute(
            sa.update(users)
            .where(users.c.id == user_id)
            .values(session_key=secrets.token_urlsafe(24))
        )


def downgrade() -> None:
    op.drop_column("users", "session_key")
    op.drop_table("invites")
