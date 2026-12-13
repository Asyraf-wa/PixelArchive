"""Fixity: periodically re-read stored files and compare their SHA-256 with the recorded value.

A file that fails is marked with when and how ("missing": it cannot be read; "changed": its
bytes differ). Alerts go out when a file starts failing and when it passes again (restored
from a backup): an audit row and a webhook each time, and one email per sweep summing up
what changed (ADR 0020). A file that keeps failing is listed under Storage → Fixity and in
the banner admins see on every page until it is fixed.
"""

import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import structlog
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from pixelarchive.config import Settings
from pixelarchive.db.models import File
from pixelarchive.services import audit, mail, webhooks
from pixelarchive.storage import Storage, StorageError
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

MISSING = "missing"
CHANGED = "changed"
MAIL_LIST = 50  # files named in one alert email; the rest are counted


def check(storage: Storage, f: File) -> str | None:
    """None when the file matches its checksum, else MISSING or CHANGED."""
    h = hashlib.sha256()
    try:
        with storage.open(f.storage_key) as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
    except (StorageError, OSError):
        return MISSING
    return None if h.hexdigest() == f.sha256 else CHANGED


def verify(storage: Storage, f: File) -> bool:
    return check(storage, f) is None


@dataclass(frozen=True)
class Change:
    file_id: uuid.UUID
    asset_id: uuid.UUID
    role: str
    name: str
    problem: str | None  # None: passed again


@dataclass
class FixityReport:
    checked: int = 0
    failed: list[str] = field(default_factory=list)  # every failing file checked (CLI)
    newly_failed: list[Change] = field(default_factory=list)
    recovered: list[Change] = field(default_factory=list)


def _change(f: File, problem: str | None) -> Change:
    return Change(f.id, f.asset_id, f.role, f.asset.original_filename, problem)


def _record(
    session: Session, f: File, problem: str | None, now: datetime, report: FixityReport
) -> None:
    """Store the result of checking `f`; alert when it starts failing or passes again."""
    was = f.fixity_failed_at is not None
    f.last_fixity_at = now
    if problem is None:
        f.fixity_failed_at, f.fixity_problem = None, None
        if was:
            report.recovered.append(_change(f, None))
            audit.record(
                session,
                actor=audit.SYSTEM,
                action="fixity.recovered",
                entity="file",
                entity_id=f.id,
                after={"asset_id": f.asset_id, "role": f.role},
            )
            webhooks.emit(
                session,
                "fixity.recovered",
                {"asset_id": f.asset_id, "role": f.role, "file_id": f.id},
            )
            log.info("fixity.recovered", asset_id=str(f.asset_id), role=f.role)
        return
    report.failed.append(f"{f.asset_id} {f.role} {f.storage_key} ({problem})")
    if was and f.fixity_problem == problem:
        return  # still failing the same way: already alerted
    f.fixity_failed_at = f.fixity_failed_at or now
    f.fixity_problem = problem
    report.newly_failed.append(_change(f, problem))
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
            "problem": problem,
        },
    )
    webhooks.emit(
        session,
        "fixity.failed",
        {"asset_id": f.asset_id, "role": f.role, "file_id": f.id, "problem": problem},
    )
    log.error(
        "fixity.failed", asset_id=str(f.asset_id), role=f.role, key=f.storage_key, problem=problem
    )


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
    q = select(File).options(joinedload(File.asset))
    if not check_all:
        cutoff = now - timedelta(days=settings.fixity.interval_days)
        q = q.where(or_(File.last_fixity_at.is_(None), File.last_fixity_at < cutoff))
    q = q.order_by(File.last_fixity_at.is_not(None), File.last_fixity_at, File.id)
    q = q.limit(limit or settings.fixity.batch_size)
    report = FixityReport()
    for f in session.scalars(q):
        report.checked += 1
        _record(session, f, check(storage, f), now, report)
    return report


def recheck(
    session: Session, storage: Storage, file_ids: Iterable[uuid.UUID] | None = None
) -> FixityReport:
    """Check again now: these files, or every failing one (after restoring from a backup)."""
    q = select(File).options(joinedload(File.asset)).where(File.fixity_failed_at.is_not(None))
    if file_ids is not None:
        q = q.where(File.id.in_(list(file_ids)))
    report = FixityReport()
    now = utcnow()
    for f in session.scalars(q.order_by(File.fixity_failed_at)):
        report.checked += 1
        _record(session, f, check(storage, f), now, report)
    return report


def failures(session: Session, limit: int = 1000) -> list[File]:
    """Files failing their checksum, oldest failure first."""
    q = (
        select(File)
        .options(joinedload(File.asset))
        .where(File.fixity_failed_at.is_not(None))
        .order_by(File.fixity_failed_at, File.id)
        .limit(limit)
    )
    return list(session.scalars(q))


# ---- the alert email -----------------------------------------------------------------------


def _line(c: Change) -> str:
    what = {MISSING: "missing", CHANGED: "changed", None: "passes again"}[c.problem]
    return f"- {c.name} ({c.role}): {what}  [{c.asset_id}]"


def alert_body(settings: Settings, newly: list[Change], recovered: list[Change], still: int) -> str:
    """Plain text, in English: alerts go to admins and to mail filters, and stay readable in
    any client. The page they link to is translated."""
    parts = ["PixelArchive checked its stored files.", ""]
    if newly:
        parts.append(f"{len(newly)} file(s) no longer match their checksum:")
        parts.extend(_line(c) for c in newly[:MAIL_LIST])
        if len(newly) > MAIL_LIST:
            parts.append(f"- and {len(newly) - MAIL_LIST} more")
        parts.append("")
        parts.append("Restore them from a backup, then choose Check again on the Fixity page.")
        parts.append("")
    if recovered:
        parts.append(f"{len(recovered)} file(s) match their checksum again:")
        parts.extend(_line(c) for c in recovered[:MAIL_LIST])
        parts.append("")
    parts.append(f"Files failing now: {still}.")
    base = (settings.mail.link_base or "").rstrip("/")
    parts.append(
        f"Details: {base}/storage/fixity" if base else "Details: Storage → Fixity in PixelArchive."
    )
    return "\n".join(parts) + "\n"


def notify(
    session: Session, settings: Settings, newly: list[Change], recovered: list[Change], *, key: str
) -> bool:
    """Queue one email about what changed in a sweep. False when mail is off or nothing changed."""
    if not mail.enabled(settings) or not (newly or recovered):
        return False
    still = len(failures(session))
    if newly:
        subject = f"[PixelArchive] {len(newly)} stored file(s) failed their checksum"
    else:
        subject = f"[PixelArchive] {len(recovered)} file(s) pass their checksum again"
    body = alert_body(settings, newly, recovered, still)
    return mail.queue_mail(
        session, mail.recipients(session, settings), subject, body, dedupe_key=f"mail:fixity:{key}"
    )
