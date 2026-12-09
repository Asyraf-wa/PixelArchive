"""Bring files into the archive: hash, de-duplicate, store the original, queue processing.

Ingest is quick and synchronous; decoding, metadata, renditions and compression run as jobs.
"""

import os
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import AlbumAsset, Asset, AssetStatus, File, FileRole
from pixelarchive.jobs import enqueue
from pixelarchive.media.probe import RAW_SUFFIXES, probe
from pixelarchive.media.tools import MediaError
from pixelarchive.services import audit
from pixelarchive.storage import Storage, cas_key, sha256_file

log = structlog.get_logger(__name__)

IMAGE_SUFFIXES = (
    frozenset(
        {
            ".jpg",
            ".jpeg",
            ".jpe",
            ".jfif",
            ".png",
            ".tif",
            ".tiff",
            ".webp",
            ".avif",
            ".heic",
            ".heif",
            ".jxl",
            ".gif",
            ".bmp",
        }
    )
    | RAW_SUFFIXES
)

PROCESS_VERSION = 1


@dataclass(frozen=True)
class IngestResult:
    path: Path
    status: Literal["new", "duplicate", "skipped"]
    asset_id: uuid.UUID | None = None
    reason: str | None = None


def iter_image_files(paths: Iterable[Path], *, recursive: bool = True) -> Iterator[Path]:
    """Image files under `paths`, in a stable order. Hidden files and folders are skipped."""
    for root in paths:
        if root.is_file():
            if root.suffix.lower() in IMAGE_SUFFIXES:
                yield root
            continue
        if not root.is_dir():
            continue
        walker = os.walk(root) if recursive else [(str(root), [], os.listdir(root))]
        for dirpath, dirnames, filenames in walker:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if not name.startswith(".") and p.suffix.lower() in IMAGE_SUFFIXES and p.is_file():
                    yield p


class Ingestor:
    def __init__(
        self, session_factory: sessionmaker[Session], storage: Storage, settings: Settings
    ) -> None:
        self.session_factory = session_factory
        self.storage = storage
        self.settings = settings

    def ingest_file(
        self,
        path: Path,
        *,
        collection_id: uuid.UUID | None = None,
        album_id: uuid.UUID | None = None,
        actor: str = audit.SYSTEM,
    ) -> IngestResult:
        sha = sha256_file(path)
        with session_scope(self.session_factory) as s:
            existing = s.scalar(select(Asset).where(Asset.sha256_original == sha))
            if existing is not None:
                self._add_to_album(s, existing.id, album_id)
                return IngestResult(path, "duplicate", existing.id, "same file already archived")

        media = self.settings.media
        try:
            info = probe(path, max_pixels=media.max_pixels, max_file_bytes=media.max_file_bytes)
        except MediaError as e:
            log.info("ingest.skipped", path=str(path), reason=str(e))
            return IngestResult(path, "skipped", reason=str(e))

        suffix = path.suffix.lower() if len(path.suffix) <= 6 else ""
        key = cas_key(sha, suffix)
        size = self.storage.put_file(key, path)  # content-addressed: safe to repeat
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)

        try:
            with session_scope(self.session_factory) as s:
                asset = Asset(
                    collection_id=collection_id,
                    sha256_original=sha,
                    original_filename=path.name[:1024],
                    mime_type=info.mime,
                    bytes_original=size,
                    format=info.format,
                    width=info.width,
                    height=info.height,
                    orientation=info.orientation,
                    file_modified_at=mtime,
                    status=AssetStatus.INGESTING,
                )
                s.add(asset)
                s.flush()
                s.add(
                    File(
                        asset_id=asset.id,
                        role=FileRole.ORIGINAL,
                        storage_key=key,
                        format=info.format,
                        bytes=size,
                        sha256=sha,
                        width=info.width,
                        height=info.height,
                    )
                )
                self._add_to_album(s, asset.id, album_id)
                audit.record(
                    s,
                    actor=actor,
                    action="asset.ingest",
                    entity="asset",
                    entity_id=asset.id,
                    after={
                        "filename": path.name,
                        "sha256": sha,
                        "bytes": size,
                        "format": info.format,
                        "collection_id": collection_id,
                    },
                )
                enqueue(
                    s,
                    "asset.process",
                    {"asset_id": str(asset.id)},
                    dedupe_key=f"{asset.id}:process:v{PROCESS_VERSION}",
                )
                asset_id = asset.id
        except IntegrityError:
            # Same file ingested concurrently by another process: theirs won.
            with self.session_factory() as s:
                other = s.scalar(select(Asset.id).where(Asset.sha256_original == sha))
            return IngestResult(path, "duplicate", other, "same file already archived")
        return IngestResult(path, "new", asset_id)

    @staticmethod
    def _add_to_album(s: Session, asset_id: uuid.UUID, album_id: uuid.UUID | None) -> None:
        if album_id is None:
            return
        if s.get(AlbumAsset, (album_id, asset_id)) is not None:
            return
        s.add(AlbumAsset(album_id=album_id, asset_id=asset_id))
