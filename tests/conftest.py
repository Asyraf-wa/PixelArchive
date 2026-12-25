"""Shared fixtures. Tests run on SQLite by default; set PIXELARCHIVE_TEST_DATABASE_URL to a
PostgreSQL URL (docker compose sets it) to run the same tests on Postgres as well."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.app_state import AppState
from pixelarchive.config import Settings
from pixelarchive.db.base import Base
from pixelarchive.db.engine import make_engine, make_session_factory
from pixelarchive.db.migrate import upgrade
from pixelarchive.services import logins
from pixelarchive.services.throttle import Throttle

if not os.environ.get("PIXELARCHIVE_TEST_MODELS"):
    # Read once when huggingface_hub is imported, so set before any test runs: a test that
    # reaches a real model fails at once instead of downloading it.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"

PG_URL = os.environ.get("PIXELARCHIVE_TEST_DATABASE_URL")
BACKENDS = ["sqlite", *(["postgres"] if PG_URL else [])]
# With pytest-xdist (`pytest -n auto`) each worker gets its own Postgres database, since
# every test drops and recreates the schema. SQLite already lives in each test's tmp_path.
WORKER = os.environ.get("PYTEST_XDIST_WORKER")


@pytest.fixture(autouse=True)
def _no_local_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never read the developer's own settings: not `.env` (docker compose also loads
    it into the container's environment) and not PIXELARCHIVE_* variables, which may turn on
    modules such as faces or hold real API keys."""
    for name in list(os.environ):
        if name.startswith("PIXELARCHIVE_") and not name.startswith("PIXELARCHIVE_TEST_"):
            monkeypatch.delenv(name)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    if not os.environ.get("PIXELARCHIVE_TEST_MODELS"):
        # Settings built outside the `settings` fixture (the CLI reads its own config) would
        # otherwise load the real models, downloading gigabytes on every run. Use the fakes,
        # (HF_HUB_OFFLINE, set below at import, makes any model that slips through fail fast.)
        for module in ("EMBED", "DETECT", "CAPTION", "OCR", "FACES", "TRANSLATE"):
            monkeypatch.setenv(f"PIXELARCHIVE_ANALYSIS__{module}_PROVIDER", "fake")


@pytest.fixture(autouse=True)
def _no_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wrong passwords are counted per process: one test must not use up another's tries."""
    monkeypatch.setattr(logins, "tries", Throttle(logins.WINDOW))


def _worker_url(url: str) -> str:
    """The test database for this xdist worker, created the first time it is used."""
    if not WORKER:
        return url
    base = make_url(url)
    mine = base.set(database=f"{base.database}_{WORKER}")
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        found = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": mine.database}
        ).first()
        if found is None:
            conn.execute(text(f'CREATE DATABASE "{mine.database}"'))
    admin.dispose()
    return mine.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def pg_url() -> str | None:
    return _worker_url(PG_URL) if PG_URL else None


def _reset_postgres(url: str) -> None:
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    engine.dispose()


@pytest.fixture(params=BACKENDS)
def db_url(request: pytest.FixtureRequest, tmp_path: Path, pg_url: str | None) -> str:
    if request.param == "postgres":
        assert pg_url
        _reset_postgres(pg_url)
        return pg_url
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
