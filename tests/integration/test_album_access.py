"""Album permissions (ADR 0010): restricted albums, sharing, and every way an album is read."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Album, AuditLog, Role, SearchDoc, User
from pixelarchive.jobs import Worker
from pixelarchive.services import albums, api_keys, users
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "album access pw"


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


@pytest.fixture
def world(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    """Two photos, four people, a restricted album owned by Ana with one photo, a library album."""
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    photos = [
        ingestor.ingest_file(save(solid(rgb, seed=i + 1), tmp_path / f"p{i}.png")).asset_id
        for i, rgb in enumerate([(220, 30, 30), (30, 40, 210)])
    ]
    out: dict[str, uuid.UUID] = {"p0": photos[0], "p1": photos[1]}  # type: ignore[dict-item]
    with session_scope(session_factory) as s:
        for name, role in [
            ("ana", Role.CONTRIBUTOR),
            ("ben", Role.CONTRIBUTOR),
            ("cik", Role.CURATOR),
            ("vic", Role.VIEWER),
            ("adm", Role.ADMIN),
        ]:
            u = users.create_user(
                s, f"{name}@example.org", PASSWORD, name=name, role=role, actor="t"
            )
            out[name] = u.id
        secret = albums.create_album(
            s, "Projek Sulit", actor="t", user_id=out["ana"], visibility="restricted"
        )
        albums.add_assets(s, secret, [out["p0"]], actor="t")
        open_ = albums.create_album(s, "Kenduri", actor="t", user_id=out["ana"])
        albums.add_assets(s, open_, [out["p1"]], actor="t")
        out["secret"], out["open"] = secret.id, open_.id
    _work(session_factory, app_state)
    return out


def _u(s: Session, uid: uuid.UUID) -> User:
    u = s.get(User, uid)
    assert u is not None
    return u


def test_rules(session_factory: sessionmaker[Session], world: dict[str, uuid.UUID]) -> None:
    with session_scope(session_factory) as s:
        secret = s.get(Album, world["secret"])
        open_ = s.get(Album, world["open"])
        assert secret is not None
        assert open_ is not None
        ana, ben, cik, vic, adm = (_u(s, world[k]) for k in ("ana", "ben", "cik", "vic", "adm"))

        # Seeing.
        assert albums.can_view(s, ana, secret)
        assert albums.can_view(s, adm, secret)
        assert albums.can_view(s, None, secret)  # the system
        assert not albums.can_view(s, ben, secret)
        assert not albums.can_view(s, cik, secret)  # curators need to be asked in too
        assert all(albums.can_view(s, u, open_) for u in (ben, cik, vic))
        names = {a.album.name for a in albums.list_albums(s, user=ben)}
        assert names == {"Kenduri"}
        assert {a.album.name for a in albums.list_albums(s, user=ana)} == {
            "Kenduri",
            "Projek Sulit",
        }
        assert albums.albums_of(s, world["p0"], ben) == []
        assert [a.name for a in albums.albums_of(s, world["p0"], ana)] == ["Projek Sulit"]
        assert not albums.check_filters(s, ben, Filters(album=secret.id))
        assert albums.check_filters(s, ana, Filters(album=secret.id))

        # Changing.
        assert albums.can_edit(s, ana, secret)
        assert not albums.can_edit(s, vic, open_)
        assert albums.can_edit(s, ben, open_)
        assert albums.can_manage(ana, secret)
        assert albums.can_manage(cik, open_)  # curators look after library albums
        assert not albums.can_manage(cik, secret)
        assert not albums.can_manage(ben, open_)

        # Sharing.
        with pytest.raises(ValueError, match="No active account"):
            albums.share_by_email(s, secret, "nobody@example.org", "view", actor="t")
        with pytest.raises(ValueError, match="owner"):
            albums.share(s, secret, ana, "view", actor="t")
        albums.share_by_email(s, secret, " BEN@example.org ", "view", actor="t")
        albums.share(s, secret, vic, "edit", actor="t")
        assert albums.can_view(s, ben, secret)
        assert not albums.can_edit(s, ben, secret)
        assert albums.can_view(s, vic, secret)
        assert not albums.can_edit(s, vic, secret)  # a viewer stays a viewer
        albums.share(s, secret, ben, "edit", actor="t")
        assert albums.can_edit(s, ben, secret)
        assert not albums.can_manage(ben, secret)
        assert [(x.user.email, x.level) for x in albums.shares(s, secret)] == [
            ("ben@example.org", "edit"),
            ("vic@example.org", "edit"),
        ]
        assert albums.unshare(s, secret, ben.id, actor="t")
        assert not albums.can_view(s, ben, secret)
        actions = set(s.scalars(select(AuditLog.action).where(AuditLog.entity == "album")))
        assert {"album.share", "album.unshare"} <= actions

        # A smart album filtered on a hidden album is hidden too.
        smart = albums.create_smart_album(
            s, "Pintar", query="", filters=Filters(album=secret.id), actor="t", user_id=cik.id
        )
        assert not albums.can_view(s, cik, smart)
        assert albums.can_view(s, ana, smart)
        assert "Pintar" not in {a.album.name for a in albums.list_albums(s, user=cik)}


def test_restricted_names_stay_out_of_search(
    session_factory: sessionmaker[Session], app_state: AppState, world: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        doc = s.get(SearchDoc, world["p0"])
        assert doc is not None
        assert "Sulit" not in doc.text
        open_doc = s.get(SearchDoc, world["p1"])
        assert open_doc is not None
        assert "Kenduri" in open_doc.text
        secret = s.get(Album, world["secret"])
        assert secret is not None
        assert albums.set_visibility(s, secret, "library", actor="t")
        assert not albums.set_visibility(s, secret, "library", actor="t")
        with pytest.raises(ValueError, match="Choose"):
            albums.set_visibility(s, secret, "public", actor="t")
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        doc = s.get(SearchDoc, world["p0"])
        assert doc is not None
        assert "Sulit" in doc.text


# ---------- web ----------


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, who: str) -> str:
    client.cookies.clear()
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": f"{who}@example.org", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/albums").text).group(1)  # type: ignore[union-attr]


def test_web_hides_and_shares(client: TestClient, world: dict[str, uuid.UUID]) -> None:
    sid = world["secret"]
    csrf = _login(client, "ben")
    assert "Projek Sulit" not in client.get("/albums").text
    for url in (
        f"/photos?album={sid}",
        f"/timeline?album={sid}",
        f"/search?q=x&album={sid}",
        f"/map/points.json?album={sid}",
        f"/albums/{sid}",
        f"/albums/{sid}/sharing",
        f"/reindex?module=embed&album={sid}",
    ):
        assert client.get(url).status_code in (403, 404), url
    assert "Projek Sulit" not in client.get(f"/photos/{world['p0']}").text
    r = client.post(
        "/albums/add",
        data={"ids": [str(world["p1"])], "album": str(sid), "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 404
    assert (
        client.post(
            "/exports", data={"album_id": str(sid), "csrf_token": csrf}, follow_redirects=False
        ).status_code
        == 404
    )
    # Ben cannot manage Ana's library album either.
    r = client.post(
        f"/albums/{world['open']}/delete", data={"csrf_token": csrf}, follow_redirects=False
    )
    assert r.status_code == 403

    # Ana shares it with Ben to edit.
    csrf = _login(client, "ana")
    page = client.get(f"/photos?album={sid}").text
    assert f"/albums/{sid}/sharing" in page
    assert "Restricted" in page
    assert "Restricted" in client.get("/albums").text
    r = client.post(
        f"/albums/{sid}/share",
        data={"email": "ben@example.org", "level": "edit", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "ben@example.org" in client.get(f"/albums/{sid}/sharing").text

    csrf = _login(client, "ben")
    assert "Projek Sulit" in client.get("/albums").text
    assert client.get(f"/photos?album={sid}").status_code == 200
    r = client.post(
        "/albums/add",
        data={"ids": [str(world["p1"])], "album": str(sid), "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert client.get(f"/albums/{sid}/sharing").status_code == 403  # editing is not managing

    # New albums can start restricted.
    csrf = _login(client, "vic")
    assert "Projek Sulit" not in client.get("/albums").text
    csrf = _login(client, "cik")
    r = client.post(
        "/albums",
        data={"name": "Mesyuarat", "visibility": "restricted", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    _login(client, "adm")
    assert "Mesyuarat" in client.get("/albums").text  # admins see everything
    _login(client, "ben")
    assert "Mesyuarat" not in client.get("/albums").text


# ---------- REST ----------


def _key(sf: sessionmaker[Session], uid: uuid.UUID, scopes: list[str]) -> dict[str, str]:
    with session_scope(sf) as s:
        _, secret = api_keys.create_key(s, _u(s, uid), "k", scopes, actor="t")
    return {"Authorization": f"Bearer {secret}"}


def test_api_respects_access(
    client: TestClient, session_factory: sessionmaker[Session], world: dict[str, uuid.UUID]
) -> None:
    sid = world["secret"]
    ana = _key(session_factory, world["ana"], ["write"])
    ben = _key(session_factory, world["ben"], ["write"])
    assert {a["name"] for a in client.get("/api/v1/albums", headers=ben).json()} == {"Kenduri"}
    assert client.get(f"/api/v1/albums/{sid}", headers=ben).status_code == 404
    assert client.get("/api/v1/assets", headers=ben, params={"album": str(sid)}).status_code == 404
    assert (
        client.get("/api/v1/search", headers=ben, params={"q": "x", "album": str(sid)}).status_code
        == 404
    )
    detail = client.get(f"/api/v1/assets/{world['p0']}", headers=ben).json()
    assert detail["albums"] == []
    add = client.post(f"/api/v1/albums/{sid}/assets", headers=ben, json={"ids": [str(world["p1"])]})
    assert add.status_code == 404
    assert (
        client.post(
            "/api/v1/exports", headers=ben, json={"name": "x", "album_id": str(sid)}
        ).status_code
        == 404
    )

    got = client.get(f"/api/v1/albums/{sid}", headers=ana).json()
    assert got["visibility"] == "restricted"
    shared = client.post(
        f"/api/v1/albums/{sid}/shares", headers=ana, json={"email": "ben@example.org"}
    )
    assert shared.status_code == 200, shared.text
    assert shared.json()["shares"][0]["level"] == "view"
    assert client.get(f"/api/v1/albums/{sid}", headers=ben).status_code == 200
    add = client.post(f"/api/v1/albums/{sid}/assets", headers=ben, json={"ids": [str(world["p1"])]})
    assert add.status_code == 403  # view only
    assert client.get(f"/api/v1/albums/{sid}/sharing", headers=ben).status_code == 403
    gone = client.delete(f"/api/v1/albums/{sid}/shares/{world['ben']}", headers=ana)
    assert gone.json()["shares"] == []
    opened = client.put(
        f"/api/v1/albums/{sid}/visibility", headers=ana, json={"visibility": "library"}
    )
    assert opened.json()["visibility"] == "library"
    assert client.get(f"/api/v1/albums/{sid}", headers=ben).status_code == 200
    made = client.post(
        "/api/v1/albums", headers=ben, json={"name": "Ben punya", "visibility": "restricted"}
    )
    assert made.json()["visibility"] == "restricted"
    assert "Ben punya" not in {a["name"] for a in client.get("/api/v1/albums", headers=ana).json()}
