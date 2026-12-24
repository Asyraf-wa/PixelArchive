"""Scheduled housekeeping: fixity sweep, trash purge (and expired exports and share-link
pictures), the backup and the event rebuild, enqueued once per day by any worker
that serves the `io` queue (dedupe keys make extra ticks harmless), and watch-folder scans."""

from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import assets as assets_service
from pixelarchive.services import backup, exports, fixity, resources, shares, trash, watch
from pixelarchive.timeutil import utcnow


def schedule(session_factory: sessionmaker[Session], settings: Settings) -> None:
    day = utcnow().strftime("%Y-%m-%d")
    with session_scope(session_factory) as s:
        enqueue(s, "maintenance.fixity", {}, dedupe_key=f"maintenance:fixity:{day}")
        enqueue(s, "maintenance.purge_trash", {}, dedupe_key=f"maintenance:purge:{day}")
        enqueue(s, "events.rebuild", {}, queue="cpu", dedupe_key=f"events:rebuild:{day}")
        backup.schedule(s, settings)
    watch.schedule(session_factory)  # every tick: each folder has its own interval


@handler("maintenance.fixity", queue="io")
def fixity_sweep(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    checked, failed = 0, 0
    newly: list[fixity.Change] = []
    recovered: list[fixity.Change] = []
    store = resources.storage(ctx)
    while True:  # batches, each committed, until nothing is due
        with session_scope(ctx.session_factory) as s:
            report = fixity.check_due(s, store, ctx.settings)
        checked += report.checked
        failed += len(report.failed)
        newly += report.newly_failed
        recovered += report.recovered
        if report.checked < ctx.settings.fixity.batch_size:
            break
    with session_scope(ctx.session_factory) as s:  # one email per sweep, keyed by its job
        mailed = fixity.notify(s, ctx.settings, newly, recovered, key=str(ctx.job_id))
    return {
        "checked": checked,
        "failed": failed,
        "newly_failed": len(newly),
        "recovered": len(recovered),
        "mailed": mailed,
    }


@handler("maintenance.purge_trash", queue="io")
def purge_trash(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with session_scope(ctx.session_factory) as s:
        report = trash.purge_due(s, resources.storage(ctx), ctx.settings)
    with session_scope(ctx.session_factory) as s:
        assets = assets_service.purge_due(s, ctx.settings)
    assets_service.delete_files(resources.storage(ctx), assets.storage_keys)  # after the commit
    with session_scope(ctx.session_factory) as s:
        expired = exports.expire_due(s, ctx.settings)
    with session_scope(ctx.session_factory) as s:
        share_pictures = shares.sweep(s, ctx.settings)  # drawn copies of ended links
    return {
        "share_pictures_swept": share_pictures,
        "exports_expired": expired,
        "purged": report.purged,
        "bytes_freed": report.bytes_freed + assets.bytes_freed,
        "blocked": report.blocked,
        "assets_purged": assets.purged,
    }
