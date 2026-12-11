from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, inspect

from pixelarchive.db import models  # noqa: F401
from pixelarchive.db.base import Base
from pixelarchive.db.migrate import include_object


def test_migrations_match_models(engine: Engine) -> None:
    """Fails when a model changed without a migration: run `alembic revision --autogenerate`."""
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_object": include_object})
        diff = compare_metadata(ctx, Base.metadata)
    assert diff == []


def test_core_tables_exist(engine: Engine) -> None:
    tables = set(inspect(engine).get_table_names())
    assert {"assets", "files", "collections", "albums", "jobs", "audit_log", "users"} <= tables
    assert {
        "analyses",
        "embeddings",
        "search_docs",
        "tags",
        "captions",
        "detections",
        "quality_scores",
        "api_keys",
        "webhooks",
        "webhook_deliveries",
        "exports",
        "concepts",
        "album_access",
        "ocr_blocks",
        "faces",
        "people",
    } <= tables
