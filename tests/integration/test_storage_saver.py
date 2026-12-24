"""Saving space (ADR 0023): the default policy for photos in no collection, and JPEG or WebP
copies for programs that cannot open JPEG XL."""

import csv
import hashlib
import io
import re
import uuid
import zipfile
from pathlib import Path

import pytest
import pyvips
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
from pixelarchive.media import convert as media_convert
from pixelarchive.media.metadata import ExifTool
from pixelarchive.media.tools import MediaError
from pixelarchive.services import collections, convert, exports, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import CAMERA_TAGS, jpeg, picture, save

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "storage tester 1"


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _ingest(sf: sessionmaker[Session], app_state: AppState, path: Path) -> uuid.UUID:
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    asset_id = ingestor.ingest_file(path).asset_id
    assert asset_id is not None
    _work(sf, app_state)
    return asset_id


def _set(s: Session, app_state: AppState, **kw: object) -> bool:
    args: dict[str, object] = {
        "mode": "aggressive",
        "remove_originals": True,
        "quality_threshold": None,
        "max_edge": None,
        "confirmed": True,
        "actor": "t",
        **kw,
    }
    return collections.set_default_policy(s, app_state.settings, **args)  # type: ignore[arg-type]


def test_default_policy_is_checked_saved_and_audited(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    app_state.settings.compression.remove_originals = False
    with session_scope(session_factory) as s:
        p = collections.default_policy(s, app_state.settings)
        assert (p.compression_mode, p.remove_originals) == ("archival", False)  # from settings
        with pytest.raises(ValueError, match="Confirm"):
            _set(s, app_state, confirmed=False)
        with pytest.raises(ValueError, match="maximum size"):
            _set(s, app_state, mode="archival", max_edge=2048)
        with pytest.raises(ValueError, match="compression mode"):
            _set(s, app_state, mode="tiny")
        with pytest.raises(ValueError, match="0 to 100"):
            _set(s, app_state, quality_threshold=400.0)
        assert _set(s, app_state, mode="balanced", max_edge=3000)
        assert not _set(s, app_state, mode="balanced", max_edge=3000, confirmed=False)  # same
        with pytest.raises(ValueError, match="Confirm"):
            _set(s, app_state, mode="balanced", max_edge=2048, confirmed=False)  # smaller
    with session_scope(session_factory) as s:
        p = collections.default_policy(s, app_state.settings)
        assert (p.compression_mode, p.remove_originals, p.max_edge) == ("balanced", True, 3000)
        n = select(func.count()).where(AuditLog.action == "storage.default")
        assert s.scalar(n) == 1


def test_photos_in_no_collection_follow_the_default(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        collections.create_collection(s, "Rekod", actor="t")
        _set(s, app_state, max_edge=2048)
    src = jpeg(tmp_path / "a.jpg", width=2600, tags=CAMERA_TAGS)
    asset_id = _ingest(session_factory, app_state, src)
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        archival = a.file(FileRole.ARCHIVAL)
        assert archival is not None
        assert archival.exactness == "visual"
        assert max(archival.width or 0, archival.height or 0) == 2048
        assert a.original_state == OriginalState.TRASH  # still restorable for trash_days
        # Moving photos here from an archival collection needs the same confirmation.
        c = s.scalars(select(Collection)).one()
        kw = {"settings": app_state.settings, "actor": "t"}
        collections.move_assets(s, [asset_id], c, confirmed=False, **kw)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="deleted for good"):
            collections.move_assets(s, [asset_id], None, confirmed=False, **kw)  # type: ignore[arg-type]
        assert collections.move_assets(s, [asset_id], None, confirmed=True, **kw) == 1  # type: ignore[arg-type]


def test_copies_keep_size_and_metadata(tmp_path: Path) -> None:
    src = jpeg(tmp_path / "a.jpg", width=900, tags={**CAMERA_TAGS, "Orientation#": "6"})
    upright = pyvips.Image.new_from_file(str(src)).autorot()
    tool = ExifTool()
    try:
        tags = ("-Make", "-Model", "-DateTimeOriginal", "-GPSLatitude")
        before = tool.execute("-s3", *tags, str(src)).split(b"\n")
        assert len([x for x in before if x.strip()]) == len(tags)
        for fmt in media_convert.FORMATS:
            made = media_convert.convert(src, fmt)
            out = tmp_path / f"copy.{made.extension}"
            out.write_bytes(made.data)
            img = pyvips.Image.new_from_file(str(out))
            assert made.format == fmt
            assert (img.width, img.height) == (upright.width, upright.height)
            assert img.get_typeof("orientation") == 0 or img.get("orientation") == 1
            assert tool.execute("-s3", *tags, str(out)).split(b"\n") == before, fmt
    finally:
        tool.close()


def test_unusual_sources(tmp_path: Path) -> None:
    clear = picture(300, 200).bandjoin(128)
    png = save(clear, tmp_path / "clear.png")
    assert pyvips.Image.new_from_buffer(media_convert.convert(png, "jpeg").data, "").bands == 3
    assert pyvips.Image.new_from_buffer(media_convert.convert(png, "webp").data, "").bands == 4
    wide = save(
        pyvips.Image.black(17000, 20, bands=3).copy(interpretation="srgb"), tmp_path / "w.png"
    )
    assert media_convert.convert(wide, "webp").format == "jpeg"  # wider than WebP allows
    raw = tmp_path / "x.nef"
    raw.write_bytes(png.read_bytes())
    with pytest.raises(MediaError, match="cannot be converted"):
        media_convert.convert(raw, "jpeg")
    with pytest.raises(ValueError, match="unknown format"):
        media_convert.convert(png, "bmp")


def _export(
    sf: sessionmaker[Session], app_state: AppState, ids: list[uuid.UUID], files: str
) -> tuple[zipfile.ZipFile, list[dict[str, str]]]:
    with session_scope(sf) as s:
        e = exports.create_export(s, ids, name="x", files=files, xmp=False, bagit=False, actor="t")
        export_id = e.id
    _work(sf, app_state)
    z = zipfile.ZipFile(exports.zip_path(app_state.settings, export_id))
    text = z.read("x/manifest.csv").decode("utf-8-sig")
    return z, list(csv.DictReader(io.StringIO(text)))


def test_export_as_jpeg_and_webp(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    exact = _ingest(session_factory, app_state, jpeg(tmp_path / "exact.jpg", seed=1))
    with session_scope(session_factory) as s:
        _set(s, app_state)
    small = _ingest(session_factory, app_state, jpeg(tmp_path / "small.jpg", seed=2))
    with session_scope(session_factory) as s:  # as after the trash is purged: only JPEG XL left
        for f in s.scalars(select(File).where(File.role == FileRole.ORIGINAL)):
            assert f.trashed_at is not None
            s.delete(f)
        sha = s.scalar(select(Asset.sha256_original).where(Asset.id == exact))
    ids = [exact, small]

    z, rows = _export(session_factory, app_state, ids, "jpeg")
    by_id = {r["id"]: r for r in rows}
    assert sorted(r["path"] for r in rows) == ["photos/exact.jpg", "photos/small.jpg"]
    assert by_id[str(exact)]["sha256"] == sha  # already a JPEG: the original's own bytes
    for r in rows:
        data = z.read(f"x/{r['path']}")
        assert data[:2] == b"\xff\xd8"
        assert r["format"] == "jpeg"
        assert hashlib.sha256(data).hexdigest() == r["sha256"]

    z, rows = _export(session_factory, app_state, ids, "webp")
    for r in rows:
        assert r["path"].endswith(".webp")
        assert r["format"] == "webp"
        assert z.read(f"x/{r['path']}")[8:12] == b"WEBP"

    _, rows = _export(session_factory, app_state, ids, "original")
    assert sorted(r["path"] for r in rows) == ["photos/exact.jpg", "photos/small.jxl"]

    with session_scope(session_factory) as s, pytest.raises(ValueError, match="Choose originals"):
        exports.create_export(s, ids, name="x", files="gif", actor="t")


def test_damaged_file_is_not_converted(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        _set(s, app_state, remove_originals=False, confirmed=False)
    asset_id = _ingest(session_factory, app_state, jpeg(tmp_path / "a.jpg"))
    with session_scope(session_factory) as s:
        a = s.get(Asset, asset_id)
        assert a is not None
        f = a.file(FileRole.ORIGINAL)
        assert f is not None
        app_state.storage.local_path(f.storage_key).write_bytes(b"broken")
        with pytest.raises(MediaError, match="checksum"):
            convert.as_format(app_state.storage, app_state.settings, a, "webp")


def _admin(app_state: AppState) -> tuple[TestClient, str]:
    with session_scope(app_state.session_factory) as s:
        users.create_user(s, "a@example.org", PASSWORD, name="A", role=Role.ADMIN, actor="t")
    client = TestClient(create_app(app_state), follow_redirects=False)
    token = CSRF_RE.search(client.get("/login").text)
    assert token is not None
    form = {"email": "a@example.org", "password": PASSWORD, "csrf_token": token[1]}
    assert client.post("/login", data=form).status_code == 303
    token = CSRF_RE.search(client.get("/storage").text)
    assert token is not None
    return client, token[1]


def test_pages(tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState) -> None:
    asset_id = _ingest(session_factory, app_state, jpeg(tmp_path / "a b.jpg", width=1200))
    c, csrf = _admin(app_state)
    storage = c.get("/storage").text
    assert "/storage/collections/default" in storage
    assert "A 5 MB phone photo takes about 2.9 MB." in storage
    url = "/storage/collections/default"
    page = c.get(url).text
    assert "Photos in no collection" in page
    assert 'name="name"' not in page  # the default has no name to change
    assert c.get("/storage/collections/nonsense").status_code == 404
    form = {"csrf_token": csrf, "mode": "balanced", "remove_originals": "1", "apply": "1"}
    assert c.post(url, data=form).headers["location"] == url  # not confirmed: refused
    assert c.post(url, data={**form, "confirm": "1"}).headers["location"] == "/storage"
    with session_scope(session_factory) as s:
        p = collections.default_policy(s, app_state.settings)
        assert p.compression_mode == CompressionMode.BALANCED
        queued = select(func.count()).select_from(Job).where(Job.status == "queued")
        assert (s.scalar(queued) or 0) >= 1
    assert "Save space (balanced)" in c.get("/upload").text
    assert c.get(f"{url}/preview?mode=balanced").status_code == 200
    got = c.get(f"{url}/preview/{asset_id}/proposed?mode=balanced")
    assert got.headers["content-type"] == "image/png"
    # One photo, straight from its page.
    assert f"/media/{asset_id}/convert/webp" in c.get(f"/photos/{asset_id}").text
    r = c.get(f"/media/{asset_id}/convert/webp")
    assert r.headers["content-type"] == "image/webp"
    assert "a%20b.webp" in r.headers["content-disposition"]
    assert c.get(f"/media/{asset_id}/convert/bmp").status_code == 404
    c.cookies.clear()
    assert c.get(f"/media/{asset_id}/convert/webp").status_code in (302, 303, 401)
