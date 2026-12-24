"""Events: photos taken around the same time and place (ADR 0022).

A rebuild (nightly, or on request) walks the timeline:

1. A photo joins an event still going on: the last photo there is at most `events.gap_hours`
   old and, when both have GPS, at most `events.distance_km` away. So two photographers in
   two towns on the same day make two events.
2. Neighbours close in time and place that look alike (image embeddings) are joined: a lunch
   break does not cut a sports day in two.
3. Groups are matched to the events that already hold their photos, so an event keeps its id.

Only photos with a capture date take part: a file's modification time says when it was
copied. People's decisions win (AGENTS.md rule 4): a curated event is never removed or
emptied, and a photo taken out of an event stays out.

Titles, topics and the summary are put together here from places, tags and captions when a
page is shown. No photo data goes to a language model.
"""

import math
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import numpy.typing as npt
import structlog
from babel.dates import format_date
from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy import update as update_rows
from sqlalchemy.orm import Session

from pixelarchive.analysis import labels
from pixelarchive.config import EventSettings, Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Album,
    Analysis,
    Asset,
    AssetMetadata,
    AssetStatus,
    Embedding,
    Event,
    EventAsset,
    QualityScore,
    Source,
    Tag,
)
from pixelarchive.i18n import N_, gettext
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import albums, annotations, audit
from pixelarchive.services.analysis import embed_model
from pixelarchive.services.search.docs import enqueue_refresh

log = structlog.get_logger(__name__)

MAX_NAME = 200
PAGE = 60
TOPICS = 3
TOPIC_SHARE = 0.4  # a tag describes the event when this share of its photos has it
SUMMARY_LINES = 3
CENTRE_SAMPLE = 50  # photos used for a group's average look
EARTH_KM = 6371.0

Vector = npt.NDArray[np.float32]


# ---------- grouping ----------


@dataclass(frozen=True)
class Shot:
    id: uuid.UUID
    at: datetime
    lat: float | None = None
    lon: float | None = None


@dataclass
class Group:
    shots: list[Shot] = field(default_factory=list)
    lat: float | None = None  # the last known position
    lon: float | None = None

    def add(self, shot: Shot) -> None:
        self.shots.append(shot)
        if shot.lat is not None and shot.lon is not None:
            self.lat, self.lon = shot.lat, shot.lon

    @property
    def start(self) -> datetime:
        return self.shots[0].at

    @property
    def end(self) -> datetime:
        return self.shots[-1].at

    @property
    def ids(self) -> list[uuid.UUID]:
        return [p.id for p in self.shots]


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    a1, a2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((a2 - a1) / 2) ** 2
        + math.cos(a1) * math.cos(a2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_KM * math.asin(math.sqrt(min(1.0, h)))


def _apart(a: Group | Shot, b: Group | Shot) -> float | None:
    """Kilometres between two positions, or None when either is unknown."""
    if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
        return None
    return distance_km(a.lat, a.lon, b.lat, b.lon)


def split(shots: Iterable[Shot], cfg: EventSettings) -> list[Group]:
    """Groups in order of their first photo."""
    gap = timedelta(hours=cfg.gap_hours)
    done: list[Group] = []
    active: list[Group] = []  # groups a next photo may still join
    for shot in sorted(shots, key=lambda p: (p.at, str(p.id))):
        active = [g for g in active if shot.at - g.end <= gap]
        fits: list[tuple[bool, datetime, int, Group]] = []
        for g in active:
            km = _apart(g, shot)
            if km is None or km <= cfg.distance_km:
                # A group known to be here beats one whose place is unknown, then the latest.
                fits.append((km is not None, g.end, len(fits), g))
        if fits:
            group = max(fits, key=lambda x: x[:3])[3]
        else:
            group = Group()
            done.append(group)
            active.append(group)
        group.add(shot)
    return done


def _centre(s: Session, ids: Sequence[uuid.UUID], model: str) -> Vector | None:
    step = max(1, len(ids) // CENTRE_SAMPLE)
    rows = s.scalars(
        select(Embedding.vector)
        .join(Analysis, (Analysis.id == Embedding.analysis_id) & Analysis.is_current)
        .where(Embedding.model == model, Embedding.asset_id.in_(ids[::step][:CENTRE_SAMPLE]))
    ).all()
    if not rows:
        return None
    mean = np.asarray(rows, dtype=np.float32).mean(axis=0)
    norm = float(np.linalg.norm(mean))
    return mean / norm if norm > 0 else None


def join_alike(
    s: Session, groups: list[Group], cfg: EventSettings, model: str | None
) -> list[Group]:
    """Join neighbours that are close in time and place and look alike."""
    if model is None or cfg.merge_hours == 0:
        return groups
    limit = timedelta(hours=cfg.merge_hours)
    out: list[Group] = []
    for g in groups:
        last = out[-1] if out else None
        if last is None or not timedelta(0) < g.start - last.end <= limit:
            out.append(g)
            continue
        km = _apart(last, g)
        a = None if km is not None and km > cfg.distance_km else _centre(s, last.ids, model)
        b = _centre(s, g.ids, model) if a is not None else None
        if a is not None and b is not None and float(a @ b) >= cfg.merge_similarity:
            for shot in g.shots:
                last.add(shot)
        else:
            out.append(g)
    return out


# ---------- rebuild ----------


@dataclass
class Report:
    created: int = 0
    removed: int = 0
    changed: int = 0  # events that gained or lost photos
    events: int = 0
    photos: int = 0  # photos in an event


def _shots(s: Session) -> list[Shot]:
    rows = s.execute(
        select(Asset.id, Asset.taken_at, AssetMetadata.gps_lat, AssetMetadata.gps_lon)
        .outerjoin(AssetMetadata, AssetMetadata.asset_id == Asset.id)
        .where(
            Asset.status == AssetStatus.READY,
            Asset.taken_at.is_not(None),
            func.coalesce(Asset.taken_at_source, "") != "file_mtime",
        )
    ).all()
    return [Shot(aid, at, lat, lon) for aid, at, lat, lon in rows if at is not None]


def rebuild(s: Session, settings: Settings) -> Report:
    """Find events again. Idempotent: a second run changes nothing."""
    cfg = settings.events
    report = Report()
    events = {e.id: e for e in s.scalars(select(Event))}
    links = {m.asset_id: m for m in s.scalars(select(EventAsset))}
    before = {aid: m.event_id for aid, m in links.items() if m.event_id is not None}
    left_out = {aid for aid, m in links.items() if m.event_id is None}
    fixed = {aid: eid for aid, eid in before.items() if events[eid].curated}

    shots = [p for p in _shots(s) if p.id not in left_out]
    groups = join_alike(s, split(shots, cfg), cfg, embed_model(settings))

    after = dict(fixed)
    loose: list[Group] = []
    for g in groups:
        homes = Counter(fixed[i] for i in g.ids if i in fixed)
        if homes:  # late photos join the event people already looked after
            home = max(homes, key=lambda e: (homes[e], str(e)))
            after.update({i: home for i in g.ids if i not in fixed})
        elif len(g.shots) >= cfg.min_photos:
            loose.append(g)

    # The pair sharing most photos is matched first, so an event that was cut in two keeps
    # its id on the larger part.
    overlaps = sorted(
        (
            (n, str(eid), i, eid)
            for i, g in enumerate(loose)
            for eid, n in Counter(before[a] for a in g.ids if a in before).items()
            if not events[eid].curated
        ),
        reverse=True,
    )
    matched: dict[int, uuid.UUID] = {}
    for _n, _key, i, eid in overlaps:
        if i not in matched and eid not in matched.values():
            matched[i] = eid
    for i, g in enumerate(loose):
        if i not in matched:
            event = Event(starts_at=g.start, ends_at=g.end)
            s.add(event)
            s.flush()
            events[event.id] = event
            matched[i] = event.id
            report.created += 1
        after.update(dict.fromkeys(g.ids, matched[i]))

    moved = {a for a in before.keys() | after.keys() if before.get(a) != after.get(a)}
    for aid in moved:
        target, link = after.get(aid), links.get(aid)
        if target is None:
            s.delete(links[aid])
        elif link is None:
            s.add(EventAsset(asset_id=aid, event_id=target))
        else:
            link.event_id = target
    s.flush()
    kept = set(after.values())
    gone = [e for e in events.values() if not e.curated and e.id not in kept]
    for event in gone:
        s.delete(event)
    s.flush()
    touched = {e for a in moved for e in (before.get(a), after.get(a)) if e in kept}
    for eid in kept:
        _measure(s, events[eid])
    report.removed = len(gone)
    report.changed = len(touched) - report.created
    report.events = len(events) - len(gone)
    report.photos = len(after)
    if moved or gone:
        # Only names people gave are searchable; automatic titles are already place and date.
        enqueue_refresh(s, [a for a in moved if (e := after.get(a)) is not None and events[e].name])
        audit.record(
            s, actor=audit.SYSTEM, action="events.rebuilt", entity="event", after=asdict(report)
        )
    return report


def _measure(s: Session, event: Event) -> None:
    """Dates and place from the photos in it now. An event with none keeps what it had."""
    members = (
        select(EventAsset.asset_id)
        .join(Asset, Asset.id == EventAsset.asset_id)
        .where(EventAsset.event_id == event.id, Asset.status == AssetStatus.READY)
    )
    first, last = s.execute(
        select(func.min(Asset.taken_at), func.max(Asset.taken_at)).where(Asset.id.in_(members))
    ).one()
    if first is None or last is None:
        return
    place = s.execute(
        select(AssetMetadata.city, AssetMetadata.country)
        .where(AssetMetadata.asset_id.in_(members), AssetMetadata.city.is_not(None))
        .group_by(AssetMetadata.city, AssetMetadata.country)
        .order_by(func.count().desc(), AssetMetadata.city)
        .limit(1)
    ).first()
    city, country = place if place else (None, None)
    new = {"starts_at": first, "ends_at": last, "city": city, "country": country}
    for key, value in new.items():
        if getattr(event, key) != value:
            setattr(event, key, value)


def enqueue_rebuild(s: Session) -> uuid.UUID:
    # Not deduplicated: a finished job with the same key would swallow later requests.
    return enqueue(s, "events.rebuild", {}, queue="cpu").id


@handler("events.rebuild", queue="cpu")
def rebuild_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with session_scope(ctx.session_factory) as s:
        report = rebuild(s, ctx.settings)
    log.info("events.rebuilt", **asdict(report))
    return asdict(report)


# ---------- what people see ----------


@dataclass
class EventRow:
    event: Event
    title: str  # the name, or the place or main subject
    dates: str
    photos: int
    cover: uuid.UUID | None
    topics: list[str]

    @property
    def label(self) -> str:
        """Tells events apart where only one line is shown."""
        return self.title if self.event.name else f"{self.title}, {self.dates}"


def get(s: Session, event_id: uuid.UUID) -> Event | None:
    return s.get(Event, event_id)


def dates(event: Event, lang: str, tz: str) -> str:
    """'31 Aug 2025', or both the first and last day when it runs past midnight."""
    zone = ZoneInfo(tz)
    first, last = (d.astimezone(zone).date() for d in (event.starts_at, event.ends_at))
    a, b = (format_date(d, "d MMM y", locale=lang) for d in (first, last))
    return a if a == b else f"{a} \u2013 {b}"


def count(s: Session, *, hidden: bool = False) -> int:
    return s.scalar(select(func.count()).select_from(Event).where(Event.hidden.is_(hidden))) or 0


def list_events(
    s: Session, settings: Settings, lang: str, *, hidden: bool = False, page: int = 1
) -> list[EventRow]:
    """Newest first."""
    q = (
        select(Event)
        .where(Event.hidden.is_(hidden))
        .order_by(Event.starts_at.desc(), Event.id.desc())
        .limit(PAGE)
        .offset((max(page, 1) - 1) * PAGE)
    )
    return rows_for(s, settings, list(s.scalars(q)), lang)


def rows_for(s: Session, settings: Settings, events: list[Event], lang: str) -> list[EventRow]:
    ids = [e.id for e in events]
    counts = _counts(s, ids)
    covers = _covers(s, ids)
    topics = _topics(s, ids, counts, lang)
    tz = settings.media.default_timezone
    out = []
    for e in events:
        subject = topics[e.id][0].capitalize() if topics.get(e.id) else ""
        title = e.name or e.city or subject or gettext("Photos")
        out.append(
            EventRow(
                event=e,
                title=title,
                dates=dates(e, lang, tz),
                photos=counts.get(e.id, 0),
                cover=covers.get(e.id),
                topics=topics.get(e.id, []),
            )
        )
    return out


def _counts(s: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    rows = s.execute(
        select(EventAsset.event_id, func.count())
        .join(Asset, (Asset.id == EventAsset.asset_id) & (Asset.status == AssetStatus.READY))
        .where(EventAsset.event_id.in_(ids))
        .group_by(EventAsset.event_id)
    ).all()
    return {eid: int(n) for eid, n in rows if eid is not None}


def _covers(s: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """The best-looking photo of each event (the first one when none is scored)."""
    score = (
        select(QualityScore.asset_id, func.max(QualityScore.score).label("score"))
        .join(Analysis, (Analysis.id == QualityScore.analysis_id) & Analysis.is_current)
        .group_by(QualityScore.asset_id)
        .subquery()
    )
    rank = func.row_number().over(
        partition_by=EventAsset.event_id,
        order_by=(func.coalesce(score.c.score, -1).desc(), Asset.taken_at, Asset.id),
    )
    ranked = (
        select(EventAsset.event_id, EventAsset.asset_id, rank.label("n"))
        .join(Asset, (Asset.id == EventAsset.asset_id) & (Asset.status == AssetStatus.READY))
        .outerjoin(score, score.c.asset_id == Asset.id)
        .where(EventAsset.event_id.in_(ids))
        .subquery()
    )
    rows = s.execute(select(ranked.c.event_id, ranked.c.asset_id).where(ranked.c.n == 1)).all()
    return {row.event_id: row.asset_id for row in rows}


def _topics(
    s: Session, ids: list[uuid.UUID], counts: dict[uuid.UUID, int], lang: str
) -> dict[uuid.UUID, list[str]]:
    """The tags most photos of each event share, in the reader's language."""
    rejected = select(Tag.asset_id, Tag.name).where(Tag.rejected)
    current = select(Analysis.id).where(Analysis.is_current)
    n = func.count(func.distinct(Tag.asset_id))
    rows = s.execute(
        select(EventAsset.event_id, Tag.name, n)
        .join(Tag, Tag.asset_id == EventAsset.asset_id)
        .join(Asset, (Asset.id == EventAsset.asset_id) & (Asset.status == AssetStatus.READY))
        .where(
            EventAsset.event_id.in_(ids),
            or_(
                and_(Tag.source == Source.HUMAN, Tag.rejected.is_(False)),
                and_(
                    Tag.analysis_id.in_(current),
                    tuple_(Tag.asset_id, Tag.name).not_in(rejected),
                ),
            ),
        )
        .group_by(EventAsset.event_id, Tag.name)
        .order_by(n.desc(), Tag.name)
    ).all()
    out: dict[uuid.UUID, list[str]] = defaultdict(list)
    for eid, name, photos in rows:
        if eid is None or len(out[eid]) >= TOPICS:
            continue
        if photos >= max(2, TOPIC_SHARE * counts.get(eid, 0)):
            out[eid].append(labels.translate(name, lang))
    return out


@dataclass(frozen=True)
class Line:
    asset_id: uuid.UUID
    text: str
    ai: bool


def summary(s: Session, event: Event, lang: str) -> list[Line]:
    """Captions that tell the event from start to end: the best-looking captioned photo of
    its beginning, middle and end. Nothing is written by a model here."""
    score = (
        select(func.max(QualityScore.score))
        .join(Analysis, (Analysis.id == QualityScore.analysis_id) & Analysis.is_current)
        .where(QualityScore.asset_id == Asset.id)
        .correlate(Asset)
        .scalar_subquery()
    )
    rows = s.execute(
        select(Asset.id, func.coalesce(score, -1))
        .join(EventAsset, EventAsset.asset_id == Asset.id)
        .where(EventAsset.event_id == event.id, Asset.status == AssetStatus.READY)
        .order_by(Asset.taken_at, Asset.id)
    ).all()
    out: list[Line] = []
    part = max(1, math.ceil(len(rows) / SUMMARY_LINES))
    for start in range(0, len(rows), part):
        best = sorted(rows[start : start + part], key=lambda r: -r[1])[:3]
        for asset_id, _score in best:
            shown = annotations.for_asset(s, asset_id, lang).captions.get("short")
            if shown and shown.text not in {x.text for x in out}:
                out.append(Line(asset_id, shown.text, shown.source != Source.HUMAN))
                break
    return out


def event_of(s: Session, asset_id: uuid.UUID) -> Event | None:
    return s.scalar(
        select(Event)
        .join(EventAsset, EventAsset.event_id == Event.id)
        .where(EventAsset.asset_id == asset_id, Event.hidden.is_(False))
    )


def neighbours(s: Session, event: Event, *, limit: int = 12) -> list[Event]:
    """Events nearest in time: the likely choices for a merge."""

    def near(before: bool) -> list[Event]:
        side = Event.starts_at <= event.starts_at if before else Event.starts_at > event.starts_at
        order = Event.starts_at.desc() if before else Event.starts_at
        q = select(Event).where(side, Event.id != event.id, Event.hidden.is_(False))
        return list(s.scalars(q.order_by(order).limit(limit // 2)))

    return sorted(near(True) + near(False), key=lambda e: e.starts_at, reverse=True)


# ---------- people's corrections ----------


def _members(s: Session, event: Event) -> list[uuid.UUID]:
    return list(s.scalars(select(EventAsset.asset_id).where(EventAsset.event_id == event.id)))


def update(s: Session, event: Event, *, name: str, description: str, actor: str) -> Event:
    name = " ".join(name.split())
    if len(name) > MAX_NAME:
        raise ValueError(N_("Names can be at most 200 characters."))
    new = {"name": name or None, "description": description.strip() or None}
    before = {"name": event.name, "description": event.description}
    if new == before:
        return event
    event.name, event.description, event.curated = new["name"], new["description"], True
    audit.record(
        s,
        actor=actor,
        action="event.update",
        entity="event",
        entity_id=event.id,
        before=before,
        after=new,
    )
    if new["name"] != before["name"]:
        enqueue_refresh(s, _members(s, event))
    return event


def set_hidden(s: Session, event: Event, hidden: bool, *, actor: str) -> Event:
    if event.hidden == hidden:
        return event
    event.hidden, event.curated = hidden, True
    audit.record(
        s,
        actor=actor,
        action="event.hide" if hidden else "event.show",
        entity="event",
        entity_id=event.id,
    )
    enqueue_refresh(s, _members(s, event))
    return event


def merge(s: Session, target: Event, other: Event, *, actor: str) -> int:
    """Move every photo of `other` into `target`. Returns photos moved."""
    if other.id == target.id:
        raise ValueError(N_("Choose another event to merge with."))
    ids = _members(s, other)
    s.execute(
        update_rows(EventAsset).where(EventAsset.event_id == other.id).values(event_id=target.id)
    )
    target.name = target.name or other.name
    target.description = target.description or other.description
    target.curated = True
    audit.record(
        s,
        actor=actor,
        action="event.merge",
        entity="event",
        entity_id=target.id,
        before={"event": other.id, "name": other.name, "description": other.description},
        after={"name": target.name, "photos": ids},
    )
    s.flush()
    s.delete(other)
    s.flush()
    _measure(s, target)
    enqueue_refresh(s, _members(s, target))
    return len(ids)


def remove_assets(s: Session, event: Event, ids: Iterable[uuid.UUID], *, actor: str) -> int:
    """Take photos out of the event; a rebuild will not put them back in any event."""
    links = s.scalars(
        select(EventAsset).where(EventAsset.event_id == event.id, EventAsset.asset_id.in_(set(ids)))
    ).all()
    if not links:
        return 0
    removed = [m.asset_id for m in links]
    for link in links:
        link.event_id = None
    event.curated = True
    audit.record(
        s,
        actor=actor,
        action="event.remove_photos",
        entity="event",
        entity_id=event.id,
        after={"assets": removed},
    )
    s.flush()
    _measure(s, event)
    enqueue_refresh(s, removed)
    return len(removed)


def to_album(
    s: Session, settings: Settings, event: Event, *, lang: str, actor: str, user_id: uuid.UUID
) -> Album:
    """An album with the event's photos: albums can be shared, exported and arranged."""
    row = rows_for(s, settings, [event], lang)[0]
    album = albums.create_album(
        s,
        row.label[:MAX_NAME],
        description=event.description or "",
        actor=actor,
        user_id=user_id,
    )
    ready = select(Asset.id).where(Asset.status == AssetStatus.READY)
    q = select(EventAsset.asset_id).where(
        EventAsset.event_id == event.id, EventAsset.asset_id.in_(ready)
    )
    albums.add_assets(s, album, s.scalars(q).all(), actor=actor)
    return album
