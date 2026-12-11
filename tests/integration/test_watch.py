"""Watch folders (ADR 0016): new images in a server folder are imported on a schedule; the
folder's files are only read."""

import os
import re
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    AlbumAsset,
    Asset,
    AuditLog,
    Job,
    Role,
    WatchFile,
    WatchFolder,
)
from pixelarchive.jobs import Worker
from pixelarchive.services import albums, collections, users, watch
from tests.fixtures.images import jpeg

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


@pytest.fixture
def inbox(tmp_path: Path, app_state: AppState) -> Path:
    root = tmp_path / "import"
    (root / "scanner" / "2024").mkdir(parents=True)
    app_state.settings.ingest.watch_roots = [root]
    app_state.settings.ingest.watch_settle_seconds = 0
    return root / "scanner"


def _old(path: Path) -> Path:
    """Backdate a file so it counts as finished writing."""
    t = time.time() - 120
    os.utime(path, (t, t))
    return path


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _add(sf: sessionmaker[Session], app_state: AppState, path: Path, **kw: object) -> uuid.UUID:
    with session_scope(sf) as s:
        f = watch.create(s, app_state.settings, str(path), actor="t", **kw)  # type: ignore[arg-type]
        watch.request_scan(s, f, now=True)
        return f.id


def _count(sf: sessionmaker[Session], model: type) -> int:
    with sf() as s:
        return int(s.scalar(select(func.count()).select_from(model)) or 0)


def test_imports_new_files_and_leaves_the_folder_alone(
    inbox: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    a = _old(jpeg(inbox / "a.jpg", seed=1))
    b = _old(jpeg(inbox / "2024" / "b.jpg", seed=2))
    (inbox / "notes.txt").write_text("not a photo")
    _old(inbox / "notes.txt")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (a, b)}
    with session_scope(session_factory) as s:
        cid = collections.create_collection(s, "Imbasan", actor="t").id
        aid = albums.create_album(s, "Dari pengimbas", actor="t").id
    fid = _add(session_factory, app_state, inbox, collection_id=cid, album_id=aid)
    _work(session_factory, app_state)

    with session_factory() as s:
        assets = list(s.scalars(select(Asset)))
        assert sorted(x.original_filename for x in assets) == ["a.jpg", "b.jpg"]
        assert {x.collection_id for x in assets} == {cid}
        assert s.scalar(select(func.count()).select_from(AlbumAsset)) == 2
        f = s.get(WatchFolder, fid)
        assert f is not None
        assert f.imported == 2
        assert f.last_scan_at is not None
        assert f.last_error is None
    # Only read: same bytes, same times, nothing moved.
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (a, b)} == before
    assert (inbox / "notes.txt").exists()

    # The next scan skips what it saw; a new file is imported.
    _old(jpeg(inbox / "c.jpg", seed=3))
    with session_scope(session_factory) as s:
        f = s.get(WatchFolder, fid)
        assert f is not None
        watch.request_scan(s, f, now=True)
    _work(session_factory, app_state)
    assert _count(session_factory, Asset) == 3
    with session_factory() as s:
        last = s.scalars(
            select(Job).where(Job.kind == "watch.scan").order_by(Job.created_at.desc())
        ).first()
        assert last is not None
        assert last.result is not None
        assert last.result["new"] == 1
        assert last.result["unchanged"] == 2


def test_waits_for_files_still_being_written(
    inbox: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    app_state.settings.ingest.watch_settle_seconds = 60
    jpeg(inbox / "fresh.jpg")  # modified just now
    _old(jpeg(inbox / "done.jpg", seed=1))
    _add(session_factory, app_state, inbox, recursive=False)
    _work(session_factory, app_state)
    with session_factory() as s:
        assert list(s.scalars(select(Asset.original_filename))) == ["done.jpg"]
        assert list(s.scalars(select(WatchFile.rel_path))) == ["done.jpg"]  # fresh: next time


def test_big_folders_go_in_batches(
    inbox: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    app_state.settings.ingest.watch_batch = 1
    for i in range(3):
        _old(jpeg(inbox / f"{i}.jpg", seed=i))
    _add(session_factory, app_state, inbox)
    _work(session_factory, app_state)
    assert _count(session_factory, Asset) == 3
    with session_factory() as s:
        scans = s.scalar(select(func.count()).where(Job.kind == "watch.scan"))
    assert scans == 3  # one file each; the last finds no more and queues no follow-up


def test_only_folders_inside_the_roots(
    tmp_path: Path, inbox: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    settings = app_state.settings
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    sneaky = inbox / "link"
    sneaky.symlink_to(outside)
    with session_scope(session_factory) as s:
        for bad, why in (
            (str(outside), "ingest.watch_roots"),
            (str(sneaky), "ingest.watch_roots"),  # a link out of the root
            ("scanner", "full path"),
            (str(inbox / "missing"), "does not exist"),
            ("", "Enter"),
        ):
            with pytest.raises(ValueError, match=why):
                watch.create(s, settings, bad, actor="t")
        watch.create(s, settings, str(inbox), actor="t")
        with pytest.raises(ValueError, match="already watched"):
            watch.create(s, settings, str(inbox) + "/", actor="t")
    settings.ingest.watch_roots = [settings.library_path]
    with pytest.raises(ValueError, match="archive's own files"):
        watch.check_path(settings, str(settings.resolved_storage_path))


def test_schedule_and_problems(
    inbox: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        on = watch.create(s, app_state.settings, str(inbox), actor="t").id
        paused_path = inbox / "2024"
        paused = watch.create(s, app_state.settings, str(paused_path), actor="t")
        paused.enabled = False
    assert watch.schedule(session_factory) == 1
    assert watch.schedule(session_factory) == 1  # same bucket: the job is not doubled
    with session_factory() as s:
        assert s.scalar(select(func.count()).where(Job.kind == "watch.scan")) == 1
    _work(session_factory, app_state)
    assert watch.schedule(session_factory) == 0  # scanned just now: not due yet

    # The folder disappears (an unmounted share): noted once, no retry storm.
    inbox.rename(inbox.with_name("gone"))
    for _ in range(2):
        with session_scope(session_factory) as s:
            f = s.get(WatchFolder, on)
            assert f is not None
            watch.request_scan(s, f, now=True)
        _work(session_factory, app_state)
    with session_factory() as s:
        f = s.get(WatchFolder, on)
        assert f is not None
        assert f.last_error is not None
        assert "does not exist" in f.last_error
        errors = s.scalar(select(func.count()).where(AuditLog.action == "watch.error"))
        failed = s.scalar(
            select(func.count()).where(Job.kind == "watch.scan", Job.status != "done")
        )
    assert errors == 1
    assert failed == 0


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def test_watch_page(
    client: TestClient, inbox: Path, session_factory: sessionmaker[Session]
) -> None:
    with session_scope(session_factory) as s:
        users.create_user(
            s, "a@example.org", "watch tester pw", name="A", role=Role.ADMIN, actor="t"
        )
    token = CSRF_RE.search(client.get("/login").text)
    assert token is not None
    client.post(
        "/login",
        data={"email": "a@example.org", "password": "watch tester pw", "csrf_token": token[1]},
    )
    page = client.get("/watch")
    assert page.status_code == 200
    assert "No watch folders yet" in page.text
    assert 'href="/watch"' in page.text  # in the navigation
    token = CSRF_RE.search(page.text)
    assert token is not None
    csrf = token[1]
    bad = client.post("/watch", data={"csrf_token": csrf, "path": "/etc"})
    assert bad.status_code == 422
    assert "ingest.watch_roots" in bad.text
    r = client.post(
        "/watch",
        data={
            "csrf_token": csrf,
            "path": str(inbox),
            "interval_minutes": "15",
            "recursive": "true",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    with session_factory() as s:
        f = s.scalar(select(WatchFolder))
        assert f is not None
        assert f.interval_minutes == 15
        assert s.scalar(select(func.count()).where(Job.kind == "watch.scan")) == 1
    fid = f.id
    assert str(inbox) in client.get("/watch").text
    client.post(f"/watch/{fid}/enabled", data={"csrf_token": csrf})
    with session_factory() as s:
        f = s.get(WatchFolder, fid)
        assert f is not None
        assert f.enabled is False
    client.post(f"/watch/{fid}/delete", data={"csrf_token": csrf})
    assert _count(session_factory, WatchFolder) == 0
    assert inbox.is_dir()
