from pathlib import Path

import pytest

from pixelarchive.config import Settings


def test_defaults_to_sqlite_inside_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PIXELARCHIVE_DATABASE_URL", raising=False)
    s = Settings(library_path=tmp_path / "lib")
    assert (
        s.resolved_database_url == f"sqlite:///{(tmp_path / 'lib' / 'pixelarchive.db').resolve()}"
    )
    assert s.resolved_storage_path == (tmp_path / "lib" / "files").resolve()
    assert s.is_sqlite


def test_env_overrides_nested(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PIXELARCHIVE_DATABASE_URL", "postgresql+psycopg://u:p@h/db")
    monkeypatch.setenv("PIXELARCHIVE_STORAGE__BACKEND", "s3")
    monkeypatch.setenv("PIXELARCHIVE_STORAGE__BUCKET", "photos")
    s = Settings()
    assert s.resolved_database_url.startswith("postgresql")
    assert not s.is_sqlite
    assert s.storage.backend == "s3"
    assert s.storage.bucket == "photos"


def test_toml_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PIXELARCHIVE_LIBRARY_PATH", raising=False)
    (tmp_path / "pixelarchive.toml").write_text(
        'library_path = "/srv/pixelarchive"\n[worker]\npoll_interval = 3\n'
    )
    s = Settings()
    assert s.library_path == Path("/srv/pixelarchive")
    assert s.worker.poll_interval == 3
