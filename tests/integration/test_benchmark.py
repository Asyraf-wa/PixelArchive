"""The search benchmark, with the fake colour embedder."""

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from pixelarchive.app_state import AppState
from pixelarchive.jobs import Worker
from pixelarchive.services import benchmark
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    src = tmp_path / "src"
    src.mkdir()
    files = {
        "red": save(solid((220, 30, 30)), src / "red.png"),
        "blue": save(solid((30, 40, 210), seed=4), src / "blue.png"),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    w = Worker(session_factory, settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    return {k: v for k, v in ids.items() if v}


def _file(tmp_path: Path, items: list[dict[str, object]]) -> Path:
    path = tmp_path / "bench.json"
    path.write_text(json.dumps({"items": items}), encoding="utf-8")
    return path


def test_benchmark_per_language(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState, tmp_path: Path
) -> None:
    path = _file(
        tmp_path,
        [
            {"name": "red", "expect": ["red.png"], "queries": {"en": "red", "ms": "merah"}},
            {"name": "blue", "expect": [str(lib["blue"])], "queries": {"en": "blue", "ms": "biru"}},
            {"name": "none", "expect": [], "queries": {"en": "green"}},
        ],
    )
    items = benchmark.load(session, path)
    assert items[0].expect == {lib["red"]}
    report = benchmark.run(session, app_state.settings, items)
    by_lang = {lang.lang: lang for lang in report.languages}
    assert by_lang["en"].recall_at_5 == 1.0
    assert by_lang["ms"].mrr == 1.0
    assert by_lang["en"].false_hits == 0
    assert report.floor_now == 0.5
    assert report.floor_suggested is not None
    assert len(report.positives) == 4


def test_unknown_photo_is_an_error(
    session: Session, lib: dict[str, uuid.UUID], tmp_path: Path
) -> None:
    path = _file(tmp_path, [{"name": "x", "expect": ["nope.jpg"], "queries": {"en": "x"}}])
    with pytest.raises(ValueError, match=r"no photo named 'nope\.jpg'"):
        benchmark.load(session, path)


def test_suggest_floor() -> None:
    assert benchmark.suggest_floor([0.12, 0.1, 0.09], [0.02, 0.03, 0.095]) == pytest.approx(0.089)
    assert benchmark.suggest_floor([], [0.1]) is None


def test_cli(
    lib: dict[str, uuid.UUID], app_state: AppState, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixelarchive.cli import main, search

    monkeypatch.setattr(search, "_state", lambda: app_state)
    path = _file(tmp_path, [{"name": "red", "expect": ["red.png"], "queries": {"ms": "merah"}}])
    r = CliRunner().invoke(main.app, ["benchmark", str(path)])
    assert r.exit_code == 0, r.output
    assert "recall@5" in r.output
    r = CliRunner().invoke(main.app, ["benchmark", str(path), "--json"])
    assert '"recall_at_5": 1.0' in r.output
    r = CliRunner().invoke(main.app, ["benchmark", str(tmp_path / "missing.json")])
    assert r.exit_code == 1
