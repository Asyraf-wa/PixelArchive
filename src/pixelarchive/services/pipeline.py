"""Per-asset processing jobs: `asset.process` (metadata, renditions, hashes) and
`asset.compress` (safe compression and, if the policy allows, moving the original to trash)."""

import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import delete
from sqlalchemy.orm import Session, selectinload

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Asset,
    AssetMetadata,
    AssetStatus,
    Collection,
    CompressionMode,
    File,
    FileRole,
    OriginalState,
)
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.media import phash as ph
from pixelarchive.media.compress import Exactness, Outcome
from pixelarchive.media.metadata import extract_preview, to_metadata, write_xmp_sidecar
from pixelarchive.media.probe import probe
from pixelarchive.media.renditions import make_renditions
from pixelarchive.media.tools import MediaError
from pixelarchive.services import analysis, audit, renditions, resources, trash, webhooks
from pixelarchive.services.places import place_fields
from pixelarchive.services.search import docs as search_docs
from pixelarchive.storage import cas_key, materialize, sha256_file
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

RENDITION_ROLES = (FileRole.THUMB_S, FileRole.THUMB_M, FileRole.ACCESS)
COMPRESS_VERSION = 1
# Which proof is enough to move an original to trash, per mode.
REMOVABLE = {
    CompressionMode.ARCHIVAL: {Exactness.BYTES, Exactness.PIXELS},
    CompressionMode.BALANCED: {Exactness.BYTES, Exactness.PIXELS, Exactness.VISUAL},
    CompressionMode.AGGRESSIVE: {Exactness.BYTES, Exactness.PIXELS, Exactness.VISUAL},
}


@contextmanager
def _workdir(ctx: JobContext) -> Iterator[Path]:
    ctx.settings.work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ctx.settings.work_dir, prefix="job-") as d:
        yield Path(d)


def _load(s: Session, asset_id: str) -> Asset:
    asset = s.get(Asset, uuid.UUID(asset_id), options=[selectinload(Asset.files)])
    if asset is None:
        raise PermanentError(f"asset {asset_id} not found")
    return asset


def _fail(ctx: JobContext, asset_id: str, error: str) -> None:
    with session_scope(ctx.session_factory) as s:
        asset = _load(s, asset_id)
        asset.status, asset.error = AssetStatus.FAILED, error
        audit.record(
            s,
            actor=audit.SYSTEM,
            action="asset.failed",
            entity="asset",
            entity_id=asset.id,
            after={"error": error},
        )


@handler("asset.process", queue="cpu")
def process_asset(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    asset_id = payload["asset_id"]
    store = resources.storage(ctx)
    media = ctx.settings.media
    with session_scope(ctx.session_factory) as s:
        asset = _load(s, asset_id)
        original = asset.file(FileRole.ORIGINAL)
        if original is None:
            raise PermanentError("asset has no original file")
        key, sha, suffix = (
            original.storage_key,
            asset.sha256_original,
            Path(original.storage_key).suffix,
        )

    try:
        with _workdir(ctx) as work:
            src = materialize(store, key, work, f"original{suffix}")
            info = probe(src, max_pixels=media.max_pixels, max_file_bytes=media.max_file_bytes)
            [tags] = resources.exiftool(ctx).read([src])
            md = to_metadata(tags, default_tz=media.default_timezone)
            display_src = (
                extract_preview(media.exiftool, src, work / "preview.jpg") if info.is_raw else src
            )
            rends, medium = make_renditions(
                display_src,
                work,
                thumb_s=media.thumb_s,
                thumb_m=media.thumb_m,
                access=media.access,
                thumb_quality=media.thumb_quality,
                access_quality=media.access_quality,
            )
            hashes = ph.phash(medium), ph.dhash(medium)
            stored = []
            for r in rends:
                rkey = cas_key(sha, renditions.suffix(media, r.role))
                store.put_file(rkey, r.path)
                stored.append((r, rkey, sha256_file(r.path)))
            places = place_fields(md.gps_lat, md.gps_lon)
            xmp = write_xmp_sidecar(
                resources.exiftool(ctx),
                src,
                work / "sidecar.xmp",
                {
                    "XMP-photoshop:City": places["city"],
                    "XMP-photoshop:State": places["state"],
                    "XMP-photoshop:Country": places["country"],
                    "XMP-iptcCore:CountryCode": places["country_code"],
                },
            )
            xmp_sha = sha256_file(xmp)
            xmp_key = cas_key(xmp_sha, ".xmp")  # keyed by content: it changes with metadata
            store.put_file(xmp_key, xmp)
            xmp_bytes = xmp.stat().st_size
    except MediaError as e:
        _fail(ctx, asset_id, str(e))
        raise PermanentError(str(e)) from e

    with session_scope(ctx.session_factory) as s:
        asset = _load(s, asset_id)
        s.execute(
            delete(File).where(
                File.asset_id == asset.id, File.role.in_([*RENDITION_ROLES, FileRole.XMP])
            )
        )
        s.add(
            File(
                asset_id=asset.id,
                role=FileRole.XMP,
                storage_key=xmp_key,
                format="xmp",
                bytes=xmp_bytes,
                sha256=xmp_sha,
            )
        )
        for r, rkey, rsha in stored:
            s.add(
                File(
                    asset_id=asset.id,
                    role=r.role,
                    storage_key=rkey,
                    format=r.format,
                    bytes=r.bytes,
                    sha256=rsha,
                    width=r.width,
                    height=r.height,
                )
            )
        fields = {
            k: v
            for k, v in asdict(md).items()
            if k not in ("taken_at", "taken_at_source", "orientation")
        }
        fields.update(places)
        meta = s.get(AssetMetadata, asset.id)
        if meta is None:
            s.add(AssetMetadata(asset_id=asset.id, **fields))
        else:
            for k, v in fields.items():
                setattr(meta, k, v)
            meta.extracted_at = utcnow()
        asset.taken_at = md.taken_at or asset.file_modified_at
        asset.taken_at_source = md.taken_at_source or (
            "file_mtime" if asset.file_modified_at else None
        )
        if info.is_raw:
            access = next(r for r, _, _ in stored if r.role == FileRole.ACCESS)
            asset.width, asset.height = access.width, access.height
        asset.phash, asset.dhash = hashes
        asset.status, asset.error, asset.processed_at = AssetStatus.READY, None, utcnow()
        webhooks.emit(s, "asset.ready", {"asset_id": asset.id, "filename": asset.original_filename})
        mode = _mode(s, asset)
        enqueue(
            s,
            "asset.compress",
            {"asset_id": asset_id},
            dedupe_key=f"{asset.id}:compress:{mode}:v{COMPRESS_VERSION}",
        )
        search_docs.enqueue_refresh(s, [asset.id])
        if ctx.settings.analysis.enabled:
            for module in analysis.roots(ctx.settings):  # the rest follow when these finish
                analysis.enqueue_analysis(s, ctx.settings, [asset.id], module=module)
    return {"renditions": len(stored), "taken_at": str(md.taken_at), "phash": hashes[0]}


def _mode(s: Session, asset: Asset) -> CompressionMode:
    if asset.collection_id is None:
        return CompressionMode.ARCHIVAL
    c = s.get(Collection, asset.collection_id)
    return CompressionMode(c.compression_mode) if c else CompressionMode.ARCHIVAL


@handler("asset.compress", queue="cpu")
def compress_asset(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    asset_id = payload["asset_id"]
    store = resources.storage(ctx)
    media = ctx.settings.media
    with session_scope(ctx.session_factory) as s:
        asset = _load(s, asset_id)
        mode = _mode(s, asset)
        collection = s.get(Collection, asset.collection_id) if asset.collection_id else None
        remove = removes_originals(ctx.settings, collection)
        threshold = collection.quality_threshold if collection else None
        max_edge = size_limit(collection)
        original = asset.file(FileRole.ORIGINAL)
        current = asset.file(FileRole.ARCHIVAL)
        made = current.details or {} if current is not None else {}
        if current is not None and made.get("mode") == mode and made.get("max_edge") == max_edge:
            # Compressed before; the policy may have changed since ("Apply to photos already
            # here"): an original kept then can go to trash now if the proof allows it.
            if remove and original is not None and current.exactness in REMOVABLE[mode]:
                _trash_original(ctx, s, asset, original, current.exactness or "")
                return {"skipped": "already compressed in this mode", "original": "trashed"}
            return {"skipped": "already compressed in this mode"}
        if original is None:
            # The mode changed after the original was removed: bring it back first (from
            # trash, or rebuilt byte for byte), so the archival copy it is replaced with
            # never becomes the only copy without the trash period (ADR 0015).
            try:
                trash.restore(s, store, ctx.settings, asset.id, actor="system")
            except (ValueError, MediaError):
                return {"skipped": "original not available (purged, cannot be rebuilt exactly)"}
            s.flush()
            s.refresh(asset)
            original = asset.file(FileRole.ORIGINAL)
            if original is None:
                return {"skipped": "original not available"}
        key, suffix = original.storage_key, Path(original.storage_key).suffix

    with _workdir(ctx) as work:
        try:
            src = materialize(store, key, work, f"original{suffix}")
            info = probe(src, max_pixels=media.max_pixels, max_file_bytes=media.max_file_bytes)
        except MediaError as e:
            raise PermanentError(str(e)) from e
        result = resources.compressor(ctx).compress(
            src, info, mode, work, threshold=threshold, max_edge=max_edge
        )
        out_key = out_sha = None
        if result.outcome is Outcome.COMPRESSED and result.output is not None:
            out_sha = sha256_file(result.output)
            out_key = cas_key(out_sha, ".jxl")
            store.put_file(out_key, result.output)

    details = result.details()
    with session_scope(ctx.session_factory) as s:
        asset = _load(s, asset_id)
        original = asset.file(FileRole.ORIGINAL)
        if out_key is not None and out_sha is not None and result.bytes_out is not None:
            for old in [f for f in asset.files if f.role == FileRole.ARCHIVAL]:
                s.delete(old)  # a previous mode's file; its bytes are left for the next purge
            s.add(
                File(
                    asset_id=asset.id,
                    role=FileRole.ARCHIVAL,
                    storage_key=out_key,
                    format="jxl",
                    bytes=result.bytes_out,
                    sha256=out_sha,
                    width=result.width or asset.width,
                    height=result.height or asset.height,
                    exactness=result.exactness,
                    quality_score=result.quality_score,
                    details=details,
                )
            )
        elif original is not None:
            original.details = {**(original.details or {}), "compression": details}
        audit.record(
            s,
            actor=audit.SYSTEM,
            action="asset.compress",
            entity="asset",
            entity_id=asset.id,
            after=details,
        )
        if result.outcome is Outcome.REJECTED:
            log.warning("compress.rejected", asset_id=asset_id, reason=result.reason)

        if (
            remove
            and original is not None
            and result.outcome is Outcome.COMPRESSED
            and result.exactness in REMOVABLE[mode]
        ):
            _trash_original(ctx, s, asset, original, result.exactness)
    return details


def size_limit(collection: Collection | None) -> int | None:
    """The longest side photos are shrunk to: the collection's limit, in lossy modes only."""
    if collection is None or not collection.max_edge:
        return None
    if CompressionMode(collection.compression_mode) is CompressionMode.ARCHIVAL:
        return None
    return collection.max_edge


def removes_originals(settings: Settings, collection: Collection | None) -> bool:
    """Whether originals go to trash once a verified archival file exists: the collection's
    choice, or the library default for photos in no collection."""
    if collection is None:
        return settings.compression.remove_originals
    return collection.remove_originals


def _trash_original(
    ctx: JobContext, s: Session, asset: Asset, original: File, exactness: str
) -> None:
    """Move the original to trash (purged after `trash_days`; restorable until then)."""
    original.trashed_at = utcnow()
    asset.original_state = OriginalState.TRASH
    audit.record(
        s,
        actor=audit.SYSTEM,
        action="original.trash",
        entity="asset",
        entity_id=asset.id,
        after={
            "storage_key": original.storage_key,
            "exactness": exactness,
            "purge_after_days": ctx.settings.compression.trash_days,
        },
    )
