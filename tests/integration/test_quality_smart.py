"""Quality scores (after embeddings), keep-best with quality, the quality filter, smart albums."""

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
from pixelarchive.db.models import AuditLog, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import albums, duplicates, library, quality, users
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import picture, save

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "quality tester pw"


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    src = tmp_path / "src"
    src.mkdir()
    img = picture(800, 600, seed=0.3)
    files = {
        "sharp": save(img, src / "sharp.png"),
        # Same picture, same size, blurred: a near-duplicate that should lose.
        "blurry": save(img.gaussblur(3).cast("uchar"), src / "blurry.png"),
        "dark": save((img * 0.05).cast("uchar"), src / "dark.png"),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


def test_scores_follow_embeddings(session: Session, lib: dict[str, uuid.UUID]) -> None:
    scores = quality.current(session, lib.values())
    assert set(scores) == set(lib.values())
    assert all(q.aesthetic is not None for q in scores.values())  # embed ran first
    assert scores[lib["sharp"]].sharpness > scores[lib["blurry"]].sharpness
    assert scores[lib["dark"]].exposure < 0.5
    assert scores[lib["sharp"]].score > scores[lib["blurry"]].score
    assert scores[lib["sharp"]].score >= quality.GOOD
    assert scores[lib["dark"]].score < quality.LOW


def test_quality_filter(session: Session, lib: dict[str, uuid.UUID]) -> None:
    good = {a.id for a in library.page(session, None, Filters(quality="good")).assets}
    low = {a.id for a in library.page(session, None, Filters(quality="low")).assets}
    assert lib["sharp"] in good
    assert lib["dark"] in low
    assert not good & low
    assert Filters.from_query({"quality": "nonsense"}).quality is None
    assert Filters(quality="low").qs() == "?quality=low"


def test_keep_best_prefers_the_sharp_copy(session: Session, lib: dict[str, uuid.UUID]) -> None:
    groups = duplicates.review_groups(session)
    [group] = [g for g in groups if lib["sharp"] in g.ids]
    assert lib["blurry"] in group.ids
    assert group.assets[0].id == lib["sharp"]
    assert duplicates.REASON_QUALITY in group.best_reasons


def test_smart_albums(session: Session, lib: dict[str, uuid.UUID]) -> None:
    album = albums.create_smart_album(
        session, "Gambar elok", query="", filters=Filters(quality="good", trash=True), actor="u"
    )
    session.commit()
    assert album.smart
    assert album.rules == {"quality": "good"}  # never the trash
    assert albums.smart_url(album) == f"/photos?quality=good&smart={album.id}"
    with pytest.raises(ValueError, match="fill themselves"):
        albums.add_assets(session, album, [lib["dark"]], actor="u")
    with pytest.raises(ValueError, match="Search for something"):
        albums.create_smart_album(session, "Kosong", query="  ", filters=Filters(), actor="u")
    words = albums.create_smart_album(
        session, "Cari", query="  sharp   photo ", filters=Filters(format="png"), actor="u"
    )
    assert words.query == "sharp photo"
    assert albums.smart_url(words) == f"/search?q=sharp+photo&format=png&smart={words.id}"

    listed = {a.album.name: a for a in albums.list_albums(session)}
    assert listed["Gambar elok"].count == library.count(session, Filters(quality="good"))
    assert listed["Cari"].count is None
    assert not albums.list_albums(session, manual_only=True)
    assert session.scalar(select(func.count()).where(AuditLog.action == "album.create")) == 2


# ---------- web ----------


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, sf: sessionmaker[Session]) -> str:
    with session_scope(sf) as s:
        users.create_user(s, "c@example.org", PASSWORD, name="C", role=Role.CURATOR, actor="t")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": "c@example.org", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/photos").text).group(1)  # type: ignore[union-attr]


def test_smart_album_pages(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    token = _login(client, session_factory)
    grid = client.get("/photos?quality=low")
    assert f'href="/photos/{lib["dark"]}' in grid.text
    assert 'action="/albums/smart"' in grid.text
    assert "Blurry or poorly exposed" in grid.text

    r = client.post(
        "/albums/smart",
        data={"csrf_token": token, "name": "Perlu semak", "q": "", "rules": "?quality=low&trash=1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/photos?quality=low&smart=")
    page = client.get(r.headers["location"])
    assert "Perlu semak" in page.text
    assert "Smart album" in page.text

    with session_scope(session_factory) as s:
        smart = albums.find_album(s, "Perlu semak")
        assert smart is not None
        sid = smart.id
    assert (
        client.get(f"/albums/{sid}", follow_redirects=False)
        .headers["location"]
        .startswith("/photos?quality=low")
    )
    assert client.get(f"/photos?album={sid}", follow_redirects=False).status_code == 303
    listing = client.get("/albums")
    assert f'href="/photos?quality=low&amp;smart={sid}"' in listing.text
    # Smart albums are not offered under "Add to album".
    assert f'value="{sid}"' not in client.get(f"/photos/{lib['dark']}").text
    r = client.post(
        "/albums/add",
        data={"csrf_token": token, "album": str(sid), "ids": str(lib["sharp"])},
        follow_redirects=False,
    )
    assert r.status_code == 303
    viewer = client.get(f"/photos/{lib['sharp']}")
    assert "Sharpness" in viewer.text

    search = client.get("/search?q=sharp")
    assert 'action="/albums/smart"' in search.text
    r = client.post(f"/albums/{sid}/delete", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303
    with session_scope(session_factory) as s:
        assert albums.find_album(s, "Perlu semak") is None
