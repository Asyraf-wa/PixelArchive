"""Pydantic models for /api/v1 input and output."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from pixelarchive.db.models import Album, ApiKey, Asset, Concept, Export, Webhook, WebhookDelivery
from pixelarchive.services import api_keys
from pixelarchive.services.albums import AlbumSummary, smart_filters
from pixelarchive.services.annotations import Annotations
from pixelarchive.services.search.hybrid import Hit

API = "/api/v1"


def media_url(asset_id: uuid.UUID, role: str) -> str:
    return f"{API}/assets/{asset_id}/media/{role}"


class FileOut(BaseModel):
    role: str
    format: str
    bytes: int
    width: int | None
    height: int | None
    sha256: str
    url: str


def _rebuilt_original(a: Asset) -> list[FileOut]:
    """A removed original the archival JPEG XL rebuilds byte for byte: still listed, served
    rebuilt from the same URL (ADR 0014)."""
    from pixelarchive.services import trash  # avoids an import cycle at module load

    if trash.rebuildable(a) is None:
        return []
    return [
        FileOut(
            role="original",
            format=a.format or "jpeg",
            bytes=a.bytes_original,
            width=a.width,
            height=a.height,
            sha256=a.sha256_original,
            url=media_url(a.id, "original"),
        )
    ]


class AssetOut(BaseModel):
    id: uuid.UUID
    filename: str
    status: str
    taken_at: datetime | None
    width: int | None
    height: int | None
    format: str | None
    created_at: datetime
    thumbnail_url: str | None

    @classmethod
    def of(cls, a: Asset) -> "AssetOut":
        thumb = a.file("thumb_m") or a.file("thumb_s")
        return cls(
            id=a.id,
            filename=a.original_filename,
            status=a.status,
            taken_at=a.taken_at,
            width=a.width,
            height=a.height,
            format=a.format,
            created_at=a.created_at,
            thumbnail_url=media_url(a.id, thumb.role) if thumb else None,
        )


class Place(BaseModel):
    lat: float | None
    lon: float | None
    city: str | None
    state: str | None
    country: str | None


class Camera(BaseModel):
    make: str | None
    model: str | None
    lens: str | None
    iso: int | None
    exposure_time: float | None
    f_number: float | None
    focal_length: float | None


class CaptionOut(BaseModel):
    kind: str
    lang: str
    text: str
    source: Literal["ai", "human"] | str
    model: str | None
    machine_translated: bool


class TagOut(BaseModel):
    name: str
    label: str
    source: str
    confidence: float | None


class ObjectOut(BaseModel):
    label: str
    box: tuple[float, float, float, float] = Field(description="x, y, w, h in % of the image")
    confidence: float
    sensitive: str = Field(
        "", description='Kind of ID number in the line: "my_ic", "card" or "" (none)'
    )


class TextLineOut(BaseModel):
    text: str
    box: tuple[float, float, float, float] = Field(description="x, y, w, h in % of the image")
    confidence: float


class FaceRef(BaseModel):
    """A face in a photo: where, and who if anyone knows. No vectors or crops."""

    box: tuple[float, float, float, float] = Field(description="x, y, w, h in % of the image")
    person_id: uuid.UUID | None
    name: str | None


class PersonOut(BaseModel):
    id: uuid.UUID
    name: str | None
    hidden: bool
    photos: int
    faces: int


class EventOut(BaseModel):
    id: uuid.UUID
    title: str = Field(description="The name, or the place or main subject")
    name: str | None = Field(description="Given by a person; null for automatic titles")
    description: str | None
    starts_at: datetime
    ends_at: datetime
    city: str | None
    country: str | None
    topics: list[str]
    photos: int
    hidden: bool


class PersonIn(BaseModel):
    name: str | None = Field(None, max_length=200, description="Empty string clears the name")
    hidden: bool | None = None


class MergeIn(BaseModel):
    people: list[uuid.UUID] = Field(min_length=1, max_length=100)


class AlbumRef(BaseModel):
    id: uuid.UUID
    name: str


class AssetDetail(AssetOut):
    title: str | None
    description: str | None
    keywords: list[str]
    camera: Camera | None
    place: Place | None
    files: list[FileOut]
    captions: list[CaptionOut]
    tags: list[TagOut]
    objects: list[ObjectOut]
    text: list[TextLineOut] = Field(description="Lines read by OCR, top to bottom")
    people: list[FaceRef] = Field(
        default_factory=list, description="Faces, left to right (REST only, not over MCP)"
    )
    albums: list[AlbumRef]
    quality: float | None

    @classmethod
    def build(
        cls,
        a: Asset,
        notes: Annotations,
        albums: list[Album],
        quality: float | None,
        faces: list[FaceRef] | None = None,
    ) -> "AssetDetail":
        m = a.meta
        base = AssetOut.of(a).model_dump()
        return cls(
            **base,
            title=m.title if m else None,
            description=m.description if m else None,
            keywords=list(m.keywords or []) if m else [],
            camera=Camera(
                make=m.camera_make,
                model=m.camera_model,
                lens=m.lens,
                iso=m.iso,
                exposure_time=m.exposure_time,
                f_number=m.f_number,
                focal_length=m.focal_length,
            )
            if m
            else None,
            place=Place(lat=m.gps_lat, lon=m.gps_lon, city=m.city, state=m.state, country=m.country)
            if m
            else None,
            files=[
                FileOut(
                    role=f.role,
                    format=f.format,
                    bytes=f.bytes,
                    width=f.width,
                    height=f.height,
                    sha256=f.sha256,
                    url=media_url(a.id, f.role),
                )
                for f in sorted(a.files, key=lambda f: f.role)
                if f.trashed_at is None
            ]
            + _rebuilt_original(a),
            captions=[
                CaptionOut(
                    kind=c.kind,
                    lang=c.lang,
                    text=c.text,
                    source=c.source,
                    model=c.model,
                    machine_translated=c.original is not None,
                )
                for c in notes.captions.values()
            ],
            tags=[
                TagOut(name=t.name, label=t.label, source=t.source, confidence=t.confidence)
                for t in notes.tags
            ],
            objects=[
                ObjectOut(label=b.label, box=(b.x, b.y, b.w, b.h), confidence=b.confidence)
                for b in notes.boxes
            ],
            text=[
                TextLineOut(
                    text=b.label,
                    box=(b.x, b.y, b.w, b.h),
                    confidence=b.confidence,
                    sensitive=b.sensitive,
                )
                for b in notes.text
            ],
            albums=[AlbumRef(id=al.id, name=al.name) for al in albums],
            quality=quality,
            people=faces or [],
        )


class AssetPage(BaseModel):
    items: list[AssetOut]
    total: int
    next_cursor: str | None


class ReasonOut(BaseModel):
    kind: str
    detail: str
    score: float | None


class HitOut(BaseModel):
    asset: AssetOut
    score: float
    reasons: list[ReasonOut]

    @classmethod
    def of(cls, h: Hit) -> "HitOut":
        return cls(
            asset=AssetOut.of(h.asset),
            score=round(h.score, 6),
            reasons=[ReasonOut(kind=r.kind, detail=r.detail, score=r.score) for r in h.reasons],
        )


class SearchOut(BaseModel):
    items: list[HitOut]
    total: int
    visual: bool = Field(description="Visual (embedding) search took part")


class ChatTurn(BaseModel):
    question: str = Field(max_length=500)
    arguments: dict[str, Any] = Field(description="`arguments` from that turn's answer")


class ChatIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    history: list[ChatTurn] = Field(
        default_factory=list, max_length=6, description="Earlier turns, for follow-ups"
    )


class ChatOut(BaseModel):
    explanation: str
    query: str = Field(description="Words searched for (empty: filters only)")
    filters: dict[str, str] = Field(description="Filters applied, as query parameters")
    unmatched: list[str] = Field(description="Names not in this library, searched as words")
    arguments: dict[str, Any] = Field(description="Send back in `history` for a follow-up")
    link: str = Field(description="The same search in the web UI")
    items: list[AssetOut]
    total: int


class AlbumOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    smart: bool
    count: int | None
    query: str | None
    filters: dict[str, str] | None
    cover_url: str | None
    visibility: Literal["library", "restricted"]
    created_at: datetime

    @classmethod
    def of(cls, summary: AlbumSummary) -> "AlbumOut":
        al = summary.album
        return cls(
            id=al.id,
            name=al.name,
            description=al.description,
            visibility="restricted" if al.restricted else "library",
            smart=al.smart,
            count=summary.count,
            query=al.query,
            filters=smart_filters(al).to_query() if al.smart else None,
            cover_url=media_url(summary.cover, "thumb_m") if summary.cover else None,
            created_at=al.created_at,
        )


class AlbumIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field("", max_length=5000)
    visibility: Literal["library", "restricted"] = Field(
        "library", description="restricted: only you, admins and people you share it with"
    )


class VisibilityIn(BaseModel):
    visibility: Literal["library", "restricted"]


class ShareIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    level: Literal["view", "edit"] = "view"


class ShareOut(BaseModel):
    user_id: uuid.UUID
    email: str
    level: str


class SharingOut(BaseModel):
    visibility: Literal["library", "restricted"]
    owner_id: uuid.UUID | None
    shares: list[ShareOut]


class SmartAlbumIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    query: str = Field("", max_length=500, description="Search words")
    filters: dict[str, str] = Field(
        default_factory=dict, description="Same keys as GET /assets (year, camera, country, …)"
    )


class AssetIds(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=1000)


class Count(BaseModel):
    count: int


class TagIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class CaptionIn(BaseModel):
    kind: Literal["short", "detailed"] = "short"
    lang: Literal["en", "ms"] = "en"
    text: str = Field(max_length=2000, description="Empty removes your caption")


class Changed(BaseModel):
    changed: bool


class Queued(BaseModel):
    job_id: uuid.UUID = Field(description="Follow it at GET /jobs")


class Me(BaseModel):
    id: uuid.UUID
    email: str
    name: str
    role: str
    key: str = Field(description="Prefix of the key in use")
    scopes: list[str] = Field(description="What this key may do now")


class KeyOut(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    active: bool

    @classmethod
    def of(cls, k: ApiKey) -> "KeyOut":
        return cls(
            id=k.id,
            name=k.name,
            prefix=k.prefix,
            scopes=list(k.scopes),
            created_at=k.created_at,
            expires_at=k.expires_at,
            last_used_at=k.last_used_at,
            active=api_keys.is_active(k),
        )


class WebhookIn(BaseModel):
    url: str = Field(max_length=2000)
    events: list[str] = Field(min_length=1)
    active: bool = True


class WebhookOut(BaseModel):
    id: uuid.UUID
    url: str
    events: list[str]
    active: bool
    created_at: datetime

    @classmethod
    def of(cls, h: Webhook) -> "WebhookOut":
        return cls(
            id=h.id, url=h.url, events=list(h.events), active=h.active, created_at=h.created_at
        )


class WebhookCreated(WebhookOut):
    secret: str = Field(description="Signs every delivery. Shown only now; keep it safe.")


class DeliveryOut(BaseModel):
    id: uuid.UUID
    event: str
    status: str
    attempts: int
    response_code: int | None
    error: str | None
    created_at: datetime
    delivered_at: datetime | None

    @classmethod
    def of(cls, d: WebhookDelivery) -> "DeliveryOut":
        return cls(
            id=d.id,
            event=d.event,
            status=d.status,
            attempts=d.attempts,
            response_code=d.response_code,
            error=d.error,
            created_at=d.created_at,
            delivered_at=d.delivered_at,
        )


class ExportIn(BaseModel):
    name: str = Field("Export", min_length=1, max_length=200)
    asset_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10_000)
    album_id: uuid.UUID | None = Field(None, description="Export an album instead of asset_ids")
    files: Literal["original", "jpeg", "webp", "access"] = Field(
        "original",
        description="As stored, converted at full size, or the viewing copy",
    )
    xmp: bool = Field(True, description="An XMP sidecar per photo")
    bagit: bool = Field(True, description="Pack as a BagIt bag with checksums")
    hide_ids: bool = Field(
        True, description="Black out lines holding an IC or card number (a JPEG copy is sent)"
    )
    blur_faces: bool = Field(False, description="Pixelate every face found")


class ExportOut(BaseModel):
    id: uuid.UUID
    name: str
    status: str = Field(description="queued, ready, failed or expired")
    count: int
    bytes: int
    options: dict[str, Any]
    created_at: datetime
    finished_at: datetime | None
    expires_at: datetime | None
    error: str | None
    download_url: str | None

    @classmethod
    def of(cls, e: Export) -> "ExportOut":
        return cls(
            id=e.id,
            name=e.name,
            status=e.status,
            count=e.count,
            bytes=e.bytes,
            options=dict(e.options),
            created_at=e.created_at,
            finished_at=e.finished_at,
            expires_at=e.expires_at,
            error=e.error,
            download_url=f"{API}/exports/{e.id}/download" if e.status == "ready" else None,
        )


class ReindexIn(BaseModel):
    module: str = Field(description="embed, detect, caption or quality")
    which: Literal["outdated", "all"] = "outdated"
    album_id: uuid.UUID | None = None
    asset_ids: list[uuid.UUID] | None = Field(None, max_length=100_000)
    dry_run: bool = Field(True, description="Only count and estimate; nothing is queued")


class ReindexOut(BaseModel):
    module: str
    model: str
    version: str
    which: str
    in_scope: int
    current: int
    to_run: int
    estimated_seconds: int
    estimate_measured: bool
    jobs: int = Field(description="Jobs queued (0 on a dry run)")


class ConceptIn(BaseModel):
    name: str = Field(max_length=100, description="Also the tag matching photos get")
    description: str | None = Field(None, max_length=500)
    positives: list[uuid.UUID] = Field(default_factory=list, max_length=500)
    negatives: list[uuid.UUID] = Field(default_factory=list, max_length=500)


class ConceptExamplesIn(BaseModel):
    ids: list[uuid.UUID] = Field(max_length=500)
    kind: Literal["positive", "negative", "none"]


class ConceptTrainIn(BaseModel):
    threshold: float | None = Field(None, ge=0.05, le=0.99)


class ConceptPreviewOut(BaseModel):
    threshold: float
    matches: int = Field(description="Photos at or above the threshold")
    scored: int
    top: list[dict[str, Any]] = Field(description="Best matches that are not examples")
    unsure: list[dict[str, Any]] = Field(description="Near the threshold: good next examples")


class ConceptOut(BaseModel):
    id: uuid.UUID
    name: str
    tag: str
    description: str | None
    positives: list[str]
    negatives: list[str]
    threshold: float
    version: int
    trained_at: datetime | None
    stats: dict[str, Any]
    applied_version: int | None
    applied_at: datetime | None
    matched: int
    preview: ConceptPreviewOut | None = None

    @classmethod
    def of(cls, c: Concept, preview: ConceptPreviewOut | None = None) -> "ConceptOut":
        return cls(
            id=c.id,
            name=c.name,
            tag=c.tag,
            description=c.description,
            positives=c.positives,
            negatives=c.negatives,
            threshold=c.threshold,
            version=c.version,
            trained_at=c.trained_at,
            stats=c.stats,
            applied_version=c.applied_version,
            applied_at=c.applied_at,
            matched=c.matched,
            preview=preview,
        )
