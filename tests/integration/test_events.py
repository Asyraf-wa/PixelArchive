"""Events (ADR 0022): rebuilding, people's corrections, pages, API and search."""

import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    AlbumAsset,
    Analysis,
    Asset,
    AssetMetadata,
    AssetStatus,
    AuditLog,
    Caption,
    Embedding,
    Event,
    EventAsset,
    Job,
    Role,
    Source,
    Tag,
)
from pixelarchive.jobs import Worker
from pixelarchive.services import api_keys, events, library, maintenance, users
from pixelarchive.services.analysis import embed_model
from pixelarchive.services.filters import Filters
from pixelarchive.services.search import docs

T0 = datetime(2025, 8, 31, 2, 0, tzinfo=UTC)  # 10:00 in Kuala Lumpur
CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "events tester 1"


def _photo(
    s: Session,
    hours: float,
    *,
    city: str | None = None,
    source: str = "ExifIFD:DateTimeOriginal",
    tag: str | None = None,
) -> uuid.UUID:
    a = Asset(
        sha256_original=uuid.uuid4().hex * 2,
        original_filename=f"p{hours}.jpg",
        bytes_original=1,
        status=AssetStatus.READY,
        taken_at=T0 + timedelta(hours=hours),
        taken_at_source=source,
    )
    s.add(a)
    s.flush()
    s.add(AssetMetadata(asset_id=a.id, city=city, country="Malaysia" if city else None))
    if tag:
        s.add(Tag(asset_id=a.id, name=tag, source=Source.HUMAN, locked=True))
    return a.id


def _run(s: Session, asset_id: uuid.UUID, module: str, model: str) -> Analysis:
    run = Analysis(
        asset_id=asset_id,
        module=module,
        provider="fake",
        model=model,
        model_version="1",
        is_current=True,
    )
    s.add(run)
    s.flush()
    return run


def _look(s: Session, settings: Settings, asset_id: uuid.UUID, vector: list[float]) -> None:
    model = embed_model(settings)
    assert model is not None
    run = _run(s, asset_id, "embed", model)
    s.add(
        Embedding(
            asset_id=asset_id, analysis_id=run.id, model=model, dim=len(vector), vector=vector
        )
    )


def _members(s: Session) -> dict[uuid.UUID, set[uuid.UUID]]:
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for m in s.scalars(select(EventAsset).where(EventAsset.event_id.is_not(None))):
        assert m.event_id is not None
        out.setdefault(m.event_id, set()).add(m.asset_id)
    return out


def _audits(s: Session, action: str) -> int:
    q = select(func.count()).select_from(AuditLog).where(AuditLog.action == action)
    return s.scalar(q) or 0


def test_rebuild_finds_events_and_is_idempotent(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    with session_scope(session_factory) as s:
        day = [_photo(s, h, city="Kuala Lumpur") for h in (0, 1, 2)]
        [_photo(s, h) for h in (30, 31)]  # too few
        [_photo(s, h, source="file_mtime") for h in (50, 50.1, 50.2)]  # copied, not taken
        r = events.rebuild(s, settings)
        assert (r.created, r.events, r.photos) == (1, 1, 3)
        event = s.scalars(select(Event)).one()
        assert _members(s) == {event.id: set(day)}
        assert (event.city, event.country) == ("Kuala Lumpur", "Malaysia")
        assert event.starts_at == T0
        assert event.ends_at == T0 + timedelta(hours=2)
    with session_scope(session_factory) as s:
        r = events.rebuild(s, settings)
        assert (r.created, r.changed, r.removed) == (0, 0, 0)
        assert _audits(s, "events.rebuilt") == 1  # nothing changed: nothing recorded


def test_event_keeps_its_id_as_photos_come_and_go(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    with session_scope(session_factory) as s:
        ids = [_photo(s, h) for h in (0, 2, 4)]
        events.rebuild(s, settings)
        event_id = s.scalars(select(Event.id)).one()
        late = _photo(s, 5)
        r = events.rebuild(s, settings)
        assert (r.created, r.changed) == (0, 1)
        assert _members(s) == {event_id: {*ids, late}}
        for aid in ids[:2]:
            asset = s.get(Asset, aid)
            assert asset is not None
            asset.status = AssetStatus.TRASHED
        s.flush()
        assert events.rebuild(s, settings).removed == 1  # two photos are not an event
        assert _members(s) == {}


def test_look_alike_neighbours_are_joined(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    with session_scope(session_factory) as s:
        morning = [_photo(s, h) for h in (0, 0.5, 1)]
        after_lunch = [_photo(s, h) for h in (5, 5.5, 6)]
        evening = [_photo(s, h) for h in (10, 10.5, 11)]
        for aid in morning + after_lunch:
            _look(s, settings, aid, [1.0, 0.0, 0.0])
        for aid in evening:
            _look(s, settings, aid, [0.0, 1.0, 0.0])
        events.rebuild(s, settings)
        assert sorted(len(m) for m in _members(s).values()) == [3, 6]


def test_people_win_over_rebuilds(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    with session_scope(session_factory) as s:
        first = [_photo(s, h) for h in (0, 1, 2)]
        second = [_photo(s, h) for h in (20, 21, 22)]
        events.rebuild(s, settings)
        a, b = s.scalars(select(Event).order_by(Event.starts_at))
        events.update(s, b, name=" Sukan  Tahunan ", description="", actor="ali")
        assert events.merge(s, a, b, actor="ali") == 3
        assert a.name == "Sukan Tahunan"
        assert a.ends_at == T0 + timedelta(hours=22)
        assert events.remove_assets(s, a, [first[0], uuid.uuid4()], actor="ali") == 1
        assert a.starts_at == T0 + timedelta(hours=1)
        s.flush()
        late = _photo(s, 1.5)
        events.rebuild(s, settings)
        assert _members(s) == {a.id: {*first[1:], *second, late}}
        # Even when its photos no longer make a group, a curated event stays.
        for aid in [*first, *second, late]:
            asset = s.get(Asset, aid)
            assert asset is not None
            asset.status = AssetStatus.TRASHED
        s.flush()
        assert events.rebuild(s, settings).removed == 0
        assert s.get(Event, a.id) is not None
        for action in ("event.update", "event.merge", "event.remove_photos"):
            assert _audits(s, action) == 1
        with pytest.raises(ValueError, match="another event"):
            events.merge(s, a, a, actor="ali")


def test_title_topics_summary_and_search(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    settings.media.default_timezone = "Asia/Kuala_Lumpur"
    with session_scope(session_factory) as s:
        ids = [_photo(s, h, tag="car") for h in (0, 1, 2)]
        for i, aid in enumerate(ids):
            run = _run(s, aid, "caption", "m")
            s.add(
                Caption(
                    asset_id=aid,
                    analysis_id=run.id,
                    lang="en",
                    kind="short",
                    text="A red car." if i < 2 else "People waving.",
                )
            )
        # A tag someone rejected does not describe the event, whatever AI says.
        for aid in ids:
            run = _run(s, aid, "detect", "m")
            s.add(Tag(asset_id=aid, analysis_id=run.id, name="boat", confidence=0.9))
            s.add(Tag(asset_id=aid, name="boat", source=Source.HUMAN, rejected=True))
        events.rebuild(s, settings)
        event = s.scalars(select(Event)).one()
        row = events.rows_for(s, settings, [event], "en")[0]
        assert (row.title, row.dates, row.photos) == ("Car", "31 Aug 2025", 3)
        assert row.topics == ["car"]
        assert row.label == "Car, 31 Aug 2025"
        assert row.cover == ids[0]
        lines = events.summary(s, event, "en")
        assert [(x.text, x.ai) for x in lines] == [("A red car.", True), ("People waving.", True)]
        events.update(s, event, name="Perarakan", description="", actor="ali")
        s.flush()
        asset = s.get(Asset, ids[0])
        assert asset is not None
        assert docs.build_fields(s, asset)["event"] == "Perarakan"
        assert library.count(s, Filters.from_query({"event": str(event.id)})) == 3
        events.set_hidden(s, event, True, actor="ali")
        s.flush()
        assert "event" not in docs.build_fields(s, asset)
        assert events.list_events(s, settings, "en") == []
        assert len(events.list_events(s, settings, "en", hidden=True)) == 1


def test_schedule_runs_once_a_day(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    with session_scope(session_factory) as s:
        [_photo(s, h) for h in (0, 1, 2)]
    maintenance.schedule(session_factory, settings)
    maintenance.schedule(session_factory, settings)
    worker = Worker(session_factory, settings, queues=["cpu", "io"], worker_id="t")
    try:
        worker.run_until_idle()
    finally:
        worker.close()
    with session_scope(session_factory) as s:
        jobs = s.scalars(select(Job).where(Job.kind == "events.rebuild")).all()
        assert [j.status for j in jobs] == ["done"]
        assert s.scalar(select(func.count()).select_from(Event)) == 1


def _client(state: AppState, role: Role) -> tuple[TestClient, dict[str, str]]:
    email = f"{role.value}@example.org"
    with session_scope(state.session_factory) as s:
        users.create_user(s, email, PASSWORD, name="T", role=role, actor="t")
    client = TestClient(create_app(state), follow_redirects=False)
    token = CSRF_RE.search(client.get("/login").text)
    assert token is not None
    form = {"email": email, "password": PASSWORD, "csrf_token": token[1]}
    assert client.post("/login", data=form).status_code == 303
    token = CSRF_RE.search(client.get("/events").text)
    assert token is not None
    return client, {"csrf_token": token[1]}


def test_pages(session_factory: sessionmaker[Session], app_state: AppState) -> None:
    with session_scope(session_factory) as s:
        ids = [_photo(s, h, city="Ipoh") for h in (0, 1, 2)]
        [_photo(s, h, city="Taiping") for h in (20, 21, 22)]
        events.rebuild(s, app_state.settings)
        ipoh, taiping = s.scalars(select(Event.id).order_by(Event.starts_at))
    c, csrf = _client(app_state, Role.CONTRIBUTOR)
    page = c.get("/events").text
    assert "Ipoh" in page
    assert "Taiping" in page
    assert "Find events now" not in page
    grid = c.get(f"/photos?event={ipoh}").text
    assert "Remove from event" in grid
    assert "31 Aug 2025" in grid
    assert "Ipoh" in c.get(f"/photos/{ids[0]}").text
    assert c.get(f"/photos?event={uuid.uuid4()}").status_code == 200
    # Curators only; a missing CSRF token is refused.
    assert c.post("/events/rebuild", data=csrf).status_code == 403
    assert c.post(f"/events/{ipoh}/edit", data={"name": "x"}).status_code == 403
    c.post(f"/events/{ipoh}/edit", data={**csrf, "name": "Hari <b>Sukan</b>"})
    assert "Hari &lt;b&gt;Sukan&lt;/b&gt;" in c.get("/events").text
    c.post(f"/events/{ipoh}/merge", data={**csrf, "other": "nonsense"})
    assert "Choose another event" in c.get("/events").text
    r = c.post(f"/events/{ipoh}/album", data=csrf)
    assert r.headers["location"].startswith("/photos?album=")
    c.post(f"/events/{ipoh}/merge", data={**csrf, "other": str(taiping)})
    c.post(f"/events/{ipoh}/remove", data={**csrf, "ids": [str(ids[0])]})
    c.post(f"/events/{ipoh}/hide", data={**csrf, "hidden": "1"})
    assert "Hari" not in c.get("/events").text
    assert "Hari" in c.get("/events?hidden=1").text
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(AlbumAsset)) == 3
        assert {k: len(v) for k, v in _members(s).items()} == {ipoh: 5}
        assert s.get(Event, taiping) is None


def test_viewers_only_look(session_factory: sessionmaker[Session], app_state: AppState) -> None:
    with session_scope(session_factory) as s:
        [_photo(s, h) for h in (0, 1, 2)]
        events.rebuild(s, app_state.settings)
        event_id = s.scalars(select(Event.id)).one()
    c, csrf = _client(app_state, Role.VIEWER)
    assert "Edit event" not in c.get(f"/photos?event={event_id}").text
    for action in ("edit", "hide", "merge", "remove", "album"):
        assert c.post(f"/events/{event_id}/{action}", data=csrf).status_code == 403


def test_api(session_factory: sessionmaker[Session], app_state: AppState) -> None:
    with session_scope(session_factory) as s:
        [_photo(s, h, city="Ipoh") for h in (0, 1, 2)]
        _photo(s, 40)
        events.rebuild(s, app_state.settings)
        user = users.create_user(
            s, "k@example.org", PASSWORD, name="K", role=Role.VIEWER, actor="t"
        )
        _, key = api_keys.create_key(s, user, "k", ["read"], actor="t")
    c = TestClient(create_app(app_state), headers={"Authorization": f"Bearer {key}"})
    (event,) = c.get("/api/v1/events").json()
    assert (event["title"], event["name"], event["photos"]) == ("Ipoh", None, 3)
    found = c.get("/api/v1/assets", params={"event": event["id"]}).json()
    assert len(found["items"]) == 3
