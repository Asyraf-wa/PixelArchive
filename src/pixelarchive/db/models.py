"""Phase 0 tables. Later phases add analyses, tags, captions, embeddings, faces, groups, ...

See docs/ARCHITECTURE.md §5 for the full data model.
"""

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
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pixelarchive.db.base import Base
from pixelarchive.db.types import JSONType, UTCDateTime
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


class Collection(TimestampMixin, Base):
    """A set of assets that share compression policy (e.g. 'Events 2024', 'Scanned letters')."""

    __tablename__ = "collections"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(200), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    compression_mode: Mapped[str] = mapped_column(String(20), default=CompressionMode.ARCHIVAL)
    remove_originals: Mapped[bool] = mapped_column(Boolean, default=False)
    quality_threshold: Mapped[float | None] = mapped_column(Float)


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
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    files: Mapped[list["File"]] = relationship(back_populates="asset", cascade="all, delete-orphan")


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
    last_fixity_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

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


class Setting(Base):
    """Runtime settings changed from the UI (module toggles, thresholds)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


__all__ = [
    "Album",
    "AlbumAsset",
    "Asset",
    "AssetStatus",
    "AuditLog",
    "Collection",
    "CompressionMode",
    "File",
    "FileRole",
    "Job",
    "JobStatus",
    "OriginalState",
    "Role",
    "Setting",
    "User",
]
