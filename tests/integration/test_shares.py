"""Share links (ADR 0019): albums or chosen photos shown to people without an account, with
expiry, password, watermark, optional download, and ID numbers always hidden."""

import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
import pyvips
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, AuditLog, FileRole, Role, ShareLink, User
from pixelarchive.jobs import Worker
from pixelarchive.media import redact
from pixelarchive.services import albums, sensitive, shares, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from pixelarchive.timeutil import utcnow
from tests.fixtures.images import jpeg

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PW = "share tester pw"


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _photos(
    tmp_path: Path, sf: sessionmaker[Session], app_state: AppState, n: int = 3
) -> list[uuid.UUID]:
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    ids = []
    for i in range(n):
        src = jpeg(tmp_path / f"p{i}.jpg", width=1200 + 40 * i, height=900, seed=i)
        asset_id = ingestor.ingest_file(src).asset_id
        assert asset_id is not None
        ids.append(asset_id)
    _work(sf, app_state)
    return ids


def _user(s: Session, email: str, role: Role) -> User:
    return users.create_user(s, email, PW, name=email, role=role, actor="t")


@pytest.fixture
def library(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, object]:
    ids = _photos(tmp_path, session_factory, app_state)
    with session_scope(session_factory) as s:
        curator = _user(s, "cur@example.org", Role.CURATOR)
        owner = _user(s, "own@example.org", Role.CONTRIBUTOR)
        other = _user(s, "oth@example.org", Role.CONTRIBUTOR)
        album = albums.create_album(s, "Majlis", actor="t", user_id=owner.id)
        albums.add_assets(s, album, ids[:2], actor="t")
        return {
            "ids": ids,
            "album": album.id,
            "curator": curator.id,
            "owner": owner.id,
            "other": other.id,
        }


# ---- service -------------------------------------------------------------------------------


def test_who_may_share_and_what_is_checked(
    session_factory: sessionmaker[Session], library: dict[str, object]
) -> None:
    ids: list[uuid.UUID] = library["ids"]  # type: ignore[assignment]
    with session_scope(session_factory) as s:
        album = s.get(albums.Album, library["album"])
        owner = s.get(User, library["owner"])
        other = s.get(User, library["other"])
        curator = s.get(User, library["curator"])
        assert album is not None
        assert owner is not None
        assert other is not None
        assert curator is not None
        # The album's owner may share it; another contributor may not, nor share chosen photos.
        link = shares.create_link(s, user=owner, actor="own", title="", album=album)
        assert link.title == "Majlis"
        assert link.expires_at is not None
        assert timedelta(days=29) < link.expires_at - utcnow() <= timedelta(days=30)
        with pytest.raises(PermissionError):
            shares.create_link(s, user=other, actor="oth", title="x", album=album)
        with pytest.raises(PermissionError):
            shares.create_link(s, user=owner, actor="own", title="x", asset_ids=ids)
        with pytest.raises(ValueError, match="expiry"):
            shares.create_link(s, user=curator, actor="c", title="x", asset_ids=ids, expires_days=5)
        with pytest.raises(ValueError, match="6 characters"):
            shares.create_link(s, user=curator, actor="c", title="x", asset_ids=ids, password="abc")
        with pytest.raises(ValueError, match="at least one photo"):
            shares.create_link(s, user=curator, actor="c", title="x", asset_ids=[uuid.uuid4()])
        chosen = shares.create_link(
            s,
            user=curator,
            actor="c",
            title="Pilihan",
            asset_ids=[ids[2], ids[0]],
            expires_days=None,
            password="rahsia123",
        )
        assert chosen.expires_at is None
        assert chosen.asset_ids == [str(ids[2]), str(ids[0])]  # the order chosen
        assert chosen.password_hash is not None
        assert "rahsia123" not in chosen.password_hash
        # The audit log never keeps the token or the password.
        rows = s.query(AuditLog).filter_by(action="share.create").all()
        assert len(rows) == 2
        for r in rows:
            text = repr(r.after)
            assert link.token not in text
            assert chosen.token not in text
            assert "rahsia123" not in text


def test_state_password_tries_and_revoke(
    session_factory: sessionmaker[Session], app_state: AppState, library: dict[str, object]
) -> None:
    with session_scope(session_factory) as s:
        curator = s.get(User, library["curator"])
        assert curator
        link = shares.create_link(
            s,
            user=curator,
            actor="c",
            title="x",
            asset_ids=library["ids"],
            password="rahsia123",  # type: ignore[arg-type]
        )
        assert shares.state(link) == "active"
        assert shares.state(link, utcnow() + timedelta(days=31)) == "expired"
        for _ in range(shares.TRIES):
            assert not shares.check_password(link, "salah", "10.0.0.1")
        # Locked out now, even with the right password; another address is not.
        assert shares.locked_out(link, "10.0.0.1")
        assert not shares.check_password(link, "rahsia123", "10.0.0.1")
        assert shares.check_password(link, "rahsia123", "10.0.0.2")
        assert shares.revoke(s, app_state.settings, link, actor="c")
        assert not shares.revoke(s, app_state.settings, link, actor="c")
        assert shares.state(link) == "revoked"


def test_pictures_hide_ids_and_carry_the_watermark(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    library: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids: list[uuid.UUID] = library["ids"]  # type: ignore[assignment]
    settings, store = app_state.settings, app_state.storage
    with session_scope(session_factory) as s:
        curator = s.get(User, library["curator"])
        assert curator
        plain = shares.create_link(s, user=curator, actor="c", title="a", asset_ids=ids)
        marked = shares.create_link(
            s, user=curator, actor="c", title="b", asset_ids=ids, watermark_text="© Majlis 2026"
        )
        a = s.get(Asset, ids[0])
        assert a is not None
        access = a.file(FileRole.ACCESS)
        assert access is not None
        # Nothing to change: the stored rendition is sent as it is.
        assert shares.picture(s, store, settings, plain, a, "grid") is None
        assert shares.picture(s, store, settings, plain, a, "view") is None
        # A download is always a JPEG, without metadata.
        got = shares.picture(s, store, settings, plain, a, "download")
        assert got is not None
        img = pyvips.Image.new_from_file(str(got))
        assert (img.width, img.height) == (access.width, access.height)
        assert img.get("vips-loader") == "jpegload"
        assert "exif-data" not in img.get_fields()
        # A watermark changes the picture; the same request is served from the cache.
        drawn = shares.picture(s, store, settings, marked, a, "view")
        assert drawn is not None
        assert drawn == shares.picture(s, store, settings, marked, a, "view")
        # An ID number found by OCR is blacked out, whatever the link says.
        box = redact.Region("id", (0.25, 0.25, 0.5, 0.25))
        monkeypatch.setattr(sensitive, "regions", lambda *_a, **_k: [box])
        hidden = shares.picture(s, store, settings, plain, a, "view")
        assert hidden is not None
        img = pyvips.Image.new_from_file(str(hidden))
        centre = img.crop(img.width // 2 - 5, img.height * 3 // 8 - 2, 10, 4)
        assert centre.max() < 10
        # Turning a link off drops its drawn pictures.
        assert shares.revoke(s, settings, marked, actor="c")
        assert not drawn.exists()


# ---- web -----------------------------------------------------------------------------------


def _login(c: TestClient, email: str) -> str:
    token = CSRF_RE.search(c.get("/login").text)
    assert token is not None
    c.post("/login", data={"email": email, "password": PW, "csrf_token": token[1]})
    page = c.get("/shares")
    found = CSRF_RE.search(page.text)
    assert found is not None
    return found[1]


@pytest.fixture
def app(app_state: AppState) -> Callable[[], TestClient]:
    """A fresh app per client: an app starts its MCP session manager only once."""
    return lambda: TestClient(create_app(app_state))


def test_make_and_visit_an_album_link(
    app: Callable[[], TestClient],
    session_factory: sessionmaker[Session],
    library: dict[str, object],
) -> None:
    ids: list[uuid.UUID] = library["ids"]  # type: ignore[assignment]
    album_id = library["album"]
    with app() as owner:
        csrf = _login(owner, "own@example.org")
        assert (
            "Links for people without an account" in owner.get(f"/albums/{album_id}/sharing").text
        )
        assert 'name="watermark"' in owner.get(f"/shares/new?album={album_id}").text
        r = owner.post(
            "/shares",
            data={
                "csrf_token": csrf,
                "album_id": str(album_id),
                "title": "Majlis perasmian",
                "expires": "7",
                "watermark": "© Majlis",
                "allow_download": "1",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        page = owner.get(r.headers["location"]).text
        assert "Copy link" in page
        with session_scope(session_factory) as s:
            link = s.query(ShareLink).one()
            token, link_id = link.token, link.id
        assert f"/s/{token}" in page
        assert "Majlis perasmian" in owner.get("/shares").text

    with app() as visitor:
        page = visitor.get(f"/s/{token}")
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert "noindex" in page.headers["x-robots-tag"]
        assert "Majlis perasmian" in page.text
        assert f"/s/{token}/{ids[0]}/grid" in page.text
        assert f"/s/{token}/{ids[2]}/grid" not in page.text  # not in the album
        assert "Log in" not in page.text  # no account needed, no menu
        grid = visitor.get(f"/s/{token}/{ids[0]}/grid")
        assert grid.status_code == 200
        assert grid.headers["content-type"] == "image/jpeg"  # watermarked
        down = visitor.get(f"/s/{token}/{ids[0]}/download")
        assert down.status_code == 200
        assert "attachment" in down.headers["content-disposition"]
        assert visitor.get(f"/s/{token}/{ids[2]}/view").status_code == 404
        assert visitor.get(f"/s/{token}/{ids[0]}/original").status_code == 404
        assert visitor.get(f"/media/{ids[0]}/original", follow_redirects=False).status_code in (
            302,
            303,
            401,
        )
        assert visitor.get("/s/not-a-real-token").status_code == 404
        with session_scope(session_factory) as s:
            link = s.get(ShareLink, link_id)
            assert link is not None
            assert link.views == 1

    with app() as owner:
        csrf = _login(owner, "own@example.org")
        r = owner.post(
            f"/shares/{link_id}/revoke", data={"csrf_token": csrf}, follow_redirects=False
        )
        assert r.status_code == 303
    with app() as visitor:
        gone = visitor.get(f"/s/{token}")
        assert gone.status_code == 410
        assert "turned off" in gone.text
        assert visitor.get(f"/s/{token}/{ids[0]}/grid").status_code == 404


def test_password_link_from_chosen_photos(
    app: Callable[[], TestClient],
    session_factory: sessionmaker[Session],
    library: dict[str, object],
) -> None:
    ids: list[uuid.UUID] = library["ids"]  # type: ignore[assignment]
    with app() as cur:
        csrf = _login(cur, "cur@example.org")
        assert 'formaction="/shares/new"' in cur.get("/photos").text
        form = cur.post("/shares/new", data={"csrf_token": csrf, "ids": [str(ids[2]), str(ids[1])]})
        assert form.status_code == 200
        assert "Share chosen photos" in form.text
        assert form.text.count('name="ids"') == 2
        r = cur.post(
            "/shares",
            data={
                "csrf_token": csrf,
                "ids": [str(ids[2]), str(ids[1])],
                "title": "Untuk media",
                "expires": "never",
                "password": "rahsia123",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        bad = cur.post(
            "/shares",
            data={"csrf_token": csrf, "ids": [str(ids[0])], "title": "x", "expires": "5"},
        )
        assert bad.status_code == 422
        assert "expiry times offered" in bad.text
    with session_scope(session_factory) as s:
        token = s.query(ShareLink).one().token

    with app() as visitor:
        gate = visitor.get(f"/s/{token}")
        assert 'type="password"' in gate.text
        assert f"/s/{token}/{ids[2]}/grid" not in gate.text
        assert visitor.get(f"/s/{token}/{ids[2]}/grid").status_code == 404
        csrf = CSRF_RE.search(gate.text)
        assert csrf is not None
        wrong = visitor.post(f"/s/{token}", data={"csrf_token": csrf[1], "password": "salah"})
        assert wrong.status_code == 401
        right = visitor.post(f"/s/{token}", data={"csrf_token": csrf[1], "password": "rahsia123"})
        assert right.status_code == 200  # followed back to the gallery
        assert f"/s/{token}/{ids[2]}/grid" in right.text
        assert right.text.index(str(ids[2])) < right.text.index(str(ids[1]))  # chosen order
        view = visitor.get(f"/s/{token}/{ids[2]}/view")
        assert view.status_code == 200
        assert view.headers["content-type"] == "image/avif"  # nothing to change: as stored
        assert visitor.get(f"/s/{token}/{ids[2]}/download").status_code == 404  # not allowed


def test_contributors_cannot_share_chosen_photos(
    app: Callable[[], TestClient], library: dict[str, object]
) -> None:
    ids: list[uuid.UUID] = library["ids"]  # type: ignore[assignment]
    with app() as c:
        csrf = _login(c, "oth@example.org")
        assert 'formaction="/shares/new"' not in c.get("/photos").text
        assert (
            c.post("/shares/new", data={"csrf_token": csrf, "ids": [str(ids[0])]}).status_code
            == 403
        )
        assert c.get(f"/shares/new?album={library['album']}").status_code == 403
        assert "No share links yet" in c.get("/shares").text
