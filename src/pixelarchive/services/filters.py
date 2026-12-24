"""Library filters, parsed from the query string and shared by the grid, viewer, timeline and map.

Unknown or malformed values are dropped rather than rejected: a bad bookmark still shows photos.
"""

import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.orm import Session

from pixelarchive.db.models import (
    AlbumAsset,
    Analysis,
    Asset,
    AssetMetadata,
    AssetStatus,
    Collection,
    EventAsset,
    Face,
    OcrBlock,
    Person,
    QualityScore,
)
from pixelarchive.db.sql import year_month

# Sort by capture time, newest first; assets without a date fall back to ingest time.
SORT_AT: ColumnElement[datetime] = func.coalesce(Asset.taken_at, Asset.created_at)

Orientation = Literal["landscape", "portrait", "square"]
QualityLevel = Literal["good", "low"]
QUALITY_LEVELS: tuple[QualityLevel, ...] = ("good", "low")
ORIENTATIONS: tuple[Orientation, ...] = ("landscape", "portrait", "square")
# EXIF orientations 5 to 8 rotate by 90°, so width and height swap on screen.
_SWAPPED = func.coalesce(Asset.orientation, 1).in_([5, 6, 7, 8])


@dataclass(frozen=True)
class Filters:
    year: int | None = None
    month: str | None = None  # YYYY-MM
    date_from: date | None = None
    date_to: date | None = None
    camera: str | None = None  # camera model as stored
    orientation: Orientation | None = None
    min_mp: float | None = None  # megapixels
    format: str | None = None
    collection: uuid.UUID | None = None
    album: uuid.UUID | None = None
    gps: bool | None = None
    country: str | None = None
    city: str | None = None
    bbox: tuple[float, float, float, float] | None = None  # south, west, north, east
    quality: QualityLevel | None = None
    text: bool | None = None  # text was read in the photo (OCR)
    sensitive: bool = False  # an IC or card number was read in the photo
    person: uuid.UUID | None = None  # a face of this person is in the photo
    event: uuid.UUID | None = None  # photos of this event
    trash: bool = False

    # ---------- query string ----------

    @classmethod
    def from_query(cls, q: Mapping[str, str]) -> "Filters":
        return cls(
            year=_int(q.get("year"), 1800, 2200),
            month=_month(q.get("month")),
            date_from=_date(q.get("from")),
            date_to=_date(q.get("to")),
            camera=(q.get("camera") or "").strip()[:200] or None,
            orientation=_choice(q.get("orientation"), ORIENTATIONS),
            min_mp=_float(q.get("mp"), 0, 1000),
            format=(q.get("format") or "").strip().lower()[:20] or None,
            collection=_uuid(q.get("collection")),
            album=_uuid(q.get("album")),
            gps={"1": True, "0": False}.get(q.get("gps") or ""),
            country=(q.get("country") or "").strip()[:100] or None,
            city=(q.get("city") or "").strip()[:200] or None,
            bbox=_bbox(q.get("bbox")),
            quality=_choice(q.get("quality"), QUALITY_LEVELS),
            text={"1": True, "0": False}.get(q.get("text") or ""),
            sensitive=q.get("sensitive") == "1",
            person=_uuid(q.get("person")),
            event=_uuid(q.get("event")),
            trash=q.get("trash") == "1",
        )

    def to_query(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.year:
            out["year"] = str(self.year)
        if self.month:
            out["month"] = self.month
        if self.date_from:
            out["from"] = self.date_from.isoformat()
        if self.date_to:
            out["to"] = self.date_to.isoformat()
        if self.camera:
            out["camera"] = self.camera
        if self.orientation:
            out["orientation"] = self.orientation
        if self.min_mp:
            out["mp"] = f"{self.min_mp:g}"
        if self.format:
            out["format"] = self.format
        if self.collection:
            out["collection"] = str(self.collection)
        if self.album:
            out["album"] = str(self.album)
        if self.gps is not None:
            out["gps"] = "1" if self.gps else "0"
        if self.country:
            out["country"] = self.country
        if self.city:
            out["city"] = self.city
        if self.bbox:
            out["bbox"] = ",".join(f"{v:.5f}" for v in self.bbox)
        if self.quality:
            out["quality"] = self.quality
        if self.text is not None:
            out["text"] = "1" if self.text else "0"
        if self.sensitive:
            out["sensitive"] = "1"
        if self.person:
            out["person"] = str(self.person)
        if self.event:
            out["event"] = str(self.event)
        if self.trash:
            out["trash"] = "1"
        return out

    def qs(self, **extra: str) -> str:
        """Query string ('' or '?a=b') with these filters plus `extra`."""
        params = {**self.to_query(), **{k: v for k, v in extra.items() if v}}
        return "?" + urlencode(params) if params else ""

    def cleared(self) -> "Filters":
        """No filters at all (for "Clear all" links that keep other parameters)."""
        return Filters()

    def without(self, field: str) -> "Filters":
        default = asdict(Filters())[field]
        return replace(self, **{field: default})

    @property
    def active(self) -> bool:
        return bool(self.to_query())

    # ---------- SQL ----------

    def apply[*Ts](self, q: Select[*Ts]) -> Select[*Ts]:
        q = q.where(Asset.status == (AssetStatus.TRASHED if self.trash else AssetStatus.READY))
        if self.year:
            q = q.where(SORT_AT >= _utc(self.year, 1), SORT_AT < _utc(self.year + 1, 1))
        if self.month:
            y, m = (int(p) for p in self.month.split("-"))
            nxt = (y + 1, 1) if m == 12 else (y, m + 1)
            q = q.where(SORT_AT >= _utc(y, m), SORT_AT < _utc(*nxt))
        if self.date_from:
            q = q.where(SORT_AT >= datetime.combine(self.date_from, datetime.min.time(), UTC))
        if self.date_to:
            end = datetime.combine(self.date_to + timedelta(days=1), datetime.min.time(), UTC)
            q = q.where(SORT_AT < end)
        if self.orientation:
            q = q.where(_orientation(self.orientation))
        if self.min_mp:
            q = q.where(Asset.width * Asset.height >= int(self.min_mp * 1_000_000))
        if self.format:
            q = q.where(Asset.format == self.format)
        if self.collection:
            q = q.where(Asset.collection_id == self.collection)
        if self.album:
            in_album = select(AlbumAsset.asset_id).where(AlbumAsset.album_id == self.album)
            q = q.where(Asset.id.in_(in_album))
        # Metadata conditions as `id IN (subquery)`: callers may join asset_metadata themselves.
        meta = select(AssetMetadata.asset_id)
        if self.camera:
            q = q.where(Asset.id.in_(meta.where(AssetMetadata.camera_model == self.camera)))
        if self.gps is not None:
            has_gps = Asset.id.in_(meta.where(AssetMetadata.gps_lat.is_not(None)))
            q = q.where(has_gps if self.gps else ~has_gps)
        if self.country:
            q = q.where(Asset.id.in_(meta.where(AssetMetadata.country == self.country)))
        if self.city:
            q = q.where(Asset.id.in_(meta.where(AssetMetadata.city == self.city)))
        if self.bbox:
            s, w, n, e = self.bbox
            inside = meta.where(
                AssetMetadata.gps_lat.between(s, n), AssetMetadata.gps_lon.between(w, e)
            )
            q = q.where(Asset.id.in_(inside))
        if self.quality:
            q = q.where(Asset.id.in_(_quality_ids(self.quality)))
        if self.text is not None:
            read = select(OcrBlock.asset_id).join(
                Analysis, (Analysis.id == OcrBlock.analysis_id) & Analysis.is_current
            )
            q = q.where(Asset.id.in_(read) if self.text else ~Asset.id.in_(read))
        if self.sensitive:
            marked = (
                select(OcrBlock.asset_id)
                .join(Analysis, (Analysis.id == OcrBlock.analysis_id) & Analysis.is_current)
                .where(OcrBlock.sensitive != "")
            )
            q = q.where(Asset.id.in_(marked))
        if self.person:
            seen = (
                select(Face.asset_id)
                .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
                .where(Face.person_id == self.person)
            )
            q = q.where(Asset.id.in_(seen))
        if self.event:
            members = select(EventAsset.asset_id).where(EventAsset.event_id == self.event)
            q = q.where(Asset.id.in_(members))
        return q


def _quality_ids(level: QualityLevel) -> Select[uuid.UUID]:
    from pixelarchive.services.quality import GOOD, LOW  # keeps this module free of numpy

    current = select(QualityScore.asset_id).join(
        Analysis, (Analysis.id == QualityScore.analysis_id) & Analysis.is_current
    )
    if level == "good":
        return current.where(QualityScore.score >= GOOD)
    return current.where(QualityScore.score < LOW)


def _orientation(kind: Orientation) -> Any:
    w, h = Asset.width, Asset.height
    if kind == "square":
        return w == h
    wide = and_(~_SWAPPED, w > h) if kind == "landscape" else and_(~_SWAPPED, h > w)
    turned = and_(_SWAPPED, h > w) if kind == "landscape" else and_(_SWAPPED, w > h)
    return or_(wide, turned)


def _utc(year: int, month: int) -> datetime:
    return datetime(year, month, 1, tzinfo=UTC)


def _int(v: str | None, lo: int, hi: int) -> int | None:
    try:
        n = int(v or "")
    except ValueError:
        return None
    return n if lo <= n <= hi else None


def _float(v: str | None, lo: float, hi: float) -> float | None:
    try:
        n = float(v or "")
    except ValueError:
        return None
    return n if lo < n <= hi else None


def _month(v: str | None) -> str | None:
    try:
        d = datetime.strptime(v or "", "%Y-%m")
    except ValueError:
        return None
    return d.strftime("%Y-%m")


def _date(v: str | None) -> date | None:
    try:
        return date.fromisoformat(v or "")
    except ValueError:
        return None


def _uuid(v: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(v or "")
    except ValueError:
        return None


def _choice[T: str](v: str | None, options: tuple[T, ...]) -> T | None:
    for o in options:
        if v == o:
            return o
    return None


def _bbox(v: str | None) -> tuple[float, float, float, float] | None:
    try:
        s, w, n, e = (float(p) for p in (v or "").split(","))
    except ValueError:
        return None
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        return None
    return s, w, n, e


# ---------- facets for the filter panel ----------


@dataclass
class Facets:
    years: list[tuple[int, int]]
    cameras: list[tuple[str, int]]
    formats: list[tuple[str, int]]
    collections: list[tuple[uuid.UUID, str, int]]
    with_gps: int
    trashed: int
    countries: list[tuple[str, int]]
    cities: list[tuple[str, int]]
    people: list[tuple[uuid.UUID, str, int]] = field(default_factory=list)  # named, shown


def facets(s: Session) -> Facets:
    ready = Asset.status == AssetStatus.READY
    ym = year_month(SORT_AT)
    by_month = s.execute(select(ym, func.count()).where(ready).group_by(ym)).all()
    years: dict[int, int] = {}
    for key, n in by_month:
        years[int(str(key)[:4])] = years.get(int(str(key)[:4]), 0) + n
    cameras = s.execute(
        select(AssetMetadata.camera_model, func.count())
        .join(Asset, Asset.id == AssetMetadata.asset_id)
        .where(ready, AssetMetadata.camera_model.is_not(None))
        .group_by(AssetMetadata.camera_model)
        .order_by(func.count().desc())
        .limit(50)
    ).all()
    formats = s.execute(
        select(Asset.format, func.count())
        .where(ready, Asset.format.is_not(None))
        .group_by(Asset.format)
        .order_by(func.count().desc())
    ).all()
    cols = s.execute(
        select(Collection.id, Collection.name, func.count(Asset.id))
        .join(Asset, Asset.collection_id == Collection.id)
        .where(ready)
        .group_by(Collection.id, Collection.name)
        .order_by(Collection.name)
    ).all()
    gps = s.scalar(
        select(func.count())
        .select_from(Asset)
        .join(AssetMetadata, AssetMetadata.asset_id == Asset.id)
        .where(ready, AssetMetadata.gps_lat.is_not(None))
    )
    trashed = s.scalar(
        select(func.count()).select_from(Asset).where(Asset.status == AssetStatus.TRASHED)
    )

    def places(col: Any) -> list[tuple[str, int]]:
        rows = s.execute(
            select(col, func.count())
            .join(Asset, Asset.id == AssetMetadata.asset_id)
            .where(ready, col.is_not(None))
            .group_by(col)
            .order_by(func.count().desc())
            .limit(100)
        ).all()
        return [(str(v), n) for v, n in rows]

    return Facets(
        years=sorted(years.items(), reverse=True),
        cameras=[(str(c), n) for c, n in cameras],
        formats=[(str(f), n) for f, n in formats],
        collections=[(cid, name, n) for cid, name, n in cols],
        with_gps=int(gps or 0),
        trashed=int(trashed or 0),
        countries=places(AssetMetadata.country),
        cities=places(AssetMetadata.city),
        people=named_people(s),
    )


def named_people(s: Session) -> list[tuple[uuid.UUID, str, int]]:
    """Named people who are not hidden, with how many photos show them (for the filter)."""
    rows = s.execute(
        select(Person.id, Person.name, func.count(func.distinct(Face.asset_id)))
        .join(Face, Face.person_id == Person.id)
        .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
        .join(Asset, (Asset.id == Face.asset_id) & (Asset.status == AssetStatus.READY))
        .where(Person.name.is_not(None), Person.hidden.is_(False))
        .group_by(Person.id, Person.name)
        .order_by(Person.name)
    ).all()
    return [(pid, str(name), int(n)) for pid, name, n in rows]
