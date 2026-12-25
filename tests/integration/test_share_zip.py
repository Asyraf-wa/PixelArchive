"""Everything a share link shows, as one zip (ADR 0029)."""

import io
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest
import pyvips
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, AssetStatus, Role, ShareLink, User
from pixelarchive.media import redact
from pixelarchive.services import sensitive, share_zip, shares
from tests.integration.test_shares import CSRF_RE, _photos, _user

LINK_PASSWORD = "rahsia123"


@pytest.fixture(autouse=True)
def _no_places(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(share_zip, "_places", {})


@pytest.fixture
def ids(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> list[uuid.UUID]:
    found = _photos(tmp_path, session_factory, app_state)
    with session_scope(session_factory) as s:
        _user(s, "cur@example.org", Role.CURATOR)
    return found


def _link(sf: sessionmaker[Session], ids: list[uuid.UUID], **options: Any) -> str:
    with session_scope(sf) as s:
        user = s.query(User).one()
        options = {"title": "Majlis: Perasmian é", "allow_download": True, **options}
        link = shares.create_link(s, user=user, actor="c", asset_ids=ids, **options)
        s.flush()
        return link.token


def _zip(sf: sessionmaker[Session], app_state: AppState, token: str) -> share_zip.ShareZip:
    with session_scope(sf) as s:
        link = shares.by_token(s, token)
        assert link is not None
        shown = shares.photos(s, app_state.settings, link)
        return share_zip.ShareZip(
            sf, app_state.storage, app_state.settings, link, shown, missing_note="Missing:"
        )


@pytest.fixture
def visitor(app_state: AppState) -> TestClient:
    return TestClient(create_app(app_state), follow_redirects=False)


def test_all_photos_drawn_like_the_single_download(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    ids: list[uuid.UUID],
    visitor: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box = redact.Region("id", (0.25, 0.25, 0.5, 0.25))
    monkeypatch.setattr(sensitive, "regions", lambda *_a, **_k: [box])
    token = _link(session_factory, [ids[2], ids[0]], watermark_text="© Majlis")
    assert f'href="/s/{token}/zip"' in visitor.get(f"/s/{token}").text
    r = visitor.get(f"/s/{token}/zip")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["cache-control"] == "no-store"
    assert "filename*=UTF-8''Majlis_%20Perasmian%20%C3%A9.zip" in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.testzip() is None
        assert z.namelist() == ["001-p2.jpg", "002-p0.jpg"]  # the link's order
        first = z.read("001-p2.jpg")
    cache = app_state.settings.work_dir / "shares"
    assert not list(cache.rglob("*-download-*"))  # nothing kept on disk
    assert first == visitor.get(f"/s/{token}/{ids[2]}/download").content
    img = pyvips.Image.new_from_buffer(first, "")
    assert "exif-data" not in img.get_fields()
    assert img.crop(img.width // 2 - 5, img.height * 3 // 8 - 2, 10, 4).max() < 60  # hidden
    assert not share_zip._places


def test_who_gets_no_zip(
    session_factory: sessionmaker[Session], ids: list[uuid.UUID], visitor: TestClient
) -> None:
    closed = _link(session_factory, ids, allow_download=False)
    assert "/zip" not in visitor.get(f"/s/{closed}").text
    assert visitor.get(f"/s/{closed}/zip").status_code == 404
    assert visitor.get("/s/not-a-real-token/zip").status_code == 404
    assert "/zip" not in visitor.get(f"/s/{_link(session_factory, ids[:1])}").text  # just one

    locked = _link(session_factory, ids, password=LINK_PASSWORD)
    assert visitor.get(f"/s/{locked}/zip").headers["location"] == f"/s/{locked}"
    csrf = CSRF_RE.search(visitor.get(f"/s/{locked}").text)
    assert csrf is not None
    visitor.post(f"/s/{locked}", data={"csrf_token": csrf[1], "password": LINK_PASSWORD})
    assert visitor.get(f"/s/{locked}/zip").status_code == 200

    ended = _link(session_factory, ids)
    with session_scope(session_factory) as s:
        s.query(ShareLink).filter_by(token=ended).one().revoked_at = shares.utcnow()
    assert visitor.get(f"/s/{ended}/zip").status_code == 303


def test_changes_while_sending(
    session_factory: sessionmaker[Session], app_state: AppState, ids: list[uuid.UUID]
) -> None:
    token = _link(session_factory, ids)
    z = _zip(session_factory, app_state, token)
    parts = [next(iter(z))]
    with session_scope(session_factory) as s:
        asset = s.get(Asset, ids[1])
        assert asset is not None
        asset.status = AssetStatus.TRASHED
    parts += list(z)
    z.close()
    with zipfile.ZipFile(io.BytesIO(b"".join(parts))) as made:
        assert made.namelist() == ["001-p0.jpg", "003-p2.jpg", "MISSING.txt"]
        assert made.read("MISSING.txt") == b"Missing: 2\n"

    z = _zip(session_factory, app_state, token)
    parts = [next(iter(z))]
    with session_scope(session_factory) as s:
        s.query(ShareLink).filter_by(token=token).one().revoked_at = shares.utcnow()
    parts += list(z)
    z.close()
    with zipfile.ZipFile(io.BytesIO(b"".join(parts))) as made:  # opens, and says what is missing
        assert made.namelist() == ["001-p0.jpg", "MISSING.txt"]
        assert made.read("MISSING.txt") == b"Missing: 2\n"


def test_only_a_few_at_once(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    ids: list[uuid.UUID],
    visitor: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b, c = (_link(session_factory, ids) for _ in range(3))
    going = [_zip(session_factory, app_state, t) for t in (a, a, b)]
    busy = visitor.get(f"/s/{a}/zip")
    assert busy.headers["location"] == f"/s/{a}"
    assert "Try again in a few minutes" in visitor.get(f"/s/{a}").text
    going.append(_zip(session_factory, app_state, b))
    assert visitor.get(f"/s/{c}/zip").status_code == 303  # all places taken
    next(iter(going[0]))
    going[0].close()  # left halfway
    assert visitor.get(f"/s/{c}/zip").status_code == 200
    monkeypatch.setattr(share_zip, "SLOT_SECONDS", -1.0)  # the others have stalled
    assert visitor.get(f"/s/{b}/zip").status_code == 200
    for z in going:
        z.close()
