"""Thumbnails and viewing copies after ingest: rebuilt when their size or quality settings
change (ADR 0015).

A rendition's storage key names the settings it was made with (`.access-2048q55.avif`), so
the out-of-date ones are found with a query and a refresh never overwrites bytes a File row
still points at. They are built from the original when it is kept, otherwise from the
archival JPEG XL (libvips reads it; a lossy one is still far above a viewing copy's quality).
"""

import tempfile
import uuid
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import Select, delete, func, or_, select
from sqlalchemy.orm import Session, selectinload

from pixelarchive.config import MediaSettings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, AssetStatus, File, FileRole
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.media.metadata import extract_preview
from pixelarchive.media.probe import RAW_SUFFIXES
from pixelarchive.media.renditions import make_renditions
from pixelarchive.media.tools import MediaError
from pixelarchive.services import audit, resources
from pixelarchive.storage import cas_key, materialize, sha256_file

log = structlog.get_logger(__name__)

ROLES = (FileRole.THUMB_S, FileRole.THUMB_M, FileRole.ACCESS)


def suffix(media: MediaSettings, role: str) -> str:
    """The storage key suffix for `role` made with the current settings."""
    edge, quality = {
        FileRole.THUMB_S: (media.thumb_s, media.thumb_quality),
        FileRole.THUMB_M: (media.thumb_m, media.thumb_quality),
        FileRole.ACCESS: (media.access, media.access_quality),
    }[FileRole(role)]
    return f".{role}-{edge}q{quality}.avif"


def _signature(media: MediaSettings) -> str:
    return "".join(suffix(media, r) for r in ROLES)


def _stale_files(media: MediaSettings) -> Select[Any]:
    return select(File.asset_id).where(
        or_(
            *(
                (File.role == role) & ~File.storage_key.endswith(suffix(media, role))
                for role in ROLES
            )
        )
    )


def stale(s: Session, media: MediaSettings) -> tuple[int, int]:
    """Ready photos whose renditions were made with other settings: (photos, their bytes)."""
    ids = _stale_files(media).where(File.trashed_at.is_(None))
    n = s.scalar(select(func.count()).where(Asset.status == AssetStatus.READY, Asset.id.in_(ids)))
    size = s.scalar(
        select(func.sum(File.bytes)).where(
            File.role.in_(ROLES), File.asset_id.in_(ids), File.trashed_at.is_(None)
        )
    )
    return int(n or 0), int(size or 0)


def refresh(s: Session, media: MediaSettings, *, actor: str) -> int:
    """Queue a rebuild for every ready photo with out-of-date renditions."""
    ids = s.scalars(
        select(Asset.id).where(Asset.status == AssetStatus.READY, Asset.id.in_(_stale_files(media)))
    ).all()
    signature = _signature(media)
    for asset_id in ids:
        enqueue(
            s,
            "asset.renditions",
            {"asset_id": str(asset_id)},
            dedupe_key=f"{asset_id}:renditions:{signature}",
        )
    audit.record(
        s,
        actor=actor,
        action="renditions.refresh",
        entity="renditions",
        after={"photos": len(ids), "access": media.access, "access_quality": media.access_quality},
    )
    return len(ids)


def _source(asset: Asset) -> tuple[str, str, bool] | None:
    """(storage key, file suffix, is raw) of the best file to render from."""
    original = asset.file(FileRole.ORIGINAL)
    if original is not None:
        ext = Path(original.storage_key).suffix
        return original.storage_key, ext, ext.lower() in RAW_SUFFIXES
    archival = asset.file(FileRole.ARCHIVAL)
    if archival is not None:
        return archival.storage_key, ".jxl", False
    return None


@handler("asset.renditions", queue="cpu")
def rebuild(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    asset_id = uuid.UUID(payload["asset_id"])
    media = ctx.settings.media
    store = resources.storage(ctx)
    wanted = {r: suffix(media, r) for r in ROLES}
    with session_scope(ctx.session_factory) as s:
        asset = s.get(Asset, asset_id, options=[selectinload(Asset.files)])
        if asset is None or asset.status != AssetStatus.READY:
            return {"skipped": "not ready"}
        current = {f.role: f for f in asset.files if f.role in ROLES}
        if all(r in current and current[r].storage_key.endswith(w) for r, w in wanted.items()):
            return {"skipped": "renditions are up to date"}
        source = _source(asset)
        if source is None:
            raise PermanentError("no original or archival file to render from")
        sha = asset.sha256_original
        before = sum(f.bytes for f in current.values())

    key, ext, is_raw = source
    ctx.settings.work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="job-", dir=ctx.settings.work_dir) as d:
        work = Path(d)
        try:
            src = materialize(store, key, work, f"source{ext}")
            if is_raw:
                src = extract_preview(media.exiftool, src, work / "preview.jpg")
            rends, _ = make_renditions(
                src,
                work,
                thumb_s=media.thumb_s,
                thumb_m=media.thumb_m,
                access=media.access,
                thumb_quality=media.thumb_quality,
                access_quality=media.access_quality,
            )
        except MediaError as e:
            raise PermanentError(str(e)) from e
        stored = []
        for r in rends:
            rkey = cas_key(sha, wanted[FileRole(r.role)])
            store.put_file(rkey, r.path)
            stored.append((r, rkey, sha256_file(r.path)))

    new_keys = {k for _, k, _ in stored}
    with session_scope(ctx.session_factory) as s:
        old_keys = set(
            s.scalars(
                select(File.storage_key).where(File.asset_id == asset_id, File.role.in_(ROLES))
            )
        )
        s.execute(delete(File).where(File.asset_id == asset_id, File.role.in_(ROLES)))
        for r, rkey, rsha in stored:
            s.add(
                File(
                    asset_id=asset_id,
                    role=r.role,
                    storage_key=rkey,
                    format=r.format,
                    bytes=r.bytes,
                    sha256=rsha,
                    width=r.width,
                    height=r.height,
                )
            )
        after = sum(r.bytes for r, _, _ in stored)
        audit.record(
            s,
            actor="system",
            action="asset.renditions",
            entity="asset",
            entity_id=asset_id,
            before={"bytes": before},
            after={"bytes": after, "access": media.access, "access_quality": media.access_quality},
        )
    # Renditions are derived, not originals: the old bytes go once nothing points at them.
    for old in old_keys - new_keys:
        store.delete(old)
    return {"bytes_before": before, "bytes_after": after}
