"""Moving whole assets to the trash, back, and (after the retention period) out for good.

Trashing an asset hides it from the library; no file is touched. Restoring puts it back exactly
as it was. `purge_due` deletes assets that stayed in the trash for `compression.trash_days`: the
only path besides original purge that deletes stored files (AGENTS.md rule 1).
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, AssetStatus
from pixelarchive.services import audit, webhooks
from pixelarchive.services.search.docs import enqueue_refresh
from pixelarchive.storage import Storage
from pixelarchive.timeutil import utcnow

log = structlog.get_logger()


def trash_assets(s: Session, ids: Iterable[uuid.UUID], *, actor: str, reason: str) -> int:
    assets = s.scalars(
        select(Asset).where(Asset.id.in_(list(ids)), Asset.status == AssetStatus.READY)
    ).all()
    for a in assets:
        a.status, a.trashed_at = AssetStatus.TRASHED, utcnow()
        audit.record(
            s,
            actor=actor,
            action="asset.trash",
            entity="asset",
            entity_id=a.id,
            before={"status": AssetStatus.READY},
            after={"status": AssetStatus.TRASHED, "reason": reason},
        )
        webhooks.emit(s, "asset.trashed", {"asset_id": a.id, "reason": reason})
    return len(assets)


def restore_asset(s: Session, asset_id: uuid.UUID, *, actor: str) -> bool:
    a = s.get(Asset, asset_id)
    if a is None or a.status != AssetStatus.TRASHED:
        return False
    a.status, a.trashed_at = AssetStatus.READY, None
    audit.record(
        s,
        actor=actor,
        action="asset.restore",
        entity="asset",
        entity_id=a.id,
        before={"status": AssetStatus.TRASHED},
        after={"status": AssetStatus.READY},
    )
    webhooks.emit(s, "asset.restored", {"asset_id": a.id})
    return True


@dataclass
class AssetPurge:
    purged: int = 0
    bytes_freed: int = 0
    storage_keys: list[str] = field(default_factory=list)


def purge_due(
    s: Session,
    settings: Settings,
    *,
    actor: str = audit.SYSTEM,
    now: datetime | None = None,
    ignore_retention: bool = False,
) -> AssetPurge:
    """Delete trashed assets past retention from the database and list their stored files.

    The caller commits, then calls `delete_files` with the result: if the commit fails, nothing
    was deleted; if a file delete fails afterwards, only an orphan file is left behind.
    """
    now = now or utcnow()
    cutoff = now if ignore_retention else now - timedelta(days=settings.compression.trash_days)
    report = AssetPurge()
    purged_ids: list[uuid.UUID] = []
    due = s.scalars(
        select(Asset)
        .where(Asset.status == AssetStatus.TRASHED, Asset.trashed_at <= cutoff)
        .options(selectinload(Asset.files))
    ).all()
    for a in due:
        files = [
            {"role": f.role, "key": f.storage_key, "sha256": f.sha256, "bytes": f.bytes}
            for f in a.files
        ]
        audit.record(
            s,
            actor=actor,
            action="asset.purge",
            entity="asset",
            entity_id=a.id,
            before={
                "original_filename": a.original_filename,
                "sha256_original": a.sha256_original,
                "files": files,
            },
        )
        report.storage_keys += [f.storage_key for f in a.files]
        report.bytes_freed += sum(f.bytes for f in a.files)
        report.purged += 1
        purged_ids.append(a.id)
        s.delete(a)
    s.flush()
    enqueue_refresh(s, purged_ids)  # drops them from the full-text index
    return report


def delete_files(storage: Storage, keys: Iterable[str]) -> None:
    for key in keys:
        try:
            storage.delete(key)
        except Exception as e:  # keep going: a leftover file is harmless, a stop is not
            log.error("asset_purge.delete_failed", key=key, error=str(e))
