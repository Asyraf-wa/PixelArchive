"""Storage policy (ADR 0014): originals the archival copy rebuilds exactly are removed by
default; collections choose their own policy in the UI and can apply it to photos there."""

import re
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
    Asset,
    AuditLog,
    Collection,
    CompressionMode,
    File,
    FileRole,
    Job,
    OriginalState,
    Role,
)
from pixelarchive.jobs import Worker
from pixelarchive.services import collections, renditions, stats, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import jpeg

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _ingest(
    tmp_path: Path,
    sf: sessionmaker[Session],
    app_state: AppState,
    name: str,
    collection_id: uuid.UUID | None = None,
    seed: float = 0.0,
    tags: dict[str, str] | None = None,
) -> uuid.UUID:
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    asset_id = ingestor.ingest_file(
        jpeg(tmp_path / name, seed=seed, tags=tags), collection_id=collection_id
    ).asset_id
    assert asset_id is not None
    _work(sf, app_state)
    return asset_id


def _state(sf: sessionmaker[Session], asset_id: uuid.UUID) -> str:
    with session_scope(sf) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        assert archival.exactness == "bytes"
        return str(a.original_state)


def test_exact_originals_go_by_default(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    loose = _ingest(tmp_path, session_factory, app_state, "a.jpg")
    assert _state(session_factory, loose) == OriginalState.TRASH
    # Still listed over REST, served rebuilt from the archival JPEG XL.
    from pixelarchive.api.v1.schemas import _rebuilt_original

    with session_scope(session_factory) as s:
        a = s.get(Asset, loose)
        assert a is not None
        listed = _rebuilt_original(a)
        assert [f.sha256 for f in listed] == [a.sha256_original]
    with session_scope(session_factory) as s:
        c = collections.create_collection(s, "Rekod", actor="t")  # new: removes by default
        assert c.remove_originals is True
        cid = c.id
    kept_too = _ingest(tmp_path, session_factory, app_state, "b.jpg", cid, seed=1)
    assert _state(session_factory, kept_too) == OriginalState.TRASH


def test_library_default_can_keep_originals(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    app_state.settings.compression.remove_originals = False
    asset_id = _ingest(tmp_path, session_factory, app_state, "a.jpg")
    assert _state(session_factory, asset_id) == OriginalState.KEPT


def test_changed_policy_applies_to_photos_already_there(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        cid = collections.create_collection(s, "Simpan", actor="t", remove_originals=False).id
    asset_id = _ingest(tmp_path, session_factory, app_state, "a.jpg", cid)
    assert _state(session_factory, asset_id) == OriginalState.KEPT
    with session_scope(session_factory) as s:
        c = s.get(Collection, cid)
        assert c is not None
        changed = collections.update_policy(
            s,
            c,
            name="Simpan",
            description=None,
            mode="archival",
            remove_originals=True,
            quality_threshold=None,
            confirmed=False,  # archival: nothing is lost, no confirmation needed
            actor="t",
        )
        assert changed
        assert collections.apply_policy(s, c, actor="t") == 1
    _work(session_factory, app_state)
    assert _state(session_factory, asset_id) == OriginalState.TRASH
    # Applying again finds nothing more to do and keeps the trash date.
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        first = next(f.trashed_at for f in a.files if f.role == FileRole.ORIGINAL)
        c = s.get(Collection, cid)
        assert c is not None
        collections.apply_policy(s, c, actor="t")
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        assert next(f.trashed_at for f in a.files if f.role == FileRole.ORIGINAL) == first


def test_lossy_removal_needs_confirmation(session_factory: sessionmaker[Session]) -> None:
    with session_scope(session_factory) as s:
        c = collections.create_collection(s, "Majlis", actor="t")
        args = {
            "name": "Majlis",
            "description": "",
            "mode": "balanced",
            "remove_originals": True,
            "quality_threshold": None,
            "actor": "t",
        }
        with pytest.raises(ValueError, match="Confirm"):
            collections.update_policy(s, c, confirmed=False, **args)  # type: ignore[arg-type]
        assert collections.update_policy(s, c, confirmed=True, **args)  # type: ignore[arg-type]
        assert c.compression_mode == CompressionMode.BALANCED
        # Renaming alone is not a policy change.
        args["name"] = "Majlis rasmi"
        assert not collections.update_policy(s, c, confirmed=False, **args)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="0 to 100"):
            collections.update_policy(
                s,
                c,
                confirmed=True,
                **{**args, "quality_threshold": 120.0},  # type: ignore[arg-type]
            )


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def test_policy_pages(
    client: TestClient, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        users.create_user(
            s, "a@example.org", "storage tester", name="A", role=Role.ADMIN, actor="t"
        )
        cid = collections.create_collection(s, "Lama", actor="t", remove_originals=False).id
    token = CSRF_RE.search(client.get("/login").text)
    assert token is not None
    client.post(
        "/login",
        data={"email": "a@example.org", "password": "storage tester", "csrf_token": token[1]},
    )
    page = client.get(f"/storage/collections/{cid}")
    assert page.status_code == 200
    token = CSRF_RE.search(page.text)
    assert token is not None
    r = client.post(
        f"/storage/collections/{cid}",
        data={
            "csrf_token": token[1],
            "name": "Lama",
            "mode": "aggressive",
            "remove_originals": "1",
            "apply": "1",
        },
        follow_redirects=False,
    )
    assert r.headers["location"] == f"/storage/collections/{cid}"  # not confirmed: refused
    with session_scope(session_factory) as s:
        c = s.get(Collection, cid)
        assert c is not None
        assert c.compression_mode == "archival"
    r = client.post(
        "/storage/collections",
        data={
            "csrf_token": token[1],
            "name": "Rekod Rasmi",
            "mode": "archival",
            "remove_originals": "1",
        },
        follow_redirects=False,
    )
    with session_scope(session_factory) as s:
        made = s.scalar(select(Collection).where(Collection.name == "Rekod Rasmi"))
        assert made is not None
        assert made.remove_originals is True
    assert r.headers["location"] == f"/storage/collections/{made.id}"
    storage = client.get("/storage").text
    assert f"/storage/collections/{cid}" in storage
    title = storage.split("</title>")[0]
    assert "New collection" not in title  # the form sits in the page, not the tab title
    assert 'action="/storage/collections"' in storage.split("</title>")[1]
    policy = client.get(f"/storage/collections/{cid}").text
    assert "Storage for these 0 photos" in policy
    assert 'aria-current="true"' in policy
    assert "(balanced about 42%, aggressive" in policy
    assert "{}maller" not in policy  # a bare % in a translated string
    r = client.post(
        "/storage/collections/default",
        data={"csrf_token": token[1], "mode": "archival", "remove_originals": "1", "apply": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Job)) == 0  # no photos, nothing queued


def test_projection_measures_now_and_estimates_the_rest(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        cid = collections.create_collection(s, "Simpan", actor="t", remove_originals=False).id
    asset_id = _ingest(tmp_path, session_factory, app_state, "a.jpg", cid)
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        stored = sum(f.bytes for f in a.files if f.trashed_at is None)
        options = stats.projections(s, cid, mode="archival", remove_originals=False)
        usage = next(u for u in stats.collection_usage(s) if u.id == cid)
    by = {(p.mode, p.remove_originals): p for p in options if p.max_edge is None}
    sized = {(p.mode, p.max_edge): p for p in options if p.max_edge}
    assert set(sized) == {("balanced", 3000), ("balanced", 2048), ("aggressive", 2048)}
    # The 1200 px test photo is under every limit: a size limit saves nothing on it.
    assert sized[("balanced", 2048)].bytes == by[("balanced", True)].bytes
    now = by[("archival", False)]
    assert now.current
    assert not now.estimated
    assert now.bytes == stored
    exact = by[("archival", True)]
    assert not exact.estimated  # the lossless copy exists: measured
    assert now.bytes - exact.bytes == a.bytes_original
    assert usage.lossless_saving == a.bytes_original
    assert by[("balanced", True)].estimated
    assert by[("aggressive", True)].bytes < by[("balanced", True)].bytes < exact.bytes


def test_previews_rebuilt_from_the_archival_copy(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    media = app_state.settings.media
    rotated = {"Orientation#": "6"}
    asset_id = _ingest(tmp_path, session_factory, app_state, "a.jpg", tags=rotated)
    assert _state(session_factory, asset_id) == OriginalState.TRASH  # only the JXL is left
    with session_scope(session_factory) as s:
        assert renditions.stale(s, media)[0] == 0
        old_keys = {f.storage_key for f in s.scalars(select(File).where(File.role == "access"))}
    media.access, media.access_quality = 640, 40
    with session_scope(session_factory) as s:
        n, _ = renditions.stale(s, media)
        assert n == 1
        assert renditions.refresh(s, media, actor="t") == 1
    _work(session_factory, app_state)
    storage = LocalStorage(app_state.settings.resolved_storage_path)
    with session_scope(session_factory) as s:
        assert renditions.stale(s, media)[0] == 0
        a = s.get(Asset, asset_id)
        assert a is not None
        access = a.file(FileRole.ACCESS)
        assert access is not None
        assert access.storage_key.endswith(".access-640q40.avif")
        assert (access.width, access.height) == (480, 640)  # EXIF orientation applied
        assert storage.exists(access.storage_key)
        assert all(not storage.exists(k) for k in old_keys)
        assert s.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "asset.renditions")
        )
    # Asking again changes nothing.
    with session_scope(session_factory) as s:
        assert renditions.refresh(s, media, actor="t") == 0


def test_mode_change_after_removal_restores_the_original_first(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        cid = collections.create_collection(s, "Majlis", actor="t").id
    asset_id = _ingest(tmp_path, session_factory, app_state, "a.jpg", cid)
    assert _state(session_factory, asset_id) == OriginalState.TRASH
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        for f in a.files:  # as if the trash had been purged: only the JXL rebuilds it
            if f.role == FileRole.ORIGINAL:
                s.delete(f)
        a.original_state = OriginalState.RECONSTRUCTIBLE
        c = s.get(Collection, cid)
        assert c is not None
        collections.update_policy(
            s,
            c,
            name="Majlis",
            description=None,
            mode="balanced",
            remove_originals=True,
            quality_threshold=10.0,  # the test picture is noise: let any encode pass
            confirmed=True,
            actor="t",
        )
        collections.apply_policy(s, c, actor="t")
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        assert archival.exactness == "visual"
        # The rebuilt original is back, in trash: restorable for the trash period.
        trashed = [f for f in a.files if f.role == FileRole.ORIGINAL and f.trashed_at]
        assert len(trashed) == 1
        assert trashed[0].sha256 == a.sha256_original
        actions = list(
            s.scalars(
                select(AuditLog.action).where(AuditLog.entity_id == str(a.id)).order_by(AuditLog.id)
            )
        )
    last_trash = len(actions) - 1 - actions[::-1].index("original.trash")
    assert actions.index("original.restore") < last_trash  # restored, then trashed again
