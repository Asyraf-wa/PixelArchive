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
    Collection,
    CompressionMode,
    FileRole,
    Job,
    OriginalState,
    Role,
)
from pixelarchive.jobs import Worker
from pixelarchive.services import collections, users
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
) -> uuid.UUID:
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    asset_id = ingestor.ingest_file(
        jpeg(tmp_path / name, seed=seed), collection_id=collection_id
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
    r = client.post("/storage/default/apply", data={"csrf_token": token[1]}, follow_redirects=False)
    assert r.status_code == 303
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Job)) == 0  # no photos, nothing queued
