"""Collection size limit (ADR 0018): lossy collections may shrink photos to a longest side,
with the usual safety (quality gate, metadata kept, originals via trash), and a policy can
be previewed on sample photos before it is applied."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import pyvips
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.config import CompressionSettings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, AuditLog, Collection, FileRole, OriginalState, Role
from pixelarchive.jobs import Worker
from pixelarchive.media.compress import Compressor, Exactness, Outcome
from pixelarchive.media.metadata import ExifTool
from pixelarchive.media.probe import probe
from pixelarchive.services import collections, stats, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import CAMERA_TAGS, jpeg, picture, save

BIG = 10**9
CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


@pytest.fixture(scope="module")
def et() -> Iterator[ExifTool]:
    tool = ExifTool()
    yield tool
    tool.close()


def _info(p: Path):  # type: ignore[no-untyped-def]
    return probe(p, max_pixels=BIG, max_file_bytes=BIG)


# ---- compressor ----------------------------------------------------------------------------


def test_balanced_shrinks_to_the_limit_and_keeps_metadata(tmp_path: Path, et: ExifTool) -> None:
    src = jpeg(tmp_path / "big.jpg", width=2600, height=1950, q=92, tags=CAMERA_TAGS)
    r = Compressor(CompressionSettings(), exiftool=et).compress(
        src, _info(src), "balanced", tmp_path, max_edge=2048
    )
    assert r.outcome is Outcome.COMPRESSED, r.reason
    assert r.output is not None
    assert (r.width, r.height) == (2048, 1536)
    out = pyvips.Image.new_from_file(str(r.output))
    assert (out.width, out.height) == (2048, 1536)
    assert r.exactness is Exactness.VISUAL
    assert r.quality_score is not None
    assert r.quality_score >= 85  # compared at the same size: compression loss only
    assert r.metadata_diff == []
    assert r.details()["max_edge"] == 2048


def test_limit_leaves_small_photos_and_archival_alone(tmp_path: Path, et: ExifTool) -> None:
    c = Compressor(CompressionSettings(), exiftool=et)
    small = jpeg(tmp_path / "small.jpg", width=1200, height=900)
    r = c.compress(small, _info(small), "balanced", tmp_path / "a", max_edge=2048)
    assert (r.width, r.height) == (1200, 900)
    (tmp_path / "b").mkdir()
    big = jpeg(tmp_path / "big.jpg", width=2600, height=1950)
    r = c.compress(big, _info(big), "archival", tmp_path / "b", max_edge=2048)
    assert r.exactness is Exactness.BYTES  # archival never shrinks
    assert (r.width, r.height) == (2600, 1950)


def test_modern_formats_are_shrunk_when_over_the_limit(tmp_path: Path, et: ExifTool) -> None:
    c = Compressor(CompressionSettings(), exiftool=et)
    webp = save(picture(2600, 1950), tmp_path / "big.webp", Q=90)
    (tmp_path / "w").mkdir()
    r = c.compress(webp, _info(webp), "balanced", tmp_path / "w", max_edge=2048)
    assert r.outcome is Outcome.COMPRESSED, r.reason
    assert (r.width, r.height) == (2048, 1536)
    # Without a limit a WebP is archived as it is, as before.
    (tmp_path / "x").mkdir()
    r = c.compress(webp, _info(webp), "balanced", tmp_path / "x")
    assert r.outcome is Outcome.KEPT


# ---- policy --------------------------------------------------------------------------------


def _policy(**over: object) -> dict[str, object]:
    return {
        "name": "Majlis",
        "description": "",
        "mode": "balanced",
        "remove_originals": True,
        "quality_threshold": None,
        "actor": "t",
        **over,
    }


def test_limit_rules(session_factory: sessionmaker[Session]) -> None:
    with session_scope(session_factory) as s:
        c = collections.create_collection(s, "Majlis", actor="t")
        with pytest.raises(ValueError, match="balanced or aggressive"):
            collections.update_policy(
                s, c, confirmed=True, **_policy(mode="archival", max_edge=2048)
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="sizes offered"):
            collections.update_policy(s, c, confirmed=True, **_policy(max_edge=1234))  # type: ignore[arg-type]
        assert collections.update_policy(s, c, confirmed=True, **_policy(max_edge=3000))  # type: ignore[arg-type]
        # Going smaller deletes more pixels: confirm again. Going bigger does not need it.
        with pytest.raises(ValueError, match="Confirm"):
            collections.update_policy(s, c, confirmed=False, **_policy(max_edge=2048))  # type: ignore[arg-type]
        assert collections.update_policy(s, c, confirmed=False, **_policy(max_edge=4000))  # type: ignore[arg-type]
        assert c.max_edge == 4000
        rows = s.query(AuditLog).filter_by(action="collection.update").all()
        assert 4000 in {r.after["max_edge"] for r in rows}


# ---- pipeline ------------------------------------------------------------------------------


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _sized_collection(sf: sessionmaker[Session], edge: int | None = 2048) -> uuid.UUID:
    with session_scope(sf) as s:
        c = collections.create_collection(s, "Majlis", actor="t")
        collections.update_policy(s, c, confirmed=True, **_policy(max_edge=edge))  # type: ignore[arg-type]
        return c.id


def _ingest_big(
    tmp_path: Path, sf: sessionmaker[Session], app_state: AppState, cid: uuid.UUID
) -> uuid.UUID:
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    src = jpeg(tmp_path / "majlis.jpg", width=2600, height=1950, q=92, tags=CAMERA_TAGS)
    asset_id = ingestor.ingest_file(src, collection_id=cid).asset_id
    assert asset_id is not None
    _work(sf, app_state)
    return asset_id


def test_pipeline_shrinks_then_grows_back_from_trash(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    cid = _sized_collection(session_factory)
    asset_id = _ingest_big(tmp_path, session_factory, app_state, cid)
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        assert (archival.width, archival.height) == (2048, 1536)
        assert archival.details["max_edge"] == 2048
        assert a.original_state == OriginalState.TRASH
        assert (a.width, a.height) == (2600, 1950)  # the photo as imported
        small = archival.bytes
        # Projections now measure this policy and show what other sizes would cost.
        options = stats.projections(s, cid, mode="balanced", remove_originals=True, max_edge=2048)
        now = next(p for p in options if p.current)
        assert now.max_edge == 2048
        full = next(p for p in options if p.mode == "balanced" and p.max_edge is None)
        assert full.bytes > now.bytes

    # Back to full size: the original comes back from the trash and is compressed again.
    with session_scope(session_factory) as s:
        c = s.get(Collection, cid)
        assert c is not None
        collections.update_policy(s, c, confirmed=False, **_policy(max_edge=None))  # type: ignore[arg-type]
        collections.apply_policy(s, c, actor="t")
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        assert (archival.width, archival.height) == (2600, 1950)
        assert archival.bytes > small


# ---- web: policy page and preview -----------------------------------------------------------


@pytest.fixture
def admin(app_state: AppState, session_factory: sessionmaker[Session]) -> Iterator[TestClient]:
    with session_scope(session_factory) as s:
        users.create_user(
            s, "a@example.org", "size tester pw", name="A", role=Role.ADMIN, actor="t"
        )
    with TestClient(create_app(app_state)) as c:
        token = CSRF_RE.search(c.get("/login").text)
        assert token is not None
        c.post(
            "/login",
            data={"email": "a@example.org", "password": "size tester pw", "csrf_token": token[1]},
        )
        yield c


def test_policy_page_and_preview(
    admin: TestClient,
    tmp_path: Path,
    session_factory: sessionmaker[Session],
    app_state: AppState,
) -> None:
    with session_scope(session_factory) as s:
        cid = collections.create_collection(s, "Majlis", actor="t", remove_originals=False).id
    asset_id = _ingest_big(tmp_path, session_factory, app_state, cid)

    page = admin.get(f"/storage/collections/{cid}")
    assert 'name="max_edge"' in page.text
    assert "data-policy-preview" in page.text
    assert "at most 2048 px" in page.text  # projection rows
    token = CSRF_RE.search(page.text)
    assert token is not None
    r = admin.post(
        f"/storage/collections/{cid}",
        data={
            "csrf_token": token[1],
            "name": "Majlis",
            "mode": "balanced",
            "max_edge": "2048",
            "remove_originals": "1",
            "confirm": "1",
        },
        follow_redirects=False,
    )
    assert r.headers["location"] == "/storage"
    with session_scope(session_factory) as s:
        c = s.get(Collection, cid)
        assert c is not None
        assert c.max_edge == 2048

    qs = "mode=balanced&max_edge=2048&quality_threshold="
    preview = admin.get(f"/storage/collections/{cid}/preview?{qs}")
    assert preview.status_code == 200
    assert 'role="slider"' in preview.text
    assert f"/media/{asset_id}/original" in preview.text
    assert f"/preview/{asset_id}/proposed?" in preview.text
    summary = admin.get(f"/storage/collections/{cid}/preview/summary?{qs}").text
    assert "2600 \u00d7 1950 \u2192 2048 \u00d7 1536" in summary
    assert "Would be stored" in summary
    img = admin.get(f"/storage/collections/{cid}/preview/{asset_id}/proposed?{qs}")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"
    shown = pyvips.Image.new_from_buffer(img.content, "")
    assert (shown.width, shown.height) == (2048, 1536)
    # Nothing was stored by the preview: the asset still has its full-size archival copy.
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        assert archival.width == 2600
    assert admin.get(f"/storage/collections/{cid}/preview?mode=nope").status_code == 422


def test_size_is_easy_to_find(admin: TestClient, session_factory: sessionmaker[Session]) -> None:
    storage = admin.get("/storage").text
    form = storage.split('action="/storage/collections"')[1]
    assert 'name="max_edge"' in form  # on the New collection form too
    assert "data-size-off" in form  # and says why it is off in archival
    token = CSRF_RE.search(storage)
    assert token is not None

    def create(**data: str) -> str:
        r = admin.post(
            "/storage/collections",
            data={"csrf_token": token[1], "remove_originals": "1", **data},
            follow_redirects=False,
        )
        return str(r.headers["location"])

    assert create(name="Rekod", mode="archival", max_edge="2048") == "/storage"  # refused
    assert create(name="Majlis", mode="balanced", max_edge="2048") == "/storage"  # unconfirmed
    made = create(name="Majlis", mode="balanced", max_edge="2048", confirm="1")
    assert made.startswith("/storage/collections/")
    with session_scope(session_factory) as s:
        c = s.get(Collection, uuid.UUID(made.rsplit("/", 1)[1]))
        assert c is not None
        assert (c.compression_mode, c.max_edge) == ("balanced", 2048)
        assert s.query(Collection).count() == 1

    policy = admin.get(made).text
    assert 'id="col-edge-off" data-size-off hidden' in policy  # lossy: no "why off" line
    upload = admin.get("/upload").text
    assert "Save space (balanced) · at most 2048 px · originals removed" in upload
    assert "data-upload-policy" in upload
