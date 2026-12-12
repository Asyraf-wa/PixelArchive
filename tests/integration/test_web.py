"""Web UI: first-run setup, sign in, CSRF, roles, grid, viewer, media, upload, system pages."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Job, JobStatus, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import users
from tests.fixtures.images import jpeg

ADMIN = ("admin@example.org", "correct horse battery")
CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


def _csrf(client: TestClient, path: str = "/login") -> str:
    m = CSRF_RE.search(client.get(path).text)
    assert m, "page has no CSRF meta tag"
    return m.group(1)


def _login(client: TestClient, email: str, password: str) -> None:
    token = _csrf(client)
    r = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _make_user(sf: sessionmaker[Session], email: str, password: str, role: Role) -> None:
    with session_scope(sf) as s:
        users.create_user(s, email, password, name="Test User", role=role, actor="test")


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


@pytest.fixture
def admin(client: TestClient, session_factory: sessionmaker[Session]) -> TestClient:
    _make_user(session_factory, *ADMIN, Role.ADMIN)
    _login(client, *ADMIN)
    return client


def _run_jobs(session_factory: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(session_factory, app_state.settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _upload(client: TestClient, path: Path) -> str:
    token = _csrf(client, "/upload")
    with path.open("rb") as f:
        r = client.post(
            "/upload", data={"csrf_token": token}, files={"files": (path.name, f, "image/jpeg")}
        )
    assert r.status_code == 200, r.text
    return r.text


def test_first_run_setup_creates_admin(client: TestClient) -> None:
    r = client.get("/photos", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login")
    r = client.get("/login", follow_redirects=False)
    assert r.headers["location"] == "/setup"

    token = _csrf(client, "/setup")
    bad = client.post(
        "/setup", data={"name": "A", "email": "a@b.c", "password": "short", "csrf_token": token}
    )
    assert bad.status_code == 422
    assert "10 characters" in bad.text

    r = client.post(
        "/setup",
        data={"name": "Aina Admin", "email": ADMIN[0], "password": ADMIN[1], "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/upload"
    page = client.get("/upload")
    assert page.status_code == 200
    assert "Aina Admin" in page.text
    # Setup is closed once an account exists.
    assert client.get("/setup", follow_redirects=False).headers["location"] == "/login"


def test_csrf_is_required(client: TestClient, session_factory: sessionmaker[Session]) -> None:
    _make_user(session_factory, *ADMIN, Role.ADMIN)
    client.get("/login")
    r = client.post("/login", data={"email": ADMIN[0], "password": ADMIN[1]})
    assert r.status_code == 403
    r = client.post("/login", data={"email": ADMIN[0], "password": ADMIN[1], "csrf_token": "nope"})
    assert r.status_code == 403


def test_login_rejects_wrong_password_and_blocks_open_redirect(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _make_user(session_factory, *ADMIN, Role.ADMIN)
    token = _csrf(client)
    r = client.post(
        "/login", data={"email": ADMIN[0], "password": "wrong password!", "csrf_token": token}
    )
    assert r.status_code == 401
    assert "Wrong email or password" in r.text
    r = client.post(
        "/login",
        data={
            "email": ADMIN[0],
            "password": ADMIN[1],
            "csrf_token": token,
            "next": "//evil.example/x",
        },
        follow_redirects=False,
    )
    assert r.headers["location"] == "/photos"


def test_logout(admin: TestClient) -> None:
    token = _csrf(admin, "/photos")
    assert (
        admin.post("/logout", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    )
    assert admin.get("/photos", follow_redirects=False).status_code == 303


def test_empty_library_shows_empty_state(admin: TestClient) -> None:
    r = admin.get("/photos")
    assert r.status_code == 200
    assert "No photos yet" in r.text


def test_upload_process_grid_viewer_media(
    admin: TestClient, tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    src = jpeg(tmp_path / "beach.jpg", width=900, height=600)
    assert "Added" in _upload(admin, src)
    assert "Already archived" in _upload(admin, src)
    # Before the worker runs the grid says photos are still processing.
    assert "still processing" in admin.get("/photos").text

    _run_jobs(session_factory, app_state)
    grid = admin.get("/photos").text
    m = re.search(r'href="/photos/([0-9a-f-]{36})"', grid)
    assert m, grid
    asset_id = m.group(1)
    assert f"/media/{asset_id}/thumb_s" in grid
    assert 'alt="beach.jpg"' in grid

    viewer = admin.get(f"/photos/{asset_id}")
    assert viewer.status_code == 200
    assert "Archival copy" in viewer.text
    assert "Rebuilds the original byte for byte" in viewer.text

    thumb = admin.get(f"/media/{asset_id}/thumb_s")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/avif"
    assert "immutable" in thumb.headers["cache-control"]
    again = admin.get(
        f"/media/{asset_id}/thumb_s", headers={"If-None-Match": thumb.headers["etag"]}
    )
    assert again.status_code == 304

    original = admin.get(f"/media/{asset_id}/original?download=1")
    assert original.content == src.read_bytes()
    assert "beach.jpg" in original.headers["content-disposition"]
    assert admin.get(f"/media/{asset_id}/nonsense").status_code == 404


def test_grid_pages_with_cursor(
    admin: TestClient,
    tmp_path: Path,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pixelarchive.services import library

    for i in range(3):
        _upload(admin, jpeg(tmp_path / f"p{i}.jpg", width=300, height=200, seed=i * 3.0))
    _run_jobs(session_factory, app_state)
    monkeypatch.setattr(library, "PAGE_SIZE", 2)
    first = admin.get("/photos").text
    m = re.search(r'hx-get="(/photos\?cursor=[^"]+)"', first)
    assert m, "first page should link to the next one"
    nxt = admin.get(m.group(1).replace("&amp;", "&"), headers={"HX-Request": "true"})
    assert nxt.status_code == 200
    assert "<html" not in nxt.text  # partial only
    ids_first = set(re.findall(r'href="/photos/([0-9a-f-]{36})"', first))
    ids_next = set(re.findall(r'href="/photos/([0-9a-f-]{36})"', nxt.text))
    assert len(ids_first) == 2
    assert len(ids_next) == 1
    assert not ids_first & ids_next


def test_viewer_role_cannot_upload(
    client: TestClient, session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    _make_user(session_factory, "viewer@example.org", "viewer password", Role.VIEWER)
    _login(client, "viewer@example.org", "viewer password")
    assert client.get("/upload").status_code == 403
    assert 'href="/upload"' not in client.get("/photos").text


def test_system_pages_and_retry(admin: TestClient, session_factory: sessionmaker[Session]) -> None:
    with session_scope(session_factory) as s:
        s.add(
            Job(
                kind="asset.process",
                queue="cpu",
                status=JobStatus.DEAD,
                attempts=5,
                last_error="boom",
                payload={},
            )
        )
    storage = admin.get("/storage")
    assert storage.status_code == 200
    assert "Saved by compression" in storage.text
    jobs = admin.get("/jobs?problems=1")
    assert jobs.status_code == 200
    assert "boom" in jobs.text
    assert "Retry failed" in jobs.text
    partial = admin.get("/jobs", headers={"HX-Request": "true"})
    assert "<html" not in partial.text

    token = _csrf(admin, "/jobs")
    r = admin.post("/jobs/retry", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    with session_factory() as s:
        job = s.query(Job).one()
        assert job.status == JobStatus.QUEUED
        assert job.attempts == 0


def test_malay_and_error_page(admin: TestClient) -> None:
    r = admin.get("/photos?lang=ms")
    assert 'lang="ms"' in r.text
    assert "Belum ada gambar" in r.text
    assert admin.cookies.get("lang") == "ms"
    assert "Storan" in admin.get("/storage").text  # remembered by the cookie

    missing = admin.get(
        "/photos/00000000-0000-7000-8000-000000000000", headers={"Accept": "text/html"}
    )
    assert missing.status_code == 404
    assert "Halaman tidak dijumpai" in missing.text
    api = admin.get("/media/00000000-0000-7000-8000-000000000000/thumb_s")
    assert api.status_code == 404
    assert api.headers["content-type"] == "application/json"


def _upload_many(client: TestClient, paths: list[Path], **data: str) -> str:
    token = _csrf(client, "/upload")
    handles = [p.open("rb") for p in paths]
    try:
        files = [("files", (p.name, h, "image/jpeg")) for p, h in zip(paths, handles, strict=True)]
        r = client.post("/upload", data={"csrf_token": token, **data}, files=files)
    finally:
        for h in handles:
            h.close()
    assert r.status_code == 200, r.text
    return r.text


def test_upload_into_an_album(
    admin: TestClient, tmp_path: Path, session_factory: sessionmaker[Session]
) -> None:
    from sqlalchemy import func, select

    from pixelarchive.db.models import Album, AlbumAsset, AuditLog
    from pixelarchive.services import albums
    from pixelarchive.services.filters import Filters

    form = admin.get("/upload").text
    assert 'name="album"' in form
    assert "New album…" in form

    batch = [jpeg(tmp_path / f"a{i}.jpg", width=300, height=200, seed=i * 2.0) for i in range(3)]
    page = _upload_many(admin, batch, album="new", new_album="  Hari   Raya 2026 ")
    assert "3 photos added to Hari Raya 2026." in page
    with session_scope(session_factory) as s:
        album = s.scalar(select(Album).where(Album.name == "Hari Raya 2026"))
        assert album is not None
        album_id = album.id
        assert s.scalar(select(func.count()).where(AlbumAsset.album_id == album_id)) == 3
        assert s.scalar(select(func.count()).where(AuditLog.action == "album.add")) == 1
    # The picker comes back with the new album chosen, so the next batch does not make another.
    assert 'hx-swap-oob="outerHTML"' in page
    assert f'value="{album_id}" selected' in page

    # An existing album: new photos and ones already archived both go in.
    more = [batch[0], jpeg(tmp_path / "b.jpg", width=300, height=200, seed=9.0)]
    page = _upload_many(admin, more, album=str(album_id))
    assert "Already archived" in page
    assert "1 photo added to Hari Raya 2026." in page
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).where(AlbumAsset.album_id == album_id)) == 4
        assert s.scalar(select(func.count()).select_from(Album)) == 1

    # Bad choices are refused before anything is stored.
    with session_scope(session_factory) as s:
        smart = albums.create_smart_album(s, "Pantai", query="beach", filters=Filters(), actor="t")
        smart_id = smart.id
    for choice, extra in ((str(smart_id), {}), ("not-an-id", {}), ("new", {"new_album": " "})):
        page = _upload_many(admin, [jpeg(tmp_path / "c.jpg", seed=5.0)], album=choice, **extra)
        assert "Added" not in page
        assert 'role="alert"' in page
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Album)) == 2  # no album from a failure

    # No album chosen: nothing about albums in the result.
    page = _upload_many(admin, [jpeg(tmp_path / "d.jpg", seed=7.0)])
    assert "added to" not in page
