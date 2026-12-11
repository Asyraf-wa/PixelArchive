"""Shared fixtures. Tests run on SQLite by default; set PIXELARCHIVE_TEST_DATABASE_URL to a
PostgreSQL URL (docker compose sets it) to run the same tests on Postgres as well."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.app_state import AppState
from pixelarchive.config import Settings
from pixelarchive.db.base import Base
from pixelarchive.db.engine import make_engine, make_session_factory
from pixelarchive.db.migrate import upgrade

PG_URL = os.environ.get("PIXELARCHIVE_TEST_DATABASE_URL")
BACKENDS = ["sqlite", *(["postgres"] if PG_URL else [])]


@pytest.fixture(autouse=True)
def _no_local_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never read the developer's own settings: not `.env` (docker compose also loads
    it into the container's environment) and not PIXELARCHIVE_* variables, which may turn on
    modules such as faces or hold real API keys."""
    for name in list(os.environ):
        if name.startswith("PIXELARCHIVE_") and not name.startswith("PIXELARCHIVE_TEST_"):
            monkeypatch.delenv(name)
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def _reset_postgres(url: str) -> None:
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    engine.dispose()


@pytest.fixture(params=BACKENDS)
def db_url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "postgres":
        assert PG_URL
        _reset_postgres(PG_URL)
        return PG_URL
    return f"sqlite:///{tmp_path / 'test.db'}"


@pytest.fixture
def settings(tmp_path: Path, db_url: str) -> Settings:
    return Settings(
        library_path=tmp_path / "library",
        database_url=db_url,
        worker={"poll_interval": 0.01, "backoff_base": 1.0, "embedded": "off"},  # type: ignore[arg-type]
        analysis={
            "embed_provider": "fake",
            "detect_provider": "fake",
            "caption_provider": "fake",
            "ocr_provider": "fake",
            "faces_provider": "fake",
            "translate_provider": "fake",
            # Off by default in production; on here so the translation path is tested.
            "caption_languages": ["ms"],
        },  # type: ignore[arg-type]
    )


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    upgrade(settings.resolved_database_url)  # migrations, not create_all: tests the real schema
    eng = make_engine(settings.resolved_database_url)
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as s:
        yield s


@pytest.fixture
def app_state(settings: Settings, engine: Engine) -> AppState:
    return AppState(settings)


__all__ = ["Base"]
