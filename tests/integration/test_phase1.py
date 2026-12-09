"""Places, albums, bulk actions, trashed-asset purge, XMP sidecars and user management."""

import re
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Album,
    Asset,
    AssetMetadata,
    AssetStatus,
    AuditLog,
    File,
    FileRole,
    Role,
    User,
)
from pixelarchive.jobs import Worker
from pixelarchive.services import albums, assets, library, places, users
from pixelarchive.services.filters import Filters, facets
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from pixelarchive.timeutil import utcnow
from pixelarchive.web.routes import _safe_next
from tests.fixtures.images import CAMERA_TAGS, jpeg, picture, save

PASSWORD = "phase one password"
CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    """gps: Canon photo taken in Kuala Lumpur · plain: no metadata."""
    src = tmp_path / "src"
    src.mkdir()
    files = {
        "gps": jpeg(src / "gps.jpg", tags=CAMERA_TAGS),
        "plain": save(picture(seed=0.7), src / "plain.jpg", Q=90),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    w = Worker(session_factory, settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    return {k: v for k, v in ids.items() if v}


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, sf: sessionmaker[Session], role: Role) -> uuid.UUID:
    email = f"{role}@example.org"
    with session_scope(sf) as s:
        uid = users.create_user(s, email, PASSWORD, name=f"{role} user", role=role, actor="t").id
    token = _csrf(client, "/login")
    r = client.post(
        "/login",
        data={"email": email, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return uid


def _csrf(client: TestClient, path: str) -> str:
    return CSRF_RE.search(client.get(path).text).group(1)  # type: ignore[union-attr]


# ---------- Places and XMP ----------


def test_processing_adds_place_names_and_xmp(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    meta = session.get(AssetMetadata, lib["gps"])
    assert meta is not None
    assert (meta.city, meta.country, meta.country_code) == ("Kuala Lumpur", "Malaysia", "MY")
    plain = session.get(AssetMetadata, lib["plain"])
    assert plain is not None
    assert plain.country is None

    xmp = session.scalar(select(File).where(File.asset_id == lib["gps"], File.role == FileRole.XMP))
    assert xmp is not None
    store = LocalStorage(app_state.settings.resolved_storage_path)
    with store.open(xmp.storage_key) as f:
        text = f.read().decode()
    assert "Kuala Lumpur" in text
    assert "EOS R6" in text


def test_place_filters_and_backfill(session: Session, lib: dict[str, uuid.UUID]) -> None:
    assert {a.id for a in library.page(session, None, Filters(country="Malaysia")).assets} == {
        lib["gps"]
    }
    assert library.page(session, None, Filters(city="Paris")).assets == []
    fc = facets(session)
    assert dict(fc.countries) == {"Malaysia": 1}
    assert Filters.from_query({"country": "Malaysia", "city": "Kuala Lumpur"}).to_query() == {
        "country": "Malaysia",
        "city": "Kuala Lumpur",
    }

    meta = session.get(AssetMetadata, lib["gps"])
    assert meta is not None
    meta.country = meta.city = None
    session.commit()
    assert places.backfill(session) == 1
    assert meta.city == "Kuala Lumpur"
    assert places.backfill(session) == 0


# ---------- Albums ----------


def test_albums_service(session: Session, lib: dict[str, uuid.UUID]) -> None:
    with pytest.raises(ValueError, match="name"):
        albums.create_album(session, "   ", actor="t")
    album = albums.create_album(session, "  Family   trip ", actor="t")
    assert album.name == "Family trip"
    assert (
        albums.add_assets(session, album, [lib["gps"], lib["plain"], uuid.uuid4()], actor="t") == 2
    )
    assert albums.add_assets(session, album, [lib["gps"]], actor="t") == 0  # already there
    session.commit()

    in_album = {a.id for a in library.page(session, None, Filters(album=album.id)).assets}
    assert in_album == {lib["gps"], lib["plain"]}
    [summary] = albums.list_albums(session)
    assert summary.count == 2
    assert summary.cover is not None
    assert [a.name for a in albums.albums_of(session, lib["gps"])] == ["Family trip"]

    assert albums.remove_assets(session, album, [lib["plain"], uuid.uuid4()], actor="t") == 1
    albums.delete_album(session, album, actor="t")
    session.commit()
    assert session.get(Album, album.id) is None
    assert session.get(Asset, lib["plain"]) is not None  # photos stay
    actions = set(session.scalars(select(AuditLog.action).where(AuditLog.entity == "album")))
    assert {"album.create", "album.add", "album.remove", "album.delete"} <= actions


def test_album_pages_and_bulk_actions(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _login(client, session_factory, Role.CURATOR)
    assert "No albums yet" in client.get("/albums").text

    token = _csrf(client, "/photos")
    grid = client.get("/photos").text
    assert 'form="bulk"' in grid
    assert 'id="bulk"' in grid

    r = client.post(
        "/albums/add",
        data={
            "csrf_token": token,
            "ids": [str(lib["gps"]), str(lib["plain"])],
            "new_album": "<b>Trip</b>",
            "next": "/photos?year=2024",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/photos?year=2024"
    with session_factory() as s:
        album = s.scalar(select(Album))
        assert album is not None
        album_id = album.id

    page = client.get(f"/photos?album={album_id}").text
    assert "&lt;b&gt;Trip&lt;/b&gt;" in page
    assert "<b>Trip</b>" not in page
    assert f"/albums/{album_id}/remove" in page
    assert "&lt;b&gt;Trip&lt;/b&gt;" in client.get("/albums").text
    assert client.get(f"/photos?album={uuid.uuid4()}").status_code == 404

    r = client.post(
        f"/albums/{album_id}/remove",
        data={"csrf_token": token, "ids": str(lib["plain"])},
        follow_redirects=False,
    )
    assert r.status_code == 303
    viewer = client.get(f"/photos/{lib['gps']}").text
    assert f"/photos?album={album_id}" in viewer  # listed under Albums

    # Off-site "next" is ignored.
    r = client.post(
        "/photos/trash",
        data={"csrf_token": token, "ids": str(lib["plain"]), "next": "//evil.example"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/photos"
    with session_factory() as s:
        plain = s.get(Asset, lib["plain"])
        assert plain is not None
        assert plain.status == AssetStatus.TRASHED
        assert plain.trashed_at is not None

    r = client.post(
        f"/albums/{album_id}/delete", data={"csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 303
    with session_factory() as s:
        assert s.get(Album, album_id) is None


def test_viewer_cannot_change_albums_or_trash(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _login(client, session_factory, Role.VIEWER)
    token = _csrf(client, "/photos")
    assert 'id="bulk"' not in client.get("/photos").text
    for path in ("/albums", "/albums/add", "/photos/trash"):
        r = client.post(path, data={"csrf_token": token, "ids": str(lib["gps"]), "name": "x"})
        assert r.status_code == 403, path


def test_contributor_cannot_trash(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _login(client, session_factory, Role.CONTRIBUTOR)
    token = _csrf(client, "/photos")
    grid = client.get("/photos").text
    assert 'id="bulk"' in grid
    assert "/photos/trash" not in grid
    r = client.post("/photos/trash", data={"csrf_token": token, "ids": str(lib["gps"])})
    assert r.status_code == 403


# ---------- Trashed-asset purge ----------


def test_trashed_assets_are_purged_after_retention(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    settings = app_state.settings
    store = LocalStorage(settings.resolved_storage_path)
    assets.trash_assets(session, [lib["plain"]], actor="t", reason="test")
    session.commit()
    keys = [
        f.storage_key for f in session.scalars(select(File).where(File.asset_id == lib["plain"]))
    ]
    assert keys
    assert all(store.exists(k) for k in keys)

    # Still inside the retention period: nothing happens.
    assert assets.purge_due(session, settings).purged == 0
    # Restoring clears the trash time.
    assert assets.restore_asset(session, lib["plain"], actor="t")
    plain = session.get(Asset, lib["plain"])
    assert plain is not None
    assert plain.trashed_at is None
    assets.trash_assets(session, [lib["plain"]], actor="t", reason="test")
    session.commit()

    later = utcnow() + timedelta(days=settings.compression.trash_days + 1)
    report = assets.purge_due(session, settings, now=later)
    session.commit()
    assets.delete_files(store, report.storage_keys)
    assert report.purged == 1
    assert report.bytes_freed > 0
    assert session.get(Asset, lib["plain"]) is None
    assert not any(store.exists(k) for k in keys)
    assert session.get(Asset, lib["gps"]) is not None  # not trashed, untouched
    entry = session.scalar(select(AuditLog).where(AuditLog.action == "asset.purge"))
    assert entry is not None
    assert entry.before is not None
    assert entry.before["original_filename"] == "plain.jpg"


# ---------- Users and account ----------


def test_user_rules(session: Session) -> None:
    admin = users.create_user(
        session, "a@example.org", PASSWORD, name="A", role=Role.ADMIN, actor="t"
    )
    other = users.create_user(
        session, "b@example.org", PASSWORD, name="B", role=Role.VIEWER, actor="t"
    )
    with pytest.raises(ValueError, match="admin"):
        users.set_role(session, admin, Role.VIEWER, actor="t")
    with pytest.raises(ValueError, match="own account"):
        users.set_active(session, admin, False, actor="t", by=admin)
    users.set_role(session, other, Role.ADMIN, actor="t")
    users.set_role(session, admin, Role.CURATOR, actor="t")  # another admin exists now
    users.set_active(session, admin, False, actor="t", by=other)
    session.commit()
    assert users.get_user(session, admin.id) is None
    assert users.authenticate(session, "a@example.org", PASSWORD) is None

    with pytest.raises(ValueError, match="current password"):
        users.change_password(session, other, "wrong password!", "a new password")
    with pytest.raises(ValueError, match="10"):
        users.change_password(session, other, PASSWORD, "short")
    users.change_password(session, other, PASSWORD, "a new password")
    assert users.authenticate(session, "b@example.org", "a new password") is not None


def test_users_page_and_account(client: TestClient, session_factory: sessionmaker[Session]) -> None:
    me = _login(client, session_factory, Role.ADMIN)
    token = _csrf(client, "/users")
    r = client.post(
        "/users",
        data={
            "csrf_token": token,
            "name": "New Curator",
            "email": "New@Example.org",
            "password": "first password",
            "role": "curator",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    with session_factory() as s:
        new = s.scalar(select(User).where(User.email == "new@example.org"))
        assert new is not None
        assert new.role == Role.CURATOR
        new_id = new.id
    page = client.get("/users").text
    assert "New Curator" in page
    assert f"/users/{new_id}/active" in page
    assert f"/users/{me}/active" not in page  # no deactivate button for yourself

    bad = client.post("/users", data={"csrf_token": token, "email": "x", "password": "p"})
    assert bad.status_code == 422
    assert "valid email" in bad.text
    assert (
        client.post(f"/users/{new_id}/role", data={"csrf_token": token, "role": "god"}).status_code
        == 422
    )

    client.post(f"/users/{new_id}/role", data={"csrf_token": token, "role": "viewer"})
    client.post(f"/users/{new_id}/active", data={"csrf_token": token})
    with session_factory() as s:
        new = s.get(User, new_id)
        assert new is not None
        assert new.role == Role.VIEWER
        assert not new.is_active

    # Last admin cannot demote themselves.
    client.post(f"/users/{me}/role", data={"csrf_token": token, "role": "viewer"})
    with session_factory() as s:
        assert s.get(User, me).role == Role.ADMIN  # type: ignore[union-attr]

    wrong = client.post(
        "/account/password",
        data={"csrf_token": token, "current": "nope", "new": "x" * 12, "confirm": "x" * 12},
    )
    assert wrong.status_code == 422
    assert "not correct" in wrong.text
    ok = client.post(
        "/account/password",
        data={"csrf_token": token, "current": PASSWORD, "new": "x" * 12, "confirm": "x" * 12},
        follow_redirects=False,
    )
    assert ok.status_code == 303


def test_users_page_is_admin_only(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _login(client, session_factory, Role.CURATOR)
    assert client.get("/users").status_code == 403
    assert client.get("/account").status_code == 200


def test_upload_skips_blank_camera_part(
    client: TestClient, session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    _login(client, session_factory, Role.CONTRIBUTOR)
    token = _csrf(client, "/upload")
    photo = save(picture(seed=0.9), tmp_path / "phone.jpg", Q=85)
    # Built by hand: a browser sends an untouched file input as a part with filename="",
    # which httpx cannot produce.
    boundary = "pa-test-boundary"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\n'
        f"{token}\r\n".encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="phone.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n".encode()
        + photo.read_bytes()
        + b"\r\n",
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename=""\r\n'
        "Content-Type: application/octet-stream\r\n\r\n\r\n".encode(),
        f"--{boundary}--\r\n".encode(),
    ]
    r = client.post(
        "/upload",
        content=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert r.status_code == 200
    assert "phone.jpg" in r.text
    assert r.text.count('class="list-item"') == 1  # the empty part is not listed as skipped


def test_safe_next() -> None:
    assert _safe_next("/photos?album=1") == "/photos?album=1"
    for bad in ("//evil.example", "/\\evil.example", "https://evil.example", "", None):
        assert _safe_next(bad) == "/photos"
