"""Analysis (append-only embeddings) and hybrid search, with the fake colour embedder."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.analysis import registry
from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Analysis, AuditLog, Embedding, Role, SearchDoc
from pixelarchive.jobs import JobContext, Worker
from pixelarchive.media.pixels import thumbnail_pixels
from pixelarchive.services import albums, analysis, duplicates, users
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor
from pixelarchive.services.search import fulltext, hybrid
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import CAMERA_TAGS, jpeg, save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "search tester pw"
RED = (220, 30, 30)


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
        "red": save(solid(RED), src / "red_car.jpg", Q=90),
        "red2": save(solid(RED, 240, 180, seed=2), src / "copy_small.jpg", Q=80),
        "green": save(solid((30, 200, 40), seed=3), src / "kenduri_2024.png"),
        "blue": save(solid((30, 40, 210), seed=4), src / "pantai.png"),
        "kl": jpeg(src / "launch.jpg", tags=CAMERA_TAGS),  # GPS in Kuala Lumpur
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


def _ctx(app_state: AppState) -> JobContext:
    return JobContext(
        job_id=uuid.uuid4(),
        attempt=1,
        worker_id="test",
        settings=app_state.settings,
        session_factory=app_state.session_factory,
    )


# ---------- analysis ----------


def test_embeddings_are_append_only(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    n = len(lib)
    assert session.scalar(select(func.count()).select_from(Embedding)) == n
    current = select(func.count()).where(Analysis.is_current, Analysis.module == "embed")
    assert session.scalar(current) == n
    assert analysis.missing(session, app_state.settings) == []

    ctx = _ctx(app_state)
    again = analysis.run_batch(ctx, [lib["red"]], "embed")
    assert (again.done, again.skipped) == (0, 1)  # already done with this model version

    forced = analysis.run_batch(ctx, [lib["red"]], "embed", force=True)
    assert forced.done == 1
    session.expire_all()
    runs = session.scalars(
        select(Analysis).where(Analysis.asset_id == lib["red"], Analysis.module == "embed")
    ).all()
    assert len(runs) == 2  # the old run is kept
    assert [r.is_current for r in sorted(runs, key=lambda r: r.created_at)] == [False, True]
    assert session.scalar(select(func.count()).where(AuditLog.action == "analysis.embed")) == n + 1


def test_missing_provider_is_not_fatal(
    session: Session,
    lib: dict[str, uuid.UUID],
    app_state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(registry.BUILTIN, "embed.broken", "pixelarchive_no_such_module:X")
    settings = app_state.settings.model_copy(deep=True)
    settings.analysis.embed_provider = "broken"
    assert analysis.enqueue_analysis(session, settings, [lib["red"]]) == 0
    assert analysis.embed_model(settings) is None
    res = hybrid.search(session, settings, "kenduri")
    assert res.visual is False
    assert [h.asset.id for h in res.hits] == [lib["green"]]


# ---------- search ----------


def _ids(res: hybrid.Results | None) -> list[uuid.UUID]:
    assert res is not None
    return [h.asset.id for h in res.hits]


def test_full_text_fields_and_prefix(session: Session, lib: dict[str, uuid.UUID]) -> None:
    doc = session.get(SearchDoc, lib["kl"])
    assert doc is not None
    assert doc.fields["place"] == "Kuala Lumpur Kuala Lumpur Malaysia"
    assert "EOS R6" in doc.fields["camera"]
    assert {h.asset_id for h in fulltext.search(session, "kend")} == {lib["green"]}
    assert {h.asset_id for h in fulltext.search(session, "kuala lump")} == {lib["kl"]}
    assert {h.asset_id for h in fulltext.search(session, "2024 kenduri")} == {lib["green"]}
    # Query syntax from users is taken literally, never as FTS/tsquery operators.
    for odd in ('" OR *', "AND NOT", "a:b -c", "kenduri)(", "'; DROP TABLE x"):
        fulltext.search(session, odd)


def test_hybrid_visual_and_words(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    s = app_state.settings
    red = hybrid.search(session, s, "merah")
    assert red.visual
    assert set(_ids(red)[:2]) == {lib["red"], lib["red2"]}
    assert red.hits[0].reasons[0].kind == "visual"

    green = hybrid.search(session, s, "kenduri")
    assert _ids(green) == [lib["green"]]
    assert [r.kind for r in green.hits[0].reasons] == ["filename"]

    assert _ids(hybrid.search(session, s, "zebra")) == []  # below the confidence floor
    assert _ids(hybrid.search(session, s, "biru", Filters(format="png"))) == [lib["blue"]]
    assert lib["red"] not in _ids(hybrid.search(session, s, "merah", Filters(format="png")))

    albums.add_assets(
        session, albums.create_album(session, "Hari Raya", actor="t"), [lib["blue"]], actor="t"
    )
    session.commit()
    _work(app_state.session_factory, app_state)  # search.refresh job
    raya = hybrid.search(session, s, "raya")
    assert _ids(raya) == [lib["blue"]]
    assert raya.hits[0].reasons[0].kind == "albums"


def test_similar_and_by_image(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState, tmp_path: Path
) -> None:
    s = app_state.settings
    like = hybrid.similar(session, s, lib["red"])
    assert _ids(like)[0] == lib["red2"]
    assert lib["red"] not in _ids(like)
    assert lib["green"] not in _ids(like)  # under similar_min_score

    picture = save(solid((40, 35, 200), seed=9), tmp_path / "query.png")
    found = hybrid.by_image(session, s, thumbnail_pixels(picture.read_bytes()))
    assert _ids(found)[0] == lib["blue"]
    with pytest.raises(ValueError, match="not an image"):
        thumbnail_pixels(b"definitely not a picture")


def test_duplicates_confirmed_by_embeddings(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    model = analysis.embed_model(app_state.settings)
    assert model is not None
    with_model = duplicates.near_duplicate_groups(session, model=model)
    assert {lib["red"], lib["red2"]} in [set(g) for g in with_model]
    assert not any({lib["red"], lib["green"]} <= set(g) for g in with_model)
    hash_only = duplicates.near_duplicate_groups(session)
    assert sum(len(g) for g in hash_only) >= sum(len(g) for g in with_model)
    [group] = [g for g in duplicates.review_groups(session, model=model) if lib["red"] in g.ids]
    assert group.confirmed


# ---------- web ----------


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, sf: sessionmaker[Session]) -> str:
    with session_scope(sf) as s:
        users.create_user(s, "v@example.org", PASSWORD, name="V", role=Role.VIEWER, actor="t")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": "v@example.org", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/search").text).group(1)  # type: ignore[union-attr]


def test_search_pages(
    client: TestClient,
    session_factory: sessionmaker[Session],
    lib: dict[str, uuid.UUID],
    tmp_path: Path,
) -> None:
    token = _login(client, session_factory)
    empty = client.get("/search")
    assert empty.status_code == 200
    assert "Find photos by what is in them" in empty.text

    page = client.get("/search?q=kenduri")
    assert f'href="/photos/{lib["green"]}"' in page.text
    assert "File name" in page.text

    xss = client.get("/search?q=%3Cscript%3Ealert(1)%3C%2Fscript%3E")
    assert "<script>alert(1)</script>" not in xss.text

    filtered = client.get("/search?q=merah&format=png")
    assert f'href="/photos/{lib["red"]}"' not in filtered.text
    assert "q=merah" in filtered.text  # chips keep the query

    like = client.get(f"/search?like={lib['red']}")
    assert f'href="/photos/{lib["red2"]}"' in like.text
    assert client.get(f"/search?like={uuid.uuid4()}").status_code == 404
    assert f"/search?like={lib['red']}" in client.get(f"/photos/{lib['red']}").text

    picture = save(solid((40, 35, 200), seed=9), tmp_path / "query.png")
    with picture.open("rb") as f:
        r = client.post(
            "/search/image", data={"csrf_token": token}, files={"image": ("q.png", f, "image/png")}
        )
    assert r.status_code == 200
    assert f'href="/photos/{lib["blue"]}"' in r.text
    bad = client.post(
        "/search/image",
        data={"csrf_token": token},
        files={"image": ("x.png", b"nope", "image/png")},
    )
    assert bad.status_code == 422
    assert client.get("/duplicates").status_code == 200
