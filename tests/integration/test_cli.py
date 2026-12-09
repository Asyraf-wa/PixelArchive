from pathlib import Path

import pytest
from typer.testing import CliRunner

from pixelarchive import __version__
from pixelarchive.cli.main import app
from pixelarchive.config import get_settings

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PIXELARCHIVE_DATABASE_URL", raising=False)
    monkeypatch.delenv("PIXELARCHIVE_LIBRARY_PATH", raising=False)
    get_settings.cache_clear()


def test_version() -> None:
    r = runner.invoke(app, ["version"])
    assert r.exit_code == 0
    assert __version__ in r.stdout


def test_init_then_doctor(tmp_path: Path) -> None:
    r = runner.invoke(app, ["init", "lib"])
    assert r.exit_code == 0, r.stdout
    assert (tmp_path / "lib" / "pixelarchive.db").is_file()
    assert (tmp_path / "lib" / "files").is_dir()
    assert "library_path" in (tmp_path / "pixelarchive.toml").read_text()

    get_settings.cache_clear()
    r = runner.invoke(app, ["doctor"])
    assert r.exit_code == 0, r.stdout
    assert "ok (revision" in r.stdout


def test_ingest_process_status(tmp_path: Path) -> None:
    from tests.fixtures.images import jpeg

    assert runner.invoke(app, ["init", "lib"]).exit_code == 0
    get_settings.cache_clear()
    (tmp_path / "in").mkdir()
    jpeg(tmp_path / "in" / "a.jpg", width=400, height=300)
    r = runner.invoke(app, ["collections", "create", "Events 2024"])
    assert r.exit_code == 0, r.stdout
    r = runner.invoke(app, ["ingest", "in", "-c", "events-2024", "--process"])
    assert r.exit_code == 0, r.stdout
    assert "1 new" in r.stdout
    r = runner.invoke(app, ["status"])
    assert r.exit_code == 0, r.stdout
    assert "ready 1" in r.stdout
    assert runner.invoke(app, ["fixity"]).exit_code == 0
    assert runner.invoke(app, ["duplicates"]).exit_code == 0
