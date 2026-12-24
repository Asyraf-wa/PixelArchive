from pathlib import Path

import pytest
from typer.testing import CliRunner

from pixelarchive import __version__
from pixelarchive.cli import main as cli_main
from pixelarchive.cli.main import app
from pixelarchive.config import get_settings

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PIXELARCHIVE_DATABASE_URL", raising=False)
    monkeypatch.delenv("PIXELARCHIVE_LIBRARY_PATH", raising=False)
    get_settings.cache_clear()
    # Wide enough that rich never cuts table cells: tmp paths are longer under pytest-xdist.
    monkeypatch.setattr(cli_main.console, "width", 400)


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


def test_doctor_warns_about_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pixelarchive.analysis import memory

    assert runner.invoke(app, ["init", "lib"]).exit_code == 0
    get_settings.cache_clear()
    monkeypatch.setattr(memory, "required", lambda _names: 2 * 2**30)
    for total, word in ((2**30, "low"), (4 * 2**30, "ok")):
        monkeypatch.setattr(memory, "total", lambda total=total: total)
        r = runner.invoke(app, ["doctor"])
        assert r.exit_code == 0, r.stdout  # a warning, not a failure
        assert f"{word} needs about 2.0 GB" in " ".join(r.stdout.split())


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


def test_keys_create_list_revoke() -> None:
    assert runner.invoke(app, ["init", "lib"]).exit_code == 0
    r = runner.invoke(
        app,
        [
            "users",
            "create",
            "cli@example.org",
            "--role",
            "contributor",
            "--password",
            "cli tester pw",
        ],
    )
    assert r.exit_code == 0, r.output
    r = runner.invoke(
        app, ["keys", "create", "cli@example.org", "--name", "backup", "--scope", "write"]
    )
    assert r.exit_code == 0, r.output
    secret = r.output.strip().splitlines()[-1]
    assert secret.startswith("pa_")
    bad = runner.invoke(app, ["keys", "create", "cli@example.org", "--scope", "admin"])
    assert bad.exit_code == 1
    listed = runner.invoke(app, ["keys", "list"])
    assert "backup" in listed.output
    assert secret not in listed.output
    key_id = secret[:10]  # `keys list` shows the start of each key
    assert key_id in listed.output
    assert runner.invoke(app, ["keys", "revoke", key_id]).exit_code == 0
    assert runner.invoke(app, ["keys", "revoke", key_id]).exit_code == 1  # already revoked
    assert runner.invoke(app, ["mcp", "--key", secret]).exit_code == 1  # revoked
    nokey = runner.invoke(app, ["mcp", "--key", "pa_wrong"])
    assert nokey.exit_code == 1


def test_watch_add_scan_list_remove(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    from tests.fixtures.images import jpeg

    monkeypatch.setenv("PIXELARCHIVE_ANALYSIS__ENABLED", "false")  # no models in this test
    monkeypatch.setenv("COLUMNS", "300")  # long tmp paths stay on one line in the table
    assert runner.invoke(app, ["init", "lib"]).exit_code == 0
    get_settings.cache_clear()
    (tmp_path / "lib" / "import" / "scanner").mkdir(parents=True)
    photo = jpeg(tmp_path / "lib" / "import" / "scanner" / "a.jpg", width=400, height=300)
    old = time.time() - 120  # finished writing
    os.utime(photo, (old, old))
    outside = runner.invoke(app, ["watch", "add", str(tmp_path)])
    assert outside.exit_code == 1
    assert "watch_roots" in outside.output
    r = runner.invoke(app, ["watch", "add", "lib/import/scanner", "--every", "15"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["watch", "scan", "--process"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["status"])
    assert "ready 1" in r.stdout
    r = runner.invoke(app, ["watch", "list"])
    assert r.exit_code == 0, r.output
    assert "scanner" in r.output
    r = runner.invoke(app, ["watch", "remove", "lib/import/scanner"])
    assert r.exit_code == 0, r.output
    assert photo.exists()
