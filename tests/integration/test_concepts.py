"""Custom concepts: train, preview, apply as append-only tags, keep up with new photos."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Analysis, AuditLog, Concept, Role, Source, Tag, User
from pixelarchive.jobs import Worker
from pixelarchive.services import annotations, api_keys, concepts, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.services.search import hybrid
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "concept tester pw"
REDS = [(220, 30, 30), (200, 40, 35), (235, 25, 60), (190, 20, 20), (210, 60, 40)]
BLUES = [(30, 40, 210), (40, 60, 190), (20, 30, 160)]
GREENS = [(30, 200, 40), (60, 180, 60)]


def _work(sf: sessionmaker[Session], app_state: AppState) -> int:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        return w.run_until_idle()
    finally:
        w.close()


def _ingest(
    sf: sessionmaker[Session],
    app_state: AppState,
    folder: Path,
    colours: dict[str, tuple[int, int, int]],
) -> dict[str, uuid.UUID]:
    folder.mkdir(parents=True, exist_ok=True)
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    out = {}
    for i, (key, rgb) in enumerate(colours.items()):
        # Noise and a seed keep flat colours from being exact or perceptual duplicates.
        res = ingestor.ingest_file(save(solid(rgb, noise=6, seed=i + 1), folder / f"{key}.png"))
        assert res.asset_id is not None
        out[key] = res.asset_id
    _work(sf, app_state)
    return out


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    colours = {f"red{i}": c for i, c in enumerate(REDS)}
    colours |= {f"blue{i}": c for i, c in enumerate(BLUES)}
    colours |= {f"green{i}": c for i, c in enumerate(GREENS)}
    return _ingest(session_factory, app_state, tmp_path / "src", colours)


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _tags(s: Session, name: str) -> set[uuid.UUID]:
    """Photos that show `name` as a tag right now."""
    out = set()
    for aid in s.scalars(select(Tag.asset_id).where(Tag.name == name).distinct()):
        if any(t.name == name for t in annotations.for_asset(s, aid, "en").tags):
            out.add(aid)
    return out


def test_fit_separates_two_clusters() -> None:
    rng = np.random.default_rng(1)
    a = rng.normal([1, 0, 0], 0.05, (10, 3)).astype(np.float32)
    b = rng.normal([0, 1, 0], 0.05, (40, 3)).astype(np.float32)
    w, bias = concepts.fit(a[:5], np.zeros((0, 3), np.float32), b[:30])
    assert (concepts.sigmoid(a[5:] @ w + bias) > 0.9).all()
    assert (concepts.sigmoid(b[30:] @ w + bias) < 0.1).all()


def test_train_preview_apply_and_retrain(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    settings = app_state.settings
    reds = {v for k, v in lib.items() if k.startswith("red")}
    with session_scope(session_factory) as s:
        with pytest.raises(ValueError, match="name"):
            concepts.create(s, "  ", actor="t")
        c = concepts.create(s, "Baju Merah", positives=[lib["red0"], lib["red1"]], actor="t")
        cid = c.id
        with pytest.raises(ValueError, match="already exists"):
            concepts.create(s, "baju  merah", actor="t")
        with pytest.raises(concepts.NotReady, match="at least 3"):
            concepts.train(s, settings, c, actor="t")
        # A person's tag with the same name counts as an example.
        annotations.add_tag(s, lib["red2"], "baju merah", actor="t")
        concepts.train(s, settings, c, actor="t")
        assert c.version == 1
        assert c.stats["positives"] == 3
        assert c.stats["tagged"] == 1
        assert c.stats["positives_found"] == 3
        pv = concepts.preview(s, c)
        found = {a.id for a, _ in pv.top}
        assert found == {lib["red3"], lib["red4"]}  # examples are not repeated
        assert pv.matches == 5
        assert pv.scored == len(lib)
        # Training alone changes nothing in the library.
        assert s.scalar(select(func.count()).select_from(Tag).where(Tag.source == "concept")) == 0
        concepts.apply(s, c, actor="t")
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        assert _tags(s, "baju merah") == reds
        c = s.get(Concept, cid)
        assert c is not None
        assert c.matched == 5
        runs = s.scalar(
            select(func.count())
            .select_from(Analysis)
            .where(Analysis.module == concepts.module_for(c))
        )
        assert runs == 5  # one run per match; a person's own tag shows once
        tag = next(
            t for t in annotations.for_asset(s, lib["red3"], "en").tags if t.name == "baju merah"
        )
        assert tag.source == Source.CONCEPT
        assert tag.confidence is not None
        # Search finds the new tag.
        hits = hybrid.search(s, settings, "baju merah", emb=None).hits
        assert reds <= {h.asset.id for h in hits}

    # Running again writes nothing (idempotent).
    with session_scope(session_factory) as s:
        c = s.get(Concept, cid)
        assert c is not None
        before = s.scalar(select(func.count()).select_from(Analysis))
        report = concepts.run_apply(s, c)
        assert (report.tagged, report.untagged, report.updated) == (0, 0, 0)
        assert s.scalar(select(func.count()).select_from(Analysis)) == before

    # A person removes the tag from one photo: it stays hidden and becomes a negative.
    with session_scope(session_factory) as s:
        annotations.remove_tag(s, lib["red4"], "baju merah", actor="t")
        c = s.get(Concept, cid)
        assert c is not None
        assert lib["red4"] in concepts.examples(s, c).negatives
        # A stricter threshold drops weaker matches on the next apply, with an empty run.
        concepts.set_threshold(s, c, 0.99, actor="t")
        concepts.train(s, settings, c, actor="t")
        concepts.apply(s, c, actor="t")
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        shown = _tags(s, "baju merah")
        assert lib["red4"] not in shown
        assert lib["red2"] in shown  # the person's own tag is never touched
        assert (
            s.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "concept.applied")
            )
            >= 1
        )

    # Deleting the concept hides its tags and keeps people's.
    with session_scope(session_factory) as s:
        c = s.get(Concept, cid)
        assert c is not None
        concepts.delete(s, c, actor="t")
    with session_scope(session_factory) as s:
        assert _tags(s, "baju merah") == {lib["red2"]}
        assert (
            s.scalar(
                select(func.count()).select_from(Analysis).where(Analysis.provider == "concept")
            )
            > 0
        )


def test_new_photos_are_scored(
    tmp_path: Path,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    with session_scope(session_factory) as s:
        c = concepts.create(
            s, "Langit", positives=[v for k, v in lib.items() if k.startswith("blue")], actor="t"
        )
        concepts.train(s, app_state.settings, c, actor="t")
        concepts.apply(s, c, actor="t")
    _work(session_factory, app_state)
    new = _ingest(session_factory, app_state, tmp_path / "later", {"sky": (25, 50, 200)})
    with session_scope(session_factory) as s:
        assert new["sky"] in _tags(s, "langit")


# ---------- web and API ----------


def _login(client: TestClient, sf: sessionmaker[Session], role: Role) -> str:
    with session_scope(sf) as s:
        users.create_user(s, f"{role.value}@example.org", PASSWORD, name="T", role=role, actor="t")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": f"{role.value}@example.org", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/concepts").text).group(1)  # type: ignore[union-attr]


def test_concept_pages(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    csrf = _login(client, session_factory, Role.CURATOR)
    assert "No concepts yet" in client.get("/concepts").text
    reds = [str(lib[f"red{i}"]) for i in range(3)]
    # From the bulk bar: selected photos become positives of a new concept.
    r = client.post(
        "/concepts",
        data={"name": "Merah", "ids": reds, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    url = r.headers["location"]
    page = client.get(url).text
    assert "Merah" in page
    assert page.count('class="pa-concept-example"') == 3
    r = client.post(
        f"{url}/examples",
        data={"ids": [str(lib["blue0"])], "kind": "negative", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post(f"{url}/train", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get(url).text
    assert f"/photos/{lib['red3']}" in page  # preview
    assert client.get(url, params={"threshold": "0.95"}).status_code == 200
    r = client.post(
        f"{url}/apply", data={"csrf_token": csrf, "threshold": "0.6"}, follow_redirects=False
    )
    assert r.status_code == 303
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        assert lib["red4"] in _tags(s, "merah")
    assert "5" in client.get("/concepts").text
    r = client.post(f"{url}/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/concepts"


def test_contributor_cannot_train(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    csrf = _login(client, session_factory, Role.CONTRIBUTOR)
    r = client.post("/concepts", data={"name": "x", "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 403


def test_api_concepts(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    with session_scope(session_factory) as s:
        u = users.create_user(s, "c@example.org", PASSWORD, name="C", role=Role.CURATOR, actor="t")
        _, secret = api_keys.create_key(s, u, "k", ["write"], actor="t")
        r = users.create_user(s, "r@example.org", PASSWORD, name="R", role=Role.VIEWER, actor="t")
        _, read_secret = api_keys.create_key(s, r, "k", ["read"], actor="t")
        assert isinstance(u, User)
    h = {"Authorization": f"Bearer {secret}"}
    body = {"name": "Biru", "positives": [str(v) for k, v in lib.items() if k.startswith("blue")]}
    made = client.post("/api/v1/concepts", headers=h, json=body)
    assert made.status_code == 201, made.text
    cid = made.json()["id"]
    trained = client.post(f"/api/v1/concepts/{cid}/train", headers=h).json()
    assert trained["version"] == 1
    assert trained["preview"]["matches"] >= 3
    applied = client.post(f"/api/v1/concepts/{cid}/apply", headers=h)
    assert applied.status_code == 202
    _work(session_factory, app_state)
    listed = client.get(
        "/api/v1/concepts", headers={"Authorization": f"Bearer {read_secret}"}
    ).json()
    assert listed[0]["matched"] == 3
    assert (
        client.post(
            f"/api/v1/concepts/{cid}/train", headers={"Authorization": f"Bearer {read_secret}"}
        ).status_code
        == 403
    )
