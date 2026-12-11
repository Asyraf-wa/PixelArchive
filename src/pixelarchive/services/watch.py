"""Watch folders: server folders imported automatically (ADR 0016).

A scan lists the folder, skips files it has seen with the same size and time, waits until a
file has been still for `ingest.watch_settle_seconds` (a scanner or a copy may still be
writing it), and ingests the rest like `pixelarchive ingest`. Files in the folder are only
read: never moved, changed or deleted. Folders must sit inside `ingest.watch_roots`, so an
admin account cannot read arbitrary files on the server through the web.
"""

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Album, Collection, WatchFile, WatchFolder
from pixelarchive.i18n import N_
from pixelarchive.ids import uuid7
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import audit, resources
from pixelarchive.services.ingest import Ingestor, iter_image_files
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

INTERVALS = (5, 15, 60, 360, 1440)  # minutes offered in the UI


def check_path(settings: Settings, raw: str) -> Path:
    """The folder as an absolute, resolved path inside a watch root. Raises ValueError."""
    text = raw.strip()
    if not text:
        raise ValueError(N_("Enter the folder's path on the server."))
    path = Path(text)
    if not path.is_absolute():
        raise ValueError(N_("Use the full path, starting with /."))
    path = path.resolve()
    roots = settings.resolved_watch_roots
    if not any(path == r or path.is_relative_to(r) for r in roots):
        raise ValueError(N_("Watch folders must be inside a folder set in ingest.watch_roots."))
    storage = settings.resolved_storage_path
    if path == storage or path.is_relative_to(storage) or storage.is_relative_to(path):
        raise ValueError(N_("A watch folder cannot hold the archive's own files."))
    if not path.is_dir():
        raise ValueError(N_("That folder does not exist on the server."))
    if not os.access(path, os.R_OK | os.X_OK):
        raise ValueError(N_("The server cannot read that folder."))
    return path


def _check_links(s: Session, collection_id: uuid.UUID | None, album_id: uuid.UUID | None) -> None:
    if collection_id is not None and s.get(Collection, collection_id) is None:
        raise ValueError(N_("Collection not found."))
    if album_id is not None:
        album = s.get(Album, album_id)
        if album is None or album.smart:
            raise ValueError(N_("Choose an album that holds photos (not a smart album)."))


def _interval(minutes: int) -> int:
    if minutes not in INTERVALS:
        raise ValueError(N_("Choose how often to look."))
    return minutes


def _state(f: WatchFolder) -> dict[str, Any]:
    return {
        "path": f.path,
        "collection_id": f.collection_id,
        "album_id": f.album_id,
        "recursive": f.recursive,
        "enabled": f.enabled,
        "interval_minutes": f.interval_minutes,
    }


def create(
    s: Session,
    settings: Settings,
    path: str,
    *,
    collection_id: uuid.UUID | None = None,
    album_id: uuid.UUID | None = None,
    recursive: bool = True,
    interval_minutes: int = 5,
    actor: str,
    user_id: uuid.UUID | None = None,
) -> WatchFolder:
    folder = str(check_path(settings, path))
    if s.scalar(select(WatchFolder.id).where(WatchFolder.path == folder)) is not None:
        raise ValueError(N_("That folder is already watched."))
    _check_links(s, collection_id, album_id)
    f = WatchFolder(
        path=folder,
        collection_id=collection_id,
        album_id=album_id,
        recursive=recursive,
        interval_minutes=_interval(interval_minutes),
        enabled=True,
        imported=0,
        created_by=user_id,
    )
    s.add(f)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="watch.create",
        entity="watch_folder",
        entity_id=f.id,
        after=_state(f),
    )
    return f


def update(
    s: Session,
    f: WatchFolder,
    *,
    collection_id: uuid.UUID | None,
    album_id: uuid.UUID | None,
    recursive: bool,
    interval_minutes: int,
    enabled: bool,
    actor: str,
) -> None:
    _check_links(s, collection_id, album_id)
    before = _state(f)
    f.collection_id, f.album_id = collection_id, album_id
    f.recursive, f.enabled = recursive, enabled
    f.interval_minutes = _interval(interval_minutes)
    audit.record(
        s,
        actor=actor,
        action="watch.update",
        entity="watch_folder",
        entity_id=f.id,
        before=before,
        after=_state(f),
    )


def delete(s: Session, f: WatchFolder, *, actor: str) -> None:
    """Stop watching. Photos already imported stay; files in the folder are not touched."""
    audit.record(
        s,
        actor=actor,
        action="watch.delete",
        entity="watch_folder",
        entity_id=f.id,
        before=_state(f),
    )
    s.delete(f)


def list_folders(s: Session) -> list[WatchFolder]:
    return list(s.scalars(select(WatchFolder).order_by(WatchFolder.path)))


def request_scan(s: Session, f: WatchFolder, *, now: bool = False) -> None:
    """Queue a scan. `now` (a person asked) always queues a new one."""
    if now:
        key = f"watch:{f.id}:now:{uuid7()}"
    else:
        bucket = int(time.time() // (f.interval_minutes * 60))
        key = f"watch:{f.id}:{bucket}"
    enqueue(s, "watch.scan", {"folder_id": str(f.id)}, dedupe_key=key)


def schedule(session_factory: sessionmaker[Session]) -> int:
    """Called on every maintenance tick: queue a scan for each folder that is due."""
    queued = 0
    with session_scope(session_factory) as s:
        for f in s.scalars(select(WatchFolder).where(WatchFolder.enabled.is_(True))):
            due = f.last_scan_at is None or (
                (utcnow() - f.last_scan_at).total_seconds() >= f.interval_minutes * 60 - 30
            )
            if due:
                request_scan(s, f)
                queued += 1
    return queued


@dataclass
class ScanReport:
    new: int = 0
    duplicate: int = 0
    skipped: int = 0
    unchanged: int = 0
    settling: int = 0  # still being written: next scan
    more: bool = False  # the batch was full: a follow-up scan is queued
    error: str | None = None


def _fail(ctx: JobContext, folder_id: uuid.UUID, error: str) -> ScanReport:
    with session_scope(ctx.session_factory) as s:
        f = s.get(WatchFolder, folder_id)
        if f is not None:
            changed = f.last_error != error
            f.last_error, f.last_scan_at = error, utcnow()
            if changed:  # once per new problem, not every five minutes
                audit.record(
                    s,
                    actor=audit.SYSTEM,
                    action="watch.error",
                    entity="watch_folder",
                    entity_id=f.id,
                    after={"error": error},
                )
    log.warning("watch.error", folder=str(folder_id), error=error)
    return ScanReport(error=error)


def scan(ctx: JobContext, folder_id: uuid.UUID) -> ScanReport:
    settings = ctx.settings
    with session_scope(ctx.session_factory) as s:
        f = s.get(WatchFolder, folder_id)
        if f is None or not f.enabled:
            return ScanReport()
        root, recursive = Path(f.path), f.recursive
        collection_id, album_id = f.collection_id, f.album_id
        seen = {
            w.rel_path: (w.size, w.mtime_ns)
            for w in s.scalars(select(WatchFile).where(WatchFile.folder_id == f.id))
        }
    try:
        check_path(settings, str(root))
    except ValueError as e:
        return _fail(ctx, folder_id, str(e))

    ingestor = Ingestor(ctx.session_factory, resources.storage(ctx), settings)
    report = ScanReport()
    settle_before = time.time() - settings.ingest.watch_settle_seconds
    actor = f"watch:{folder_id}"
    try:
        for path in iter_image_files([root], recursive=recursive):
            rel = path.relative_to(root).as_posix()
            try:
                st = path.stat()
            except OSError:
                continue  # gone since it was listed
            if seen.get(rel) == (st.st_size, st.st_mtime_ns):
                report.unchanged += 1
                continue
            if st.st_mtime > settle_before:
                report.settling += 1
                continue
            if report.new + report.duplicate + report.skipped >= settings.ingest.watch_batch:
                report.more = True
                break
            status: str = "skipped"
            asset_id: uuid.UUID | None = None
            reason: str | None = None
            try:
                result = ingestor.ingest_file(
                    path, collection_id=collection_id, album_id=album_id, actor=actor
                )
            except OSError as e:  # unreadable file: note it, try again when it changes
                reason = str(e)
            else:
                status, asset_id, reason = result.status, result.asset_id, result.reason
            setattr(report, status, getattr(report, status) + 1)
            _remember(ctx, folder_id, rel, st.st_size, st.st_mtime_ns, status, asset_id, reason)
    except OSError as e:
        return _fail(ctx, folder_id, f"cannot read the folder: {e.strerror or e}")

    with session_scope(ctx.session_factory) as s:
        f = s.get(WatchFolder, folder_id)
        if f is None:
            return report
        f.last_scan_at, f.last_error = utcnow(), None
        f.imported += report.new
        if report.new:
            audit.record(
                s,
                actor=actor,
                action="watch.scan",
                entity="watch_folder",
                entity_id=f.id,
                after={"new": report.new, "duplicate": report.duplicate, "skipped": report.skipped},
            )
        if report.more:
            request_scan(s, f, now=True)
    return report


def _remember(
    ctx: JobContext,
    folder_id: uuid.UUID,
    rel: str,
    size: int,
    mtime_ns: int,
    status: str,
    asset_id: uuid.UUID | None,
    reason: str | None,
) -> None:
    with session_scope(ctx.session_factory) as s:
        w = s.scalar(
            select(WatchFile).where(WatchFile.folder_id == folder_id, WatchFile.rel_path == rel)
        )
        if w is None:
            w = WatchFile(folder_id=folder_id, rel_path=rel)
            s.add(w)
        w.size, w.mtime_ns, w.status = size, mtime_ns, status
        w.asset_id, w.reason, w.seen_at = asset_id, reason, utcnow()


@handler("watch.scan", queue="io")
def scan_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    r = scan(ctx, uuid.UUID(payload["folder_id"]))
    return {
        "new": r.new,
        "duplicate": r.duplicate,
        "skipped": r.skipped,
        "unchanged": r.unchanged,
        "settling": r.settling,
        "more": r.more,
        "error": r.error,
    }
