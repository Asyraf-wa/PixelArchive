"""Filters, timeline, map and duplicate review, through the services and the web pages."""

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
from pixelarchive.db.models import Asset, AssetStatus, AuditLog, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import duplicates, library, users
from pixelarchive.services.filters import Filters, facets
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import CAMERA_TAGS, exif, jpeg, picture, save

PASSWORD = "browse password"
CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    """a: Canon, GPS, 2024-03 landscape · b: Nikon portrait 2023-07 · big/small: near duplicates."""
    src = tmp_path / "src"
    src.mkdir()
    files = {
        "a": jpeg(src / "a.jpg", tags=CAMERA_TAGS),
        "b": exif(
            save(picture(600, 900, seed=0.5), src / "b.jpg", Q=90),
            DateTimeOriginal="2023:07:01 09:00:00",
            Make="Nikon",
            Model="Z 6",
        ),
        "big": save(picture(seed=0.2), src / "big.jpg", Q=92),
        "small": save(picture(seed=0.2).resize(0.5), src / "small.jpg", Q=70),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    w = Worker(session_factory, settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    assert all(ids.values())
    return {k: v for k, v in ids.items() if v}


def _names(s: Session, f: Filters) -> set[str]:
    return {a.original_filename for a in library.page(s, None, f).assets}


def test_filters_select_the_right_photos(session: Session, lib: dict[str, uuid.UUID]) -> None:
    everything = {"a.jpg", "b.jpg", "big.jpg", "small.jpg"}
    assert _names(session, Filters()) == everything
    assert _names(session, Filters(year=2024)) == {"a.jpg"}
    assert _names(session, Filters(month="2023-07")) == {"b.jpg"}
    assert _names(session, Filters(camera="Z 6")) == {"b.jpg"}
    assert _names(session, Filters(orientation="portrait")) == {"b.jpg"}
    assert "b.jpg" not in _names(session, Filters(orientation="landscape"))
    assert _names(session, Filters(gps=True)) == {"a.jpg"}
    assert _names(session, Filters(gps=False)) == everything - {"a.jpg"}
    assert _names(session, Filters(bbox=(2.0, 100.0, 4.0, 103.0))) == {"a.jpg"}
    assert _names(session, Filters(bbox=(40.0, 0.0, 50.0, 10.0))) == set()
    assert _names(session, Filters(min_mp=1)) == {"a.jpg", "big.jpg"}
    assert _names(session, Filters(format="jpeg", camera="EOS R6")) == {"a.jpg"}
    assert library.count(session, Filters(gps=False)) == 3

    fc = facets(session)
    assert dict(fc.cameras) == {"EOS R6": 1, "Z 6": 1}
    assert dict(fc.years)[2024] == 1
    assert dict(fc.years)[2023] == 1
    assert fc.with_gps == 1
    assert fc.trashed == 0


def test_neighbours_stay_inside_filters(session: Session, lib: dict[str, uuid.UUID]) -> None:
    a = session.get(Asset, lib["a"])
    assert a is not None
    assert library.neighbours(session, a, Filters(camera="EOS R6")) == (None, None)
    _newer, older = library.neighbours(session, a)
    assert older == lib["b"]  # 2024-03 → 2023-07 is the next older photo


def test_timeline_months_and_map_points(session: Session, lib: dict[str, uuid.UUID]) -> None:
    months = {m.key: m for m in library.months(session)}
    assert months["2024-03"].count == 1
    assert months["2024-03"].samples == [lib["a"]]
    assert months["2023-07"].count == 1
    assert sum(m.count for m in months.values()) == 4
    assert list(months) == sorted(months, reverse=True)
    assert [m.key for m in library.months(session, Filters(camera="Z 6"))] == ["2023-07"]

    points = library.map_points(session)
    assert len(points) == 1
    aid, lat, lon = points[0]
    assert aid == str(lib["a"])
    assert lat == pytest.approx(3.139)
    assert lon == pytest.approx(101.6869)


def test_duplicate_review_trash_and_restore(
    session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    with session_factory() as s:
        groups = duplicates.review_groups(s)
        assert len(groups) == 1
        g = groups[0]
        assert [a.original_filename for a in g.assets] == ["big.jpg", "small.jpg"]
        assert duplicates.REASON_RESOLUTION in g.best_reasons
        ids = g.ids

    with session_scope(session_factory) as s, pytest.raises(ValueError, match="Keep at least"):
        duplicates.decide(s, ids, keep=[], actor="test")
    with session_scope(session_factory) as s, pytest.raises(ValueError, match="changed"):
        duplicates.decide(s, [lib["a"], lib["b"]], keep=[lib["a"]], actor="test")

    with session_scope(session_factory) as s:
        assert duplicates.decide(s, ids, keep=[lib["big"]], actor="test") == 1
    with session_factory() as s:
        assert s.get(Asset, lib["small"]).status == AssetStatus.TRASHED  # type: ignore[union-attr]
        assert duplicates.review_groups(s) == []
        assert _names(s, Filters(trash=True)) == {"small.jpg"}
        assert "small.jpg" not in _names(s, Filters())
        actions = set(s.scalars(select(AuditLog.action)))
        assert {"asset.trash", "duplicates.decide"} <= actions


# ---------- web ----------


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, sf: sessionmaker[Session], role: Role) -> None:
    email = f"{role}@example.org"
    with session_scope(sf) as s:
        users.create_user(s, email, PASSWORD, name="Browse Tester", role=role, actor="test")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    r = client.post(
        "/login",
        data={"email": email, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str) -> str:
    return CSRF_RE.search(client.get(path).text).group(1)  # type: ignore[union-attr]


def test_pages_with_filters(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _login(client, session_factory, Role.CURATOR)
    page = client.get("/photos?camera=EOS+R6")
    assert page.status_code == 200
    assert f'href="/photos/{lib["a"]}?camera=EOS+R6"' in page.text
    assert str(lib["b"]) not in page.text
    assert "Remove filter" in page.text
    assert "selected>EOS R6 (1)" in page.text

    empty = client.get("/photos?year=1999")
    assert "No photos match these filters" in empty.text

    viewer = client.get(f"/photos/{lib['b']}?orientation=portrait")
    assert "data-viewer-prev" not in viewer.text
    assert "data-viewer-next" not in viewer.text

    tl = client.get("/timeline")
    assert tl.status_code == 200
    assert 'href="/photos?month=2024-03"' in tl.text
    assert 'href="#y-2023"' in tl.text

    mp = client.get("/map")
    assert mp.status_code == 200
    assert "data-map" in mp.text
    pts = client.get("/map/points.json?gps=0").json()
    assert pts["points"] == []
    assert len(client.get("/map/points.json").json()["points"]) == 1

    hostile = client.get("/photos?camera=%3Cscript%3Ex%3C/script%3E")
    assert "<script>x</script>" not in hostile.text


def test_duplicates_page_decide_and_restore(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _login(client, session_factory, Role.CURATOR)
    page = client.get("/duplicates")
    assert "big.jpg" in page.text
    assert "small.jpg" in page.text
    assert "Best" in page.text
    token = _csrf(client, "/duplicates")
    ids = [str(lib["big"]), str(lib["small"])]
    r = client.post(
        "/duplicates/decide",
        data={"csrf_token": token, "ids": ids, "keep": [str(lib["big"])]},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "No duplicates to review" in client.get("/duplicates").text

    trash = client.get("/photos?trash=1")
    assert "small.jpg" in trash.text
    viewer = client.get(f"/photos/{lib['small']}")
    assert "This photo is in the trash" in viewer.text
    r = client.post(
        f"/photos/{lib['small']}/restore", data={"csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 303
    with session_factory() as s:
        assert s.get(Asset, lib["small"]).status == AssetStatus.READY  # type: ignore[union-attr]


def test_keep_all_and_viewer_cannot_decide(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _login(client, session_factory, Role.VIEWER)
    assert "Keep ticked" not in client.get("/duplicates").text
    token = _csrf(client, "/duplicates")
    ids = [str(lib["big"]), str(lib["small"])]
    r = client.post("/duplicates/decide", data={"csrf_token": token, "ids": ids, "keep_all": "1"})
    assert r.status_code == 403

    with session_scope(session_factory) as s:
        users.set_password(s, "viewer@example.org", PASSWORD, actor="test")
        u = s.scalar(select(users.User).where(users.User.email == "viewer@example.org"))
        assert u is not None
        u.role = Role.CURATOR
    r = client.post(
        "/duplicates/decide",
        data={"csrf_token": token, "ids": ids, "keep_all": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with session_factory() as s:
        assert all(s.get(Asset, lib[k]).status == AssetStatus.READY for k in ("big", "small"))  # type: ignore[union-attr]
        assert duplicates.review_groups(s) == []
