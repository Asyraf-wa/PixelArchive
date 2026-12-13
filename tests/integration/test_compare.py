"""Compare view: the slider page, side by side, the quality table and its entry points."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, AuditLog, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import compare, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import jpeg, picture, save

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "compare tester pw"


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
    files = {
        "sharp": jpeg(src / "sharp.jpg", width=800, height=600, q=92),
        "soft": save(
            picture(800, 600, seed=0.2).gaussblur(3).cast("uchar"), src / "soft.jpg", Q=60
        ),
        "wide": jpeg(src / "wide.jpg", width=900, height=300, seed=0.4, q=80),
        "png": save(picture(400, 300, seed=0.6), src / "four.png"),
        "fifth": jpeg(src / "fifth.jpg", width=400, height=300, seed=0.8),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


@pytest.fixture
def client(app_state: AppState, session_factory: sessionmaker[Session]) -> Iterator[TestClient]:
    with session_scope(session_factory) as s:
        # Contributors and up can tick photos in the grid, so they see the bulk Compare button.
        users.create_user(s, "c@example.org", PASSWORD, name="C", role=Role.CONTRIBUTOR, actor="t")
    with TestClient(create_app(app_state)) as c:
        token = CSRF_RE.search(c.get("/login").text).group(1)  # type: ignore[union-attr]
        c.post(
            "/login",
            data={"email": "c@example.org", "password": PASSWORD, "csrf_token": token},
            follow_redirects=False,
        )
        yield c


def _qs(*ids: uuid.UUID) -> str:
    return "&".join(f"ids={i}" for i in ids)


def test_parse_and_load_keep_order_and_limit(
    session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    raw = [str(lib["soft"]), "nope", str(lib["sharp"]), str(lib["soft"])]
    assert compare.parse_ids(raw) == [lib["soft"], lib["sharp"]]
    with session_scope(session_factory) as s:
        every = [lib[k] for k in ("sharp", "soft", "wide", "png", "fifth")]
        loaded = compare.load(s, [uuid.uuid4(), *every])
        assert [a.id for a in loaded] == every[: compare.MAX]
        pair = [s.get(Asset, lib["sharp"]), s.get(Asset, lib["soft"])]
        assert compare.same_shape(pair)  # type: ignore[arg-type]
        assert not compare.same_shape([*pair, s.get(Asset, lib["wide"])])  # type: ignore[list-item]
        assert compare.same_shape([])  # nothing left to compare (bad or deleted ids)


def test_measures_rank_the_sharper_photo(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        before = s.query(AuditLog).count()
        assets = compare.load(s, [lib["sharp"], lib["soft"], lib["png"]])
        found = compare.measures(s, app_state.storage, app_state.settings, assets)
        assert s.query(AuditLog).count() == before  # comparing changes nothing
    sharp, soft, png = found
    assert sharp.subject_sharpness is not None
    assert soft.subject_sharpness is not None
    assert sharp.subject_sharpness > soft.subject_sharpness
    assert sharp.noise is not None
    assert sharp.dark is not None
    # JPEG quality is read from the original, or from the original rebuilt from the JXL.
    assert sharp.jpeg_quality == 92
    assert soft.jpeg_quality == 60
    assert png.jpeg_quality is None
    rows = {r.key: r for r in compare.rows(found)}
    assert 0 in rows["subject_sharpness"].best
    assert 1 not in rows["subject_sharpness"].best
    assert rows["jpeg_quality"].best == {0}
    assert rows["jpeg_quality"].values == ["92", "60", ""]
    assert rows["noise"].notes[0] in {"Low", "Some", "High"}


def test_compare_page_slider_and_side_by_side(
    client: TestClient, lib: dict[str, uuid.UUID]
) -> None:
    two = client.get(f"/compare?{_qs(lib['sharp'], lib['soft'])}")
    assert two.status_code == 200
    page = two.text
    assert 'data-mode="slider"' in page
    assert 'role="slider"' in page
    assert f"/media/{lib['sharp']}/access" in page
    assert f'hx-get="/compare/measures?{_qs(lib["sharp"], lib["soft"])}"' in page.replace(
        "&amp;", "&"
    )
    assert "different shapes" not in page
    assert "Some photos are not shown" not in page

    many = client.get(
        "/compare?" + _qs(*(lib[k] for k in ("sharp", "soft", "wide", "png", "fifth")))
    ).text
    assert 'data-mode="side"' in many
    assert "Some photos are not shown" in many
    assert "different shapes" in many
    assert str(lib["fifth"]) not in many

    empty = client.get(f"/compare?{_qs(lib['sharp'])}")
    assert empty.status_code == 200
    assert "Pick two to four photos to compare" in empty.text


def test_measures_fragment(client: TestClient, lib: dict[str, uuid.UUID]) -> None:
    r = client.get(f"/compare/measures?{_qs(lib['sharp'], lib['soft'])}")
    assert r.status_code == 200
    assert "Subject sharpness" in r.text
    assert "JPEG quality" in r.text
    assert "Best" in r.text
    assert "<html" not in r.text


def test_entry_points(client: TestClient, lib: dict[str, uuid.UUID]) -> None:
    grid = client.get("/photos").text
    assert "data-bulk-compare" in grid
    viewer = client.get(f"/photos/{lib['fifth']}").text
    assert "/compare?ids=" in viewer


def test_compare_needs_login(app_state: AppState, lib: dict[str, uuid.UUID]) -> None:
    with TestClient(create_app(app_state)) as c:
        r = c.get(f"/compare?{_qs(lib['sharp'], lib['soft'])}", follow_redirects=False)
        assert r.status_code in (302, 303, 401)
