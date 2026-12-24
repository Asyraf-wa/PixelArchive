"""Backup and restore (ADR 0026): what comes back equals what was saved, on both databases."""

import gzip
import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.cli.main import app
from pixelarchive.config import Settings, get_settings
from pixelarchive.db import migrate
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Asset,
    AssetMetadata,
    AuditLog,
    Embedding,
    File,
    Job,
    JobStatus,
    Role,
    SearchDoc,
    Setting,
)
from pixelarchive.jobs import Worker, enqueue
from pixelarchive.services import albums, analysis, backup, maintenance, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.services.search import fulltext, vectors
from pixelarchive.storage import LocalStorage
from pixelarchive.timeutil import utcnow
from tests.fixtures.images import jpeg

EMAIL, PASSWORD = "admin@example.org", "correct horse battery"


def _work(state: AppState, queues: list[str]) -> None:
    worker = Worker(state.session_factory, state.settings, queues=queues, worker_id="t")
    try:
        worker.run_until_idle()
    finally:
        worker.close()


def _photo(state: AppState, tmp_path: Path, n: int) -> Any:
    src = jpeg(tmp_path / f"majlis_{n}.jpg", width=400 + n * 40, height=300, seed=n * 0.5)
    ingestor = Ingestor(state.session_factory, state.storage, state.settings)
    return ingestor.ingest_file(src, collection_id=None).asset_id


@pytest.fixture
def lib(app_state: AppState, tmp_path: Path) -> AppState:
    """Two processed and analysed photos, an album and an admin."""
    state = app_state
    ids = [_photo(state, tmp_path, n) for n in range(2)]
    _work(state, ["cpu", "io"])
    with session_scope(state.session_factory) as s:
        for module in ("embed", "caption"):
            analysis.enqueue_analysis(s, state.settings, ids, module=module)
    _work(state, ["cpu", "io", "gpu"])
    with session_scope(state.session_factory) as s:
        admin = users.create_user(s, EMAIL, PASSWORD, name="A", role=Role.ADMIN, actor="t")
        album = albums.create_album(s, "Majlis é 🎉", actor="t", user_id=admin.id)
        albums.add_assets(s, album, ids, actor="t")
    return state


def _run(state: AppState, folder: Path, **kw: Any) -> backup.Report:
    return backup.run(
        state.engine, state.session_factory, state.storage, state.settings, folder, **kw
    )


def _restore(state: AppState, folder: Path, **kw: Any) -> backup.RestoreReport:
    return backup.restore(
        state.engine, state.session_factory, state.storage, state.settings, folder, **kw
    )


def _new(settings: Settings, tmp_path: Path, name: str, url: str | None = None) -> AppState:
    """An empty archive elsewhere: SQLite unless `url` is given."""
    cfg = settings.model_copy(
        update={
            "library_path": tmp_path / name,
            "database_url": url or f"sqlite:///{tmp_path / name}.db",
        }
    )
    return AppState(cfg)


def _rows(folder: Path, name: str) -> dict[str, list[Any]]:
    """A snapshot's rows by table, JSON columns parsed (their spacing depends on the database)."""
    out: dict[str, list[Any]] = {}
    kinds: list[str] = []
    table = ""
    with gzip.open(folder / "snapshots" / name / backup.DB, "rt", encoding="utf-8") as f:
        for line in f:
            item = json.loads(line)
            if isinstance(item, dict):
                table, kinds = item["table"], [k for _, k in item["columns"]]
                out[table] = []
                continue
            row = [
                json.loads(v) if k == "json" and v is not None else v
                for k, v in zip(kinds, item, strict=True)
            ]
            out[table].append(row)
    return out


def _wipe(state: AppState) -> None:
    """Back to an empty database at the newest schema, as `docker compose up` makes it."""
    url = state.settings.resolved_database_url
    migrate.downgrade(url, "base")
    migrate.upgrade(url)


def _same(folder: Path, first: str, second: str) -> None:
    a, b = _rows(folder, first), _rows(folder, second)
    # The restore itself is audited, and drops nothing else.
    for rows in (a, b):
        rows["audit_log"] = [r for r in rows["audit_log"] if "backup.restored" not in r]
    assert a.keys() == b.keys()
    for table in a:
        assert a[table] == b[table], table


def test_round_trip(lib: AppState, tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    with session_scope(lib.session_factory) as s:  # JSON null and SQL NULL stay different
        s.add(Setting(key="t.null", value=None))
        raw = {"note": 'quote " \\ line\nnew', "n": 1.5, "list": [None, True]}
        s.execute(update(AssetMetadata).values(raw=raw))
    first = _run(lib, folder)
    assert first.problems == []
    assert first.copied == first.files > 4
    for private in ("snapshots", "files"):
        assert (folder / private).stat().st_mode & 0o077 == 0
    again = _run(lib, folder)
    assert (again.copied, again.files) == (0, first.files)  # only new files are copied
    assert backup.verify(folder).problems == []

    # Into another SQLite archive (from Postgres too). On Postgres, then back from the snapshot
    # that SQLite archive made: both directions between the databases.
    targets = [_new(lib.settings, tmp_path, "new")]
    if not lib.settings.is_sqlite:
        _wipe(lib)
        targets.append(_new(lib.settings, tmp_path, "new-pg", lib.settings.database_url))
    source = first.snapshot
    for target in targets:
        assert backup.manifest(folder, source)["database"] != "postgresql" or target is targets[0]
        report = _restore(target, folder, snapshot=source)
        assert (report.photos, report.files, report.problems) == (2, first.files, [])
        after = _run(target, folder)  # the same archive, so the folder accepts it
        assert (after.copied, after.problems) == (0, [])
        _same(folder, first.snapshot, after.snapshot)
        source = after.snapshot
        with session_scope(target.session_factory) as s:
            for f in s.scalars(select(File)):
                assert target.storage.exists(f.storage_key)
            user = users.authenticate(s, EMAIL, PASSWORD)
            assert user is not None
            doc = s.scalars(select(SearchDoc)).first()
            assert doc is not None
            assert len(fulltext.search(s, "majlis")) == 2
            e = s.scalars(select(Embedding)).first()
            assert e is not None
            assert vectors.nearest(s, e.model, e.vector, k=1)[0].asset_id == e.asset_id
        target.engine.dispose()


def test_restore_needs_an_empty_archive(lib: AppState, tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    _run(lib, folder)
    with pytest.raises(backup.BackupError, match="not empty"):
        _restore(lib, folder)
    with pytest.raises(backup.BackupError, match="no snapshot"):
        _restore(_new(lib.settings, tmp_path, "x"), folder, snapshot="2020")
    with pytest.raises(backup.BackupError, match="Is the drive mounted"):
        _restore(_new(lib.settings, tmp_path, "x"), tmp_path / "nowhere")


def test_restore_of_an_older_schema(lib: AppState, tmp_path: Path) -> None:
    """A backup made before the newest migrations is loaded as it was, then migrated."""
    folder = tmp_path / "backup"
    name = _run(lib, folder).snapshot
    snap = folder / "snapshots" / name
    drop = {"users": {"session_key"}, "invites": None}  # added by migration 0020
    lines, keep = [], [0]
    with gzip.open(snap / backup.DB, "rt", encoding="utf-8") as f:
        skip = False
        for line in f:
            item = json.loads(line)
            if isinstance(item, dict):
                gone = drop.get(item["table"], set())
                skip = gone is None
                cols = item["columns"]
                keep = [i for i, (c, _) in enumerate(cols) if c not in (gone or set())]
                item["columns"] = [cols[i] for i in keep]
            else:
                item = [item[i] for i in keep]
            if not skip:
                lines.append(json.dumps(item) + "\n")
    with gzip.open(snap / backup.DB, "wt", encoding="utf-8") as out:
        out.writelines(lines)
    info = backup.manifest(folder, name)
    info["revision"] = "0019"
    info["sha256"][backup.DB] = backup.sha256_file(snap / backup.DB)
    (snap / backup.MANIFEST).write_text(json.dumps(info))
    if lib.settings.is_sqlite:
        target = _new(lib.settings, tmp_path, "old")
        migrate.upgrade(target.settings.resolved_database_url)  # already at the newest
    else:
        _wipe(lib)
        target = _new(lib.settings, tmp_path, "old", lib.settings.database_url)
    assert _restore(target, folder).photos == 2
    with session_scope(target.session_factory) as s:
        assert users.authenticate(s, EMAIL, PASSWORD) is not None
        assert s.scalar(text("SELECT count(*) FROM invites")) == 0
    target.engine.dispose()

    info["revision"] = "9999"
    (snap / backup.MANIFEST).write_text(json.dumps(info))
    with pytest.raises(backup.BackupError, match="newer"):
        _restore(_new(lib.settings, tmp_path, "x"), folder)


def test_jobs_after_a_restore(lib: AppState, tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    with session_scope(lib.session_factory) as s:
        enqueue(s, "mail.send", {"to": ["a@example.org"], "subject": "x", "body": "y"}, queue="io")
        running = enqueue(s, "system.ping", {}, queue="io")
        running.status, running.locked_by = JobStatus.RUNNING, "old:1"
        s.flush()
        rid = running.id
    _run(lib, folder)
    target = _new(lib.settings, tmp_path, "new")
    _restore(target, folder)
    with session_scope(target.session_factory) as s:
        sent = s.scalars(select(Job).where(Job.kind == "mail.send")).one()
        assert sent.status == JobStatus.DEAD  # never sent twice
        again = s.get(Job, rid)
        assert again is not None
        assert (again.status, again.locked_by) == (JobStatus.QUEUED, None)


def test_damage_never_reaches_the_backup(lib: AppState, tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    store = lib.storage
    assert isinstance(store, LocalStorage)
    with session_scope(lib.session_factory) as s:
        key, other = s.scalars(select(File.storage_key).order_by(File.id).limit(2)).all()
    store.local_path(key).write_bytes(b"x" * store.size(key))
    r = _run(lib, folder)
    assert [p.split(":")[0] for p in r.problems] == [key]
    assert "checksum" in r.problems[0]

    # A good copy in the backup stays good when the archive's own file is damaged later.
    store.local_path(other).write_bytes(b"broken")
    assert len(_run(lib, folder).problems) == 1
    target = _new(lib.settings, tmp_path, "new")
    report = _restore(target, folder)
    assert [p.split(":")[0] for p in report.problems] == [key]
    assert target.storage.size(other) != len(b"broken")


def test_verify_finds_damage_and_the_next_run_repairs(lib: AppState, tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    r = _run(lib, folder)
    a, b = sorted(p for p in (folder / "files").rglob("*") if p.is_file())[:2]
    a.write_bytes(b"x" * a.stat().st_size)  # same size: only reading it tells
    b.unlink()
    found = backup.verify(folder)
    assert sorted(p.rpartition(": ")[2] for p in found.problems) == ["damaged", "missing"]
    assert _run(lib, folder).copied == 2
    assert backup.verify(folder).problems == []
    (folder / "snapshots" / r.snapshot / backup.DB).write_bytes(b"nonsense")
    assert "damaged" in backup.verify(folder).problems[0]
    with pytest.raises(backup.BackupError, match="damaged"):
        _restore(_new(lib.settings, tmp_path, "x"), folder, snapshot=r.snapshot)


def test_old_snapshots_and_their_files_go(lib: AppState, tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    _run(lib, folder)
    with session_scope(lib.session_factory) as s:  # as when a trashed photo is purged
        gone = s.scalars(select(File).limit(1)).one()
        path = folder / "files" / backup.Item(gone.storage_key, gone.sha256, gone.bytes).path
        s.delete(gone)
    assert _run(lib, folder, keep=2).removed == 0
    assert path.is_file()  # the first snapshot still needs it
    last = _run(lib, folder, keep=2)
    assert last.removed == 1
    assert not path.exists()
    assert len(backup.snapshots(folder)) == 2


def test_folders_it_refuses(lib: AppState, tmp_path: Path) -> None:
    other = tmp_path / "documents"
    other.mkdir()
    (other / "thesis.txt").write_text("mine")
    with pytest.raises(backup.BackupError, match="not empty"):
        _run(lib, other)
    assert [p.name for p in other.iterdir()] == ["thesis.txt"]
    with pytest.raises(backup.BackupError, match="outside the library"):
        _run(lib, lib.settings.library_path / "backup")
    with pytest.raises(backup.BackupError, match="Is the drive mounted"):
        _run(lib, tmp_path / "unmounted", create=False)
    assert not (tmp_path / "unmounted").exists()
    folder = tmp_path / "backup"
    _run(lib, folder)
    with backup._locked(folder), pytest.raises(backup.BackupError, match="another backup"):
        _run(lib, folder)
    stranger = _new(lib.settings, tmp_path, "stranger")
    migrate.upgrade(stranger.settings.resolved_database_url)
    with pytest.raises(backup.BackupError, match="another archive"):
        _run(stranger, folder)


def test_daily_job_and_warnings(
    lib: AppState, tmp_path: Path, session_factory: sessionmaker[Session]
) -> None:
    folder = tmp_path / "backup"
    settings = lib.settings
    settings.backup.path = folder
    settings.mail.host = "smtp.invalid"

    def tick() -> Job:
        maintenance.schedule(session_factory, settings)
        maintenance.schedule(session_factory, settings)  # one per interval
        with session_scope(session_factory) as s:
            job = s.scalars(select(Job).where(Job.kind == "maintenance.backup")).one()
            job.queue = "backup-test"
        _work(lib, ["backup-test"])
        with session_scope(session_factory) as s:
            done = s.get(Job, job.id)
            assert done is not None
            s.delete(done)
        return done

    def mails() -> int:
        with session_scope(session_factory) as s:
            return len(s.scalars(select(Job).where(Job.kind == "mail.send")).all())

    client = TestClient(create_app(lib))
    page = client.get("/login").text
    found = re.search(r'name="csrf-token" content="([^"]+)"', page)
    assert found is not None
    form = {"email": EMAIL, "password": PASSWORD, "csrf_token": found[1]}
    client.post("/login", data=form)

    assert "No backup has been made yet" in client.get("/storage").text
    done = tick()  # nobody made the first backup by hand: nothing failed, nothing written
    assert done.status == JobStatus.DONE
    assert "skipped" in (done.result or {})
    assert not folder.exists()
    assert mails() == 0
    assert "Automatic backups start after the first one" in client.get("/photos").text

    _run(lib, folder)
    assert tick().status == JobStatus.DONE
    assert "backups start after" not in client.get("/photos").text
    away = folder.rename(tmp_path / "unplugged")
    assert tick().status == JobStatus.DEAD
    assert not folder.exists()
    assert "The last backup failed." in client.get("/photos").text
    assert "Is the drive mounted" in client.get("/storage").text
    assert mails() == 1
    tick()
    assert mails() == 1  # told once, not every day

    away.rename(folder)
    assert tick().status == JobStatus.DONE
    assert "The last backup" not in client.get("/photos").text
    assert "Last finished" in client.get("/storage").text
    with session_scope(session_factory) as s:
        actions = set(s.scalars(select(AuditLog.action)))
        assert {"backup.done", "backup.failed"} <= actions
        row = s.get(Setting, backup.STATUS_KEY)
        assert row is not None
        old = (utcnow() - timedelta(days=4)).isoformat()
        row.value = {**row.value, "success_at": old}
    assert "The last backup is too old." in client.get("/photos").text


def test_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    try:
        assert runner.invoke(app, ["init", "lib"]).exit_code == 0
        get_settings.cache_clear()
        (tmp_path / "in").mkdir()
        jpeg(tmp_path / "in" / "a.jpg", width=400, height=300)
        assert runner.invoke(app, ["ingest", "in", "--process"]).exit_code == 0
        assert runner.invoke(app, ["backup", "run"]).exit_code == 2  # no folder set
        folder = str(tmp_path / "copy")
        for args, words in (
            (["backup", "run", folder], "snapshot"),
            (["backup", "list", folder], "photos"),
            (["backup", "verify", folder], "files verified"),
        ):
            r = runner.invoke(app, args)
            assert r.exit_code == 0, r.stdout
            assert words in r.stdout
        r = runner.invoke(app, ["restore", folder])
        assert r.exit_code == 1
        assert "not empty" in r.stdout
        monkeypatch.setenv("PIXELARCHIVE_LIBRARY_PATH", str(tmp_path / "fresh"))
        get_settings.cache_clear()
        r = runner.invoke(app, ["restore", folder])
        assert r.exit_code == 0, r.stdout
        assert "1 photos" in r.stdout
    finally:
        get_settings.cache_clear()


def test_photos_added_during_a_backup(lib: AppState, tmp_path: Path) -> None:
    """The snapshot is one moment: a photo that arrives while files are copied is not half in."""
    folder = tmp_path / "backup"
    added: list[Any] = []

    def progress(done: int, total: int) -> None:
        if done == 1 and not added:
            added.append(_photo(lib, tmp_path, 7))

    r = _run(lib, folder, progress=progress)
    assert added
    assert backup.manifest(folder, r.snapshot)["rows"]["assets"] == 2
    with session_scope(lib.session_factory) as s:
        assert len(s.scalars(select(Asset)).all()) == 3
    assert _run(lib, folder).copied >= 1
