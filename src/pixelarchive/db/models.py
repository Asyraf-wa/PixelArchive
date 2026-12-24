"""Phase 0 tables. Later phases add analyses, tags, captions, embeddings, faces, groups, ...

See docs/ARCHITECTURE.md §5 for the full data model.
"""

import secrets
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pixelarchive.db.base import Base
from pixelarchive.db.types import JSONType, UTCDateTime, VectorType
from pixelarchive.ids import uuid7
from pixelarchive.timeutil import utcnow

# Enums are stored as plain strings: portable, and adding a value needs no migration.


class Role(StrEnum):
    ADMIN = "admin"
    CURATOR = "curator"
    CONTRIBUTOR = "contributor"
    VIEWER = "viewer"


class CompressionMode(StrEnum):
    ARCHIVAL = "archival"  # lossless JXL, original reconstructible
    BALANCED = "balanced"  # visually lossless
    AGGRESSIVE = "aggressive"


class AssetStatus(StrEnum):
    INGESTING = "ingesting"
    READY = "ready"
    FAILED = "failed"  # could not be processed; original is kept, see `error`
    TRASHED = "trashed"


class OriginalState(StrEnum):
    KEPT = "kept"
    RECONSTRUCTIBLE = "reconstructible"  # removed, but rebuildable bit-exact from archival JXL
    TRASH = "trash"
    PURGED = "purged"


class FileRole(StrEnum):
    ORIGINAL = "original"
    ARCHIVAL = "archival"
    ACCESS = "access"
    THUMB_S = "thumb_s"
    THUMB_M = "thumb_m"
    DERIVATIVE = "derivative"
    XMP = "xmp"  # sidecar with the asset's metadata, for other tools (Lightroom, digiKam…)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"  # will retry
    DEAD = "dead"  # gave up after max attempts


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str | None] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default=Role.VIEWER)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Copied into the session cookie at sign-in; changing it ends every session (ADR 0024).
    session_key: Mapped[str] = mapped_column(
        String(64), default=lambda: secrets.token_urlsafe(24), server_default=""
    )


class Invite(Base):
    """An invitation to create an account, until it is accepted or withdrawn (ADR 0024)."""

    __tablename__ = "invites"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))
    nonce: Mapped[str] = mapped_column(String(64))  # part of what the link's signature covers
    invited_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Collection(TimestampMixin, Base):
    """A set of assets that share compression policy (e.g. 'Events 2024', 'Scanned letters')."""

    __tablename__ = "collections"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(200), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    compression_mode: Mapped[str] = mapped_column(String(20), default=CompressionMode.ARCHIVAL)
    # On by default: in archival mode only originals the archival file rebuilds exactly go
    # (ADR 0014); lossy modes delete pixels, so the UI asks before turning this on for them.
    remove_originals: Mapped[bool] = mapped_column(Boolean, default=True)
    quality_threshold: Mapped[float | None] = mapped_column(Float)
    # Longest side kept, in pixels, for lossy modes (None: full size). Larger photos are
    # shrunk when compressed; with remove_originals the full-size pixels go (ADR 0018).
    max_edge: Mapped[int | None] = mapped_column(Integer)


class WatchFolder(TimestampMixin, Base):
    """A server folder imported automatically (ADR 0016). Its files are only read: never
    moved, changed or deleted."""

    __tablename__ = "watch_folders"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    path: Mapped[str] = mapped_column(String(1024), unique=True)
    collection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("collections.id", ondelete="SET NULL")
    )
    album_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("albums.id", ondelete="SET NULL"))
    recursive: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=5)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    last_scan_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    imported: Mapped[int] = mapped_column(Integer, default=0)  # new photos, all scans


class WatchFile(Base):
    """A file a watch folder has seen, so later scans skip it unless its size or time
    changes (no need to hash every file again)."""

    __tablename__ = "watch_files"
    __table_args__ = (UniqueConstraint("folder_id", "rel_path"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    folder_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("watch_folders.id", ondelete="CASCADE"), index=True
    )
    rel_path: Mapped[str] = mapped_column(String(2048))
    size: Mapped[int] = mapped_column(BigInteger)
    mtime_ns: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16))  # new, duplicate, skipped
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"))
    reason: Mapped[str | None] = mapped_column(Text)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Asset(TimestampMixin, Base):
    __tablename__ = "assets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    collection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("collections.id", ondelete="SET NULL"), index=True
    )
    sha256_original: Mapped[str] = mapped_column(String(64), unique=True)
    original_filename: Mapped[str] = mapped_column(String(1024))
    mime_type: Mapped[str | None] = mapped_column(String(100))
    bytes_original: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), default=AssetStatus.INGESTING, index=True)
    original_state: Mapped[str] = mapped_column(String(20), default=OriginalState.KEPT)
    taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    orientation: Mapped[int | None] = mapped_column(Integer)
    format: Mapped[str | None] = mapped_column(String(20))
    taken_at_source: Mapped[str | None] = mapped_column(String(60))  # EXIF tag or "file_mtime"
    file_modified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Perceptual hashes (signed 64-bit) for near-duplicate search.
    phash: Mapped[int | None] = mapped_column(BigInteger, index=True)
    dhash: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)
    trashed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)  # whole asset
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    files: Mapped[list["File"]] = relationship(back_populates="asset", cascade="all, delete-orphan")
    meta: Mapped["AssetMetadata | None"] = relationship(
        back_populates="asset", cascade="all, delete-orphan", uselist=False
    )

    def file(self, role: str) -> "File | None":
        return next((f for f in self.files if f.role == role and f.trashed_at is None), None)


class AssetMetadata(Base):
    """Typed EXIF/XMP/IPTC fields for filtering, plus everything exiftool returned in `raw`."""

    __tablename__ = "asset_metadata"

    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True
    )
    camera_make: Mapped[str | None] = mapped_column(String(200), index=True)
    camera_model: Mapped[str | None] = mapped_column(String(200), index=True)
    lens: Mapped[str | None] = mapped_column(String(300))
    software: Mapped[str | None] = mapped_column(String(300))
    iso: Mapped[int | None] = mapped_column(Integer)
    exposure_time: Mapped[float | None] = mapped_column(Float)
    f_number: Mapped[float | None] = mapped_column(Float)
    focal_length: Mapped[float | None] = mapped_column(Float)
    gps_lat: Mapped[float | None] = mapped_column(Float)
    gps_lon: Mapped[float | None] = mapped_column(Float)
    gps_alt: Mapped[float | None] = mapped_column(Float)
    offset_known: Mapped[bool] = mapped_column(Boolean, default=False)
    artist: Mapped[str | None] = mapped_column(String(500))
    copyright: Mapped[str | None] = mapped_column(String(1000))
    title: Mapped[str | None] = mapped_column(String(1000))
    description: Mapped[str | None] = mapped_column(Text)
    keywords: Mapped[list[str]] = mapped_column(JSONType, default=list)
    icc_profile: Mapped[str | None] = mapped_column(String(300))
    # Offline reverse geocoding of gps_lat/gps_lon (media/geocode.py): nearest listed place.
    country: Mapped[str | None] = mapped_column(String(100), index=True)
    country_code: Mapped[str | None] = mapped_column(String(2))
    state: Mapped[str | None] = mapped_column(String(200))
    city: Mapped[str | None] = mapped_column(String(200), index=True)
    raw: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    extracted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    asset: Mapped[Asset] = relationship(back_populates="meta")

    __table_args__ = (Index("ix_asset_metadata_gps", "gps_lat", "gps_lon"),)


class File(TimestampMixin, Base):
    """A stored file belonging to an asset: the original or one of its renditions."""

    __tablename__ = "files"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20))
    storage_key: Mapped[str] = mapped_column(String(1024))
    format: Mapped[str] = mapped_column(String(20))
    bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    quality_score: Mapped[float | None] = mapped_column(Float)
    exactness: Mapped[str | None] = mapped_column(String(10))  # bytes / pixels / visual
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    last_fixity_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    fixity_failed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    fixity_problem: Mapped[str | None] = mapped_column(String(16))  # "missing" or "changed"
    # Set when an original moves to trash; the bytes are deleted by the purge job later.
    trashed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)

    asset: Mapped[Asset] = relationship(back_populates="files")

    __table_args__ = (Index("ix_files_asset_role", "asset_id", "role"),)


class Album(TimestampMixin, Base):
    __tablename__ = "albums"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    # Smart albums hold a saved search instead of members: `rules` are library filters as a
    # query-string dict, `query` the search words (None: filters only).
    rules: Mapped[dict[str, str] | None] = mapped_column(JSONType)
    query: Mapped[str | None] = mapped_column(String(500))
    # "library": everyone signed in sees it. "restricted": only its owner, admins and the
    # people in `album_access` (ADR 0010).
    visibility: Mapped[str] = mapped_column(String(16), default="library", server_default="library")

    @property
    def smart(self) -> bool:
        return self.rules is not None

    @property
    def restricted(self) -> bool:
        return self.visibility == "restricted"


class AlbumAccess(Base):
    """Someone a restricted album is shared with: `view` (see it and its photos as an album) or
    `edit` (also add and remove photos, rename)."""

    __tablename__ = "album_access"

    album_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("albums.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    level: Mapped[str] = mapped_column(String(8), default="view")
    granted_by: Mapped[str] = mapped_column(String(320))
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AlbumAsset(Base):
    __tablename__ = "album_assets"

    album_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("albums.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0)
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Job(TimestampMixin, Base):
    """Database-backed job queue (ADR 0001). Claimed with SELECT ... FOR UPDATE SKIP LOCKED."""

    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    kind: Mapped[str] = mapped_column(String(100))
    queue: Mapped[str] = mapped_column(String(20), default="cpu")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default=JobStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    # Idempotency key, e.g. "<asset_id>:thumbs:v1". Enqueueing the same key twice is a no-op.
    dedupe_key: Mapped[str | None] = mapped_column(String(300), unique=True)
    run_after: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    locked_by: Mapped[str | None] = mapped_column(String(200))
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONType)

    __table_args__ = (Index("ix_jobs_claim", "status", "queue", "run_after", "priority"),)


class DuplicateReview(Base):
    """A curator's decision on a near-duplicate group, so the group is not shown again.

    `group_key` is the SHA-256 of the sorted asset ids: if the group gains or loses a member it
    gets a new key and comes back for review.
    """

    __tablename__ = "duplicate_reviews"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    group_key: Mapped[str] = mapped_column(String(64), unique=True)
    asset_ids: Mapped[list[str]] = mapped_column(JSONType, default=list)
    decision: Mapped[str] = mapped_column(String(20))  # keep_all / resolved
    decided_by: Mapped[str] = mapped_column(String(320))
    decided_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(320))  # "user:<id>", "system", "api:<key id>"
    action: Mapped[str] = mapped_column(String(100), index=True)
    entity: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[str | None] = mapped_column(String(100))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    ip: Mapped[str | None] = mapped_column(String(45))

    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"),)


class AnalysisStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Analysis(Base):
    """One run of one analyzer on one asset. Append-only (ADR 0006): a new run adds a row and
    its children; `is_current` moves to it only when it succeeds."""

    __tablename__ = "analyses"
    __table_args__ = (Index("ix_analyses_current", "asset_id", "module", "is_current"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    module: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(200))
    model_version: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    status: Mapped[str] = mapped_column(String(16), default=AnalysisStatus.RUNNING)
    error: Mapped[str | None] = mapped_column(Text)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Embedding(Base):
    """Unit-length image embedding (cosine similarity = dot product)."""

    __tablename__ = "embeddings"
    __table_args__ = (Index("ix_embeddings_model_asset", "model", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str] = mapped_column(String(200))
    dim: Mapped[int] = mapped_column(Integer)
    vector: Mapped[list[float]] = mapped_column(VectorType)


class Source(StrEnum):
    AI = "ai"
    HUMAN = "human"
    IMPORT = "import"
    CONCEPT = "concept"  # from a custom concept (a classifier trained by a curator)


class Tag(Base):
    """A word that describes an asset. AI tags belong to an analysis run and are read only while
    that run is current; human tags have no run. A human row with `rejected` hides the AI tag of
    the same name without changing AI output (AGENTS.md rules 3 and 4)."""

    __tablename__ = "tags"
    __table_args__ = (
        Index("ix_tags_asset", "asset_id"),
        Index("ix_tags_name", "name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(100))  # lower case
    lang: Mapped[str] = mapped_column(String(8), default="")  # "" = not tied to a language
    confidence: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(16), default=Source.AI)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    rejected: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Caption(Base):
    """A sentence about an asset. AI captions are append-only per run; a human caption (locked)
    takes precedence over AI ones of the same language and kind."""

    __tablename__ = "captions"
    __table_args__ = (Index("ix_captions_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    lang: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(16))  # short | detailed
    text: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16), default=Source.AI)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Detection(Base):
    """An object found in an asset. `bbox` is [x, y, width, height] as fractions of the image,
    so it fits any rendition."""

    __tablename__ = "detections"
    __table_args__ = (Index("ix_detections_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    label: Mapped[str] = mapped_column(String(100))  # English model label
    bbox: Mapped[list[float]] = mapped_column(JSONType)
    confidence: Mapped[float] = mapped_column(Float)


class OcrBlock(Base):
    """A line of text read from an asset. `bbox` is [x, y, width, height] as fractions of the
    image, like detections. Text can be personal (ID numbers): it never leaves the machine
    (AGENTS.md rule 8)."""

    __tablename__ = "ocr_blocks"
    __table_args__ = (Index("ix_ocr_blocks_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    bbox: Mapped[list[float]] = mapped_column(JSONType)
    lang: Mapped[str] = mapped_column(String(16), default="")  # the languages tried, e.g. msa+eng
    confidence: Mapped[float] = mapped_column(Float)
    # Kind of sensitive data in the line ("my_ic", "card") or "" (services/sensitive.py).
    sensitive: Mapped[str] = mapped_column(String(16), default="", server_default="")


class Person(Base):
    """Someone whose face appears in the library: a group of faces, named or not.
    Face data never leaves the machine (AGENTS.md rule 8); see ADR 0012."""

    __tablename__ = "people"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    # No foreign key: faces point at people, and a cover that goes away is simply re-picked.
    cover_face_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    created_by: Mapped[str] = mapped_column(String(200), default="system")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Face(Base):
    """A face found by the faces module. Detection is append-only like all AI output (one set
    per analysis run); `person_id` is the grouping, which clustering may change unless a
    person set it (`assigned_by = "human"`, AGENTS.md rule 4)."""

    __tablename__ = "faces"
    __table_args__ = (Index("ix_faces_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    bbox: Mapped[list[float]] = mapped_column(JSONType)  # x, y, w, h as fractions
    landmarks: Mapped[list[float]] = mapped_column(JSONType)  # 5 points, x/y fractions
    confidence: Mapped[float] = mapped_column(Float)
    embedding: Mapped[bytes] = mapped_column(LargeBinary)  # unit-length float32
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("people.id", ondelete="SET NULL"), nullable=True, index=True
    )
    assigned_by: Mapped[str | None] = mapped_column(String(16), nullable=True)  # cluster|human


class Event(TimestampMixin, Base):
    """Photos taken around the same time and place (ADR 0022). Found by services/events.py and
    rebuilt nightly; once `curated` (someone named, merged, corrected or hid it) a rebuild may
    add photos but never removes the event or takes photos out of it."""

    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str | None] = mapped_column(String(200))  # by people only; None: place + date
    description: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime)
    city: Mapped[str | None] = mapped_column(String(200))  # most common place in the photos
    country: Mapped[str | None] = mapped_column(String(100))
    curated: Mapped[bool] = mapped_column(Boolean, default=False)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)


class EventAsset(Base):
    """The one event a photo belongs to. `event_id` empty: someone took the photo out of its
    event, and a rebuild leaves it out."""

    __tablename__ = "event_assets"

    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True
    )
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), index=True
    )


class QualityScore(Base):
    """How technically good a photo is, all values 0-1 (higher is better). `aesthetic` comes
    from the image embedding and is None when there is none yet."""

    __tablename__ = "quality_scores"
    __table_args__ = (Index("ix_quality_scores_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    analysis_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), index=True
    )
    sharpness: Mapped[float] = mapped_column(Float)
    exposure: Mapped[float] = mapped_column(Float)
    aesthetic: Mapped[float | None] = mapped_column(Float)
    score: Mapped[float] = mapped_column(Float)
    details: Mapped[dict[str, float]] = mapped_column(JSONType, default=dict)


class ApiKey(Base):
    """A key for the REST API and MCP server. It acts as its owner, limited to its scopes
    (read, write, admin). Only a SHA-256 hash of the secret is stored: keys are long random
    strings, so a slow password hash adds nothing."""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    prefix: Mapped[str] = mapped_column(String(16), index=True)  # shown to tell keys apart
    secret_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list[str]] = mapped_column(JSONType, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Webhook(Base):
    """An HTTP endpoint told about events. Payloads are signed with `secret` (HMAC-SHA256),
    which has to be kept to sign, so it is stored as is and shown to admins once."""

    __tablename__ = "webhooks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    url: Mapped[str] = mapped_column(String(2000))
    secret: Mapped[str] = mapped_column(String(100))
    events: Mapped[list[str]] = mapped_column(JSONType, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (Index("ix_webhook_deliveries_hook", "webhook_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    webhook_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("webhooks.id", ondelete="CASCADE"))
    event: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|delivered|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    response_code: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Export(Base):
    """A zip of chosen photos with their metadata (XMP sidecars, CSV manifest, Dublin Core),
    optionally as a BagIt bag. Built by an `io` job into <library>/exports; expires."""

    __tablename__ = "exports"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|ready|failed|expired
    asset_ids: Mapped[list[str]] = mapped_column(JSONType, default=list)
    options: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    actor: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    count: Mapped[int] = mapped_column(Integer, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    error: Mapped[str | None] = mapped_column(Text)


class ShareLink(Base):
    """A link that shows an album, or a fixed set of photos, to anyone who has it, without an
    account (ADR 0019). The token is the link itself, kept as is so it can be copied again;
    revoking or expiry turns it off at once. Visitors see access-size copies without
    metadata, ID numbers hidden, optionally faces pixelated and a watermark drawn on."""

    __tablename__ = "share_links"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    token: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    message: Mapped[str | None] = mapped_column(Text)
    # Either an album (shows what it holds now) or the photos chosen when it was made.
    album_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("albums.id", ondelete="CASCADE"), index=True
    )
    asset_ids: Mapped[list[str] | None] = mapped_column(JSONType)
    password_hash: Mapped[str | None] = mapped_column(String(200))
    watermark: Mapped[str | None] = mapped_column(String(100))
    allow_download: Mapped[bool] = mapped_column(Boolean, default=False)
    blur_faces: Mapped[bool] = mapped_column(Boolean, default=False)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    actor: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    views: Mapped[int] = mapped_column(Integer, default=0)
    last_viewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Concept(Base):
    """A curator's own label, learnt from example photos: logistic regression on the stored
    image embeddings (ADR 0009). Training changes `weights`; applying copies them to the
    `applied_*` columns, which the `concept.apply` job uses to tag the library."""

    __tablename__ = "concepts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(100))
    tag: Mapped[str] = mapped_column(String(100), unique=True)  # lower case
    description: Mapped[str | None] = mapped_column(Text)
    positives: Mapped[list[str]] = mapped_column(JSONType, default=list)  # asset ids
    negatives: Mapped[list[str]] = mapped_column(JSONType, default=list)
    model: Mapped[str | None] = mapped_column(String(200))  # embedding model trained on
    weights: Mapped[list[float] | None] = mapped_column(JSONType)
    bias: Mapped[float | None] = mapped_column(Float)
    threshold: Mapped[float] = mapped_column(Float, default=0.5)
    version: Mapped[int] = mapped_column(Integer, default=0)  # +1 per training
    stats: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    trained_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    applied_version: Mapped[int | None] = mapped_column(Integer)
    applied_model: Mapped[str | None] = mapped_column(String(200))
    applied_weights: Mapped[list[float] | None] = mapped_column(JSONType)
    applied_bias: Mapped[float | None] = mapped_column(Float)
    applied_threshold: Mapped[float | None] = mapped_column(Float)
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    matched: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class SearchDoc(Base):
    """Words that describe an asset (file name, title, keywords, camera, place, albums, …),
    rebuilt by a job after anything they come from changes. Full-text indexed:
    to_tsvector('simple') + GIN on Postgres, the `search_fts` FTS5 table on SQLite."""

    __tablename__ = "search_docs"

    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True
    )
    text: Mapped[str] = mapped_column(Text, default="")
    # Labelled parts ({"filename": "…", "place": "…"}) to explain why a result matched.
    fields: Mapped[dict[str, str]] = mapped_column(JSONType, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Setting(Base):
    """Runtime settings changed from the UI (module toggles, thresholds)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


__all__ = [
    "Album",
    "AlbumAccess",
    "AlbumAsset",
    "Analysis",
    "AnalysisStatus",
    "ApiKey",
    "Asset",
    "AssetMetadata",
    "AssetStatus",
    "AuditLog",
    "Caption",
    "Collection",
    "CompressionMode",
    "Concept",
    "Detection",
    "Embedding",
    "Export",
    "Face",
    "File",
    "FileRole",
    "Job",
    "JobStatus",
    "OcrBlock",
    "OriginalState",
    "Person",
    "QualityScore",
    "Role",
    "SearchDoc",
    "Setting",
    "Source",
    "Tag",
    "User",
    "Webhook",
    "WebhookDelivery",
]
