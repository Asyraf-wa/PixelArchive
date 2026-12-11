"""OCR: the Tesseract provider on a real sign, and the pipeline with the fake reader."""

import re
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.analysis.base import ImageInput
from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Analysis, OcrBlock, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import annotations, api_keys, library, users
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor
from pixelarchive.services.search import hybrid
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, sign, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed")
def test_tesseract_reads_a_sign() -> None:
    from pixelarchive.analysis.ocr.tesseract import TesseractOCR

    ocr = TesseractOCR(model="msa+eng", min_confidence=0.5)
    assert ocr.model == "tesseract/msa+eng"
    pixels = np.asarray(sign("PANTAI CENANG").numpy(), dtype=np.uint8)
    blank = np.full((300, 400, 3), 128, dtype=np.uint8)
    found, nothing = ocr.analyze(
        [ImageInput(uuid.uuid4(), pixels), ImageInput(uuid.uuid4(), blank)]
    )
    text = " ".join(x.text for x in found.texts).upper()
    assert "PANTAI" in text
    assert "CENANG" in text
    x, _y, w, h = found.texts[0].bbox
    assert 0 <= x < 0.5
    assert 0 < w <= 1
    assert 0 < h < 0.5
    assert nothing.texts == []


def test_missing_language_is_reported() -> None:
    if shutil.which("tesseract") is None:
        pytest.skip("tesseract is not installed")
    from pixelarchive.analysis.base import AnalyzerUnavailable
    from pixelarchive.analysis.ocr.tesseract import TesseractOCR

    with pytest.raises(AnalyzerUnavailable, match="tesseract-ocr-xyz"):
        TesseractOCR(model="msa+xyz")


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {
        "sign": ingestor.ingest_file(save(sign(), tmp_path / "papan.png")).asset_id,
        "plain": ingestor.ingest_file(
            save(solid((40, 120, 200)), tmp_path / "langit.png")
        ).asset_id,
    }
    w = Worker(session_factory, settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    return {k: v for k, v in ids.items() if v}


def test_pipeline_stores_searches_and_filters(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        run = s.scalar(
            select(Analysis).where(
                Analysis.asset_id == lib["sign"], Analysis.module == "ocr", Analysis.is_current
            )
        )
        assert run is not None
        assert run.params["source"] == "access"  # OCR reads the larger rendition
        blocks = s.scalars(select(OcrBlock).where(OcrBlock.asset_id == lib["sign"])).all()
        assert [b.text for b in blocks] == ["SELAMAT DATANG KE PANTAI CENANG"]
        notes = annotations.for_asset(s, lib["sign"], "ms")
        assert notes.text[0].label == "SELAMAT DATANG KE PANTAI CENANG"
        assert notes.text[0].w == 80.0
        assert annotations.for_asset(s, lib["plain"], "en").text == []

        hits = hybrid.search(s, app_state.settings, "cenang", emb=None).hits
        assert [h.asset.id for h in hits] == [lib["sign"]]
        assert any(r.kind == "text" for r in hits[0].reasons)

        with_text = library.page(s, None, Filters(text=True)).assets
        assert [a.id for a in with_text] == [lib["sign"]]
        without = library.page(s, None, Filters.from_query({"text": "0"})).assets
        assert [a.id for a in without] == [lib["plain"]]
        assert Filters(text=False).to_query() == {"text": "0"}


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def test_viewer_and_api_show_text(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        u = users.create_user(
            s, "v@example.org", "viewer pw here", name="V", role=Role.VIEWER, actor="t"
        )
        _, secret = api_keys.create_key(s, u, "k", ["read"], actor="t")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": "v@example.org", "password": "viewer pw here", "csrf_token": token},
        follow_redirects=False,
    )
    page = client.get(f"/photos/{lib['sign']}").text
    assert "SELAMAT DATANG KE PANTAI CENANG" in page
    assert 'data-boxes="text"' in page
    assert 'data-boxes-toggle="text"' in page
    assert 'data-boxes="text"' not in client.get(f"/photos/{lib['plain']}").text
    grid = client.get("/photos", params={"text": "1"}).text
    assert f"/photos/{lib['sign']}" in grid
    assert f"/photos/{lib['plain']}" not in grid
    h = {"Authorization": f"Bearer {secret}"}
    detail = client.get(f"/api/v1/assets/{lib['sign']}", headers=h).json()
    assert detail["text"][0]["text"] == "SELAMAT DATANG KE PANTAI CENANG"
    listed = client.get("/api/v1/assets", headers=h, params={"text": "true"}).json()
    assert [a["id"] for a in listed["items"]] == [str(lib["sign"])]
