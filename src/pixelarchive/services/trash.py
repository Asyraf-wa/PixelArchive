"""Originals in trash: restore, rebuild, and purge after the retention period.

Purge is the only place that deletes an original's bytes (AGENTS.md rule 1). Before deleting it
re-checks that the archival file is present and intact.
"""

import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, File, FileRole, OriginalState
from pixelarchive.media.tools import MediaError, run
from pixelarchive.services import audit
from pixelarchive.services.fixity import verify
from pixelarchive.storage import Storage, materialize, sha256_file
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)


@dataclass
class PurgeReport:
    purged: int = 0
    bytes_freed: int = 0
    blocked: list[str] = field(default_factory=list)


def trashed_originals(session: Session, *, due_before: datetime | None = None) -> list[File]:
    q = select(File).where(File.role == FileRole.ORIGINAL, File.trashed_at.is_not(None))
    if due_before is not None:
        q = q.where(File.trashed_at <= due_before)
    return list(session.scalars(q.order_by(File.trashed_at)))


def rebuildable(asset: Asset) -> File | None:
    """The archival JPEG XL that rebuilds this photo's original byte for byte, if the original
    itself is not kept."""
    if asset.file(FileRole.ORIGINAL) is not None:
        return None
    archival = asset.file(FileRole.ARCHIVAL)
    if archival is None or archival.exactness != "bytes" or archival.format != "jxl":
        return None
    return archival


def rebuild_into(storage: Storage, settings: Settings, asset: Asset, work: Path) -> Path:
    """The original JPEG rebuilt from the archival JXL into `work`, checked against the
    original's checksum. Raises ValueError when it cannot be rebuilt exactly."""
    archival = rebuildable(asset)
    if archival is None:
        raise ValueError("original cannot be rebuilt exactly")
    jxl = materialize(storage, archival.storage_key, work, "archival.jxl")
    rebuilt = work / "original.jpg"
    run([settings.media.djxl, jxl, rebuilt])
    if sha256_file(rebuilt) != asset.sha256_original:
        raise MediaError("rebuilt file does not match the original checksum")
    return rebuilt


def restore(
    session: Session, storage: Storage, settings: Settings, asset_id: uuid.UUID, *, actor: str
) -> str:
    """Bring an original back: from trash, or rebuilt from a byte-exact archival JXL."""
    asset = session.get(Asset, asset_id, options=[selectinload(Asset.files)])
    if asset is None:
        raise LookupError(f"asset {asset_id} not found")
    trashed = next((f for f in asset.files if f.role == FileRole.ORIGINAL and f.trashed_at), None)
    if trashed is not None:
        trashed.trashed_at = None
        asset.original_state = OriginalState.KEPT
        audit.record(
            session,
            actor=actor,
            action="original.restore",
            entity="asset",
            entity_id=asset.id,
            after={"from": "trash"},
        )
        return "restored from trash"
    if asset.file(FileRole.ORIGINAL) is not None:
        return "original is already present"
    if rebuildable(asset) is None:
        raise ValueError("original was purged and cannot be rebuilt exactly")
    with tempfile.TemporaryDirectory(prefix="pxa-rebuild-") as d:
        rebuilt = rebuild_into(storage, settings, asset, Path(d))
        from pixelarchive.storage import cas_key

        key = cas_key(asset.sha256_original, ".jpg")
        size = storage.put_file(key, rebuilt)
    session.add(
        File(
            asset_id=asset.id,
            role=FileRole.ORIGINAL,
            storage_key=key,
            format="jpeg",
            bytes=size,
            sha256=asset.sha256_original,
            width=asset.width,
            height=asset.height,
        )
    )
    asset.original_state = OriginalState.KEPT
    audit.record(
        session,
        actor=actor,
        action="original.restore",
        entity="asset",
        entity_id=asset.id,
        after={"from": "jxl rebuild", "sha256": asset.sha256_original},
    )
    return "rebuilt byte-exact from the archival JXL"


def purge_due(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    actor: str = audit.SYSTEM,
    now: datetime | None = None,
    ignore_retention: bool = False,
) -> PurgeReport:
    now = now or utcnow()
    cutoff = None if ignore_retention else now - timedelta(days=settings.compression.trash_days)
    report = PurgeReport()
    for original in trashed_originals(session, due_before=cutoff or now):
        asset = session.get(Asset, original.asset_id, options=[selectinload(Asset.files)])
        assert asset is not None
        archival = asset.file(FileRole.ARCHIVAL)
        if archival is None or not storage.exists(archival.storage_key):
            report.blocked.append(f"{asset.id}: archival file missing")
            continue
        if not verify(storage, archival):
            report.blocked.append(f"{asset.id}: archival file failed its checksum")
            continue
        storage.delete(original.storage_key)
        session.delete(original)
        asset.original_state = (
            OriginalState.RECONSTRUCTIBLE if archival.exactness == "bytes" else OriginalState.PURGED
        )
        audit.record(
            session,
            actor=actor,
            action="original.purge",
            entity="asset",
            entity_id=asset.id,
            before={
                "storage_key": original.storage_key,
                "sha256": original.sha256,
                "bytes": original.bytes,
            },
            after={"original_state": asset.original_state},
        )
        report.purged += 1
        report.bytes_freed += original.bytes
    for msg in report.blocked:
        log.error("purge.blocked", reason=msg)
    return report
