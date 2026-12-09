"""Fixity: periodically re-read stored files and compare their SHA-256 with the recorded value."""

import hashlib
from dataclasses import dataclass, field
from datetime import timedelta

import structlog
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import File
from pixelarchive.services import audit, webhooks
from pixelarchive.storage import Storage, StorageError
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)


def verify(storage: Storage, f: File) -> bool:
    h = hashlib.sha256()
    try:
        with storage.open(f.storage_key) as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
    except StorageError:
        return False
    return h.hexdigest() == f.sha256


@dataclass
class FixityReport:
    checked: int = 0
    failed: list[str] = field(default_factory=list)


def check_due(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    limit: int | None = None,
    check_all: bool = False,
) -> FixityReport:
    """Check files not verified within `fixity.interval_days`, oldest first.

    The caller commits (each call is one batch of `fixity.batch_size`)."""
    now = utcnow()
    q = select(File)
    if not check_all:
        cutoff = now - timedelta(days=settings.fixity.interval_days)
        q = q.where(or_(File.last_fixity_at.is_(None), File.last_fixity_at < cutoff))
    q = q.order_by(File.last_fixity_at.is_not(None), File.last_fixity_at, File.id)
    q = q.limit(limit or settings.fixity.batch_size)
    report = FixityReport()
    for f in session.scalars(q):
        report.checked += 1
        ok = verify(storage, f)
        f.last_fixity_at = now
        if ok:
            f.fixity_failed_at = None
            continue
        f.fixity_failed_at = now
        report.failed.append(f"{f.asset_id} {f.role} {f.storage_key}")
        audit.record(
            session,
            actor=audit.SYSTEM,
            action="fixity.failed",
            entity="file",
            entity_id=f.id,
            after={
                "asset_id": f.asset_id,
                "role": f.role,
                "storage_key": f.storage_key,
                "expected": f.sha256,
            },
        )
        webhooks.emit(
            session,
            "fixity.failed",
            {"asset_id": f.asset_id, "role": f.role, "file_id": f.id},
        )
        log.error("fixity.failed", asset_id=str(f.asset_id), role=f.role, key=f.storage_key)
    return report
