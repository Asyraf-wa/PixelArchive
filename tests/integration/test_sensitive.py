"""Sensitive data (ADR 0013): IC numbers read by OCR are marked, found by the filter, masked
over MCP and blacked out in exports; faces can be pixelated in exports."""

import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import pyvips
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.analysis.ocr import fake as fake_ocr
from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import OcrBlock, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import api_keys, exports, library, users
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, sign, solid

IC_LINE = "No. K/P: 900101-14-5678"
HEADERS = {"Accept": "application/json, text/event-stream"}


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


@pytest.fixture
def lib(
    tmp_path: Path,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, uuid.UUID]:
    monkeypatch.setattr(fake_ocr, "TEXT", IC_LINE)  # what the fake reader "reads"
    settings = app_state.settings
    settings.analysis.modules = [*settings.analysis.modules, "faces"]
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {
        "card": ingestor.ingest_file(save(sign(), tmp_path / "kad.png")).asset_id,
        "red": ingestor.ingest_file(save(solid((220, 30, 30)), tmp_path / "merah.png")).asset_id,
    }
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


def test_marked_and_filtered(
    session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        block = s.scalar(select(OcrBlock).where(OcrBlock.asset_id == lib["card"]))
        assert block is not None
        assert block.text == IC_LINE  # the owner still has the text
        assert block.sensitive == "my_ic"
        found = library.page(s, None, Filters(sensitive=True)).assets
        assert [a.id for a in found] == [lib["card"]]
        assert Filters.from_query({"sensitive": "1"}).to_query() == {"sensitive": "1"}


def _export(
    sf: sessionmaker[Session], app_state: AppState, ids: list[uuid.UUID], **opts: bool
) -> tuple[zipfile.ZipFile, str]:
    with session_scope(sf) as s:
        export_id = exports.create_export(s, ids, name="kongsi", actor="t", **opts).id
    _work(sf, app_state)
    z = zipfile.ZipFile(exports.zip_path(app_state.settings, export_id))
    return z, z.namelist()[0].split("/")[0]


def _manifest(z: zipfile.ZipFile, root: str) -> dict[str, dict[str, str]]:
    import csv

    text = z.read(f"{root}/data/manifest.csv").decode("utf-8-sig")
    return {r["original_filename"]: r for r in csv.DictReader(io.StringIO(text))}


def test_exports_black_out_ids_and_can_blur_faces(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    z, root = _export(session_factory, app_state, [lib["card"], lib["red"]])
    rows = _manifest(z, root)
    card, red = rows["kad.png"], rows["merah.png"]
    assert card["path"] == "data/photos/kad.jpg"
    assert card["redacted"] == "ID numbers"
    assert card["format"] == "jpeg"
    assert red["redacted"] == ""  # faces are kept unless asked
    assert red["path"] == "data/photos/merah.jxl"  # PNG original removed: its lossless JXL
    data = z.read(f"{root}/data/photos/kad.jpg")
    assert card["sha256"] == hashlib.sha256(data).hexdigest()
    bag = z.read(f"{root}/manifest-sha256.txt").decode()
    assert f"{card['sha256']}  data/photos/kad.jpg" in bag
    img = pyvips.Image.new_from_buffer(data, "")
    assert "exif-data" not in img.get_fields()  # no metadata
    # The fake line sits at x 0.1-0.9, y 0.4-0.6: its middle is now black.
    assert max(img(img.width // 2, img.height // 2)) < 10

    z, root = _export(
        session_factory,
        app_state,
        [lib["card"], lib["red"]],
        hide_ids=False,
        blur_faces=True,
    )
    rows = _manifest(z, root)
    assert rows["merah.png"]["redacted"] == "faces"
    assert rows["merah.png"]["path"] == "data/photos/merah.jpg"
    assert "ID numbers" not in rows["kad.png"]["redacted"]


def test_a_photo_of_an_id_card_is_hidden_whole(
    tmp_path: Path,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fake_ocr, "TEXT", "KAD PENGENALAN 900101-14-5678")
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    mykad = ingestor.ingest_file(save(sign("MYKAD"), tmp_path / "mykad.png")).asset_id
    assert mykad is not None
    _work(session_factory, app_state)
    z, root = _export(session_factory, app_state, [mykad, lib["card"]])
    rows = _manifest(z, root)
    assert rows["mykad.png"]["redacted"] == "whole photo (ID or bank card)"
    assert rows["kad.png"]["redacted"] == "ID numbers"  # a form with a number: the line only


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def test_export_from_the_viewer(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    import re

    with session_scope(session_factory) as s:
        users.create_user(
            s, "c@example.org", "sensitive tester", name="C", role=Role.CONTRIBUTOR, actor="t"
        )
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/login").text)
    assert token is not None
    client.post(
        "/login",
        data={"email": "c@example.org", "password": "sensitive tester", "csrf_token": token[1]},
    )
    page = client.get(f"/photos/{lib['card']}").text
    assert 'class="pa-export-one"' in page
    assert "IC number" in page
    token = re.search(r'name="csrf-token" content="([^"]+)"', page)
    assert token is not None
    r = client.post(
        "/exports",
        data={"csrf_token": token[1], "ids": str(lib["card"]), "name": "kad.png"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/exports"
    with session_scope(session_factory) as s:
        e = exports.list_exports(s)[0]
        assert e.asset_ids == [str(lib["card"])]
        assert e.options["hide_ids"] is True
        assert e.options["blur_faces"] is False


def test_mcp_masks_ids_and_the_viewer_marks_them(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        u = users.create_user(
            s, "v@example.org", "sensitive tester", name="V", role=Role.VIEWER, actor="t"
        )
        _, secret = api_keys.create_key(s, u, "mcp", ["read"], actor="t")
    headers = dict(HEADERS, Authorization=f"Bearer {secret}")

    def call(n: int, method: str, params: dict[str, object]) -> dict[str, object]:
        r = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": n, "method": method, "params": params},
        )
        assert r.status_code == 200, r.text
        return r.json()["result"]  # type: ignore[no-any-return]

    call(
        1,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )
    res = call(2, "tools/call", {"name": "get_asset", "arguments": {"asset_id": str(lib["card"])}})
    detail = res.get("structuredContent") or json.loads(res["content"][0]["text"])  # type: ignore[index]
    assert [line["text"] for line in detail["text"]] == ["No. K/P: ••••••-••-••••"]
    res = call(3, "tools/call", {"name": "search_assets", "arguments": {"query": "900101"}})
    found = res.get("structuredContent") or json.loads(res["content"][0]["text"])  # type: ignore[index]
    why = " ".join(w for h in found["hits"] for w in h["why"])
    assert "5678" not in why
