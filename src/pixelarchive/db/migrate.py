"""Run Alembic from code, so `pixelarchive db upgrade` works from an installed wheel."""

from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def alembic_config(database_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # ConfigParser interpolation: escape % in passwords.
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


def upgrade(database_url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(database_url), revision)


def downgrade(database_url: str, revision: str) -> None:
    command.downgrade(alembic_config(database_url), revision)


def current(database_url: str) -> str | None:
    from alembic.runtime.migration import MigrationContext

    from pixelarchive.db.engine import make_engine

    engine = make_engine(database_url)
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Keep autogenerate away from objects made by raw SQL in migrations: the SQLite FTS5 table
    (and its shadow tables), the Postgres full-text index and per-model HNSW indexes."""
    if name is None:
        return True
    raw_sql = (
        name.startswith("search_fts")
        or name == "ix_search_docs_fts"
        or name.startswith("ix_embeddings_hnsw_")
    )
    return not raw_sql
