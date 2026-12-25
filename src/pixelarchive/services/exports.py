"""Exports: chosen photos plus their metadata in one zip, for other archives and tools.

Layout (with `bagit`, everything below sits under `data/` and the BagIt tag files are added):

    photos/<file>           the original, a JPEG or WebP, or the access copy; names unique
    photos/<file>.xmp       XMP sidecar: Dublin Core, places, captions and tags
    manifest.csv            one row per photo: identifiers, checksums, descriptive metadata
    dublin_core.xml         the same records as simple Dublin Core

Photos holding an ID number (read by OCR) go out as a JPEG copy with those lines blacked out,
unless the export asks for them as they are; faces can be pixelated too (ADR 0013). Such a
copy has no metadata and the manifest's `redacted` column says what was hidden.

"jpeg" and "webp" convert each photo at full size with its metadata, for programs that cannot
open JPEG XL. RAW files and animations, which cannot be converted, go out as stored.

Exports are copies: nothing in the library changes. The zip is written to a temporary name
and renamed when complete, so a crash never leaves a half file behind as "ready". Built by
the `export.build` job (idempotent: a ready export is not built again).
"""

import csv
import hashlib
import io
import re
import shutil
import tempfile
import uuid
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from xml.sax.saxutils import escape, quoteattr

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pixelarchive import __version__
from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, AssetStatus, Export, File, FileRole, User
from pixelarchive.i18n import N_
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.media import redact
from pixelarchive.media.convert import FORMATS, Converted
from pixelarchive.media.tools import MediaError
from pixelarchive.services import annotations, audit, convert, resources, sensitive, trash, webhooks
from pixelarchive.services.csvutil import cell
from pixelarchive.storage.base import Storage, materialize, sha256_file
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

MAX_ASSETS = 10_000
KEEP_DAYS = 7
FILE_CHOICES = ("original", "jpeg", "webp", "access")
CHUNK = 1024 * 1024
MANIFEST_COLUMNS = (
    "id",
    "path",
    "original_filename",
    "sha256",
    "bytes",
    "format",
    "width",
    "height",
    "taken_at",
    "title",
    "description",
    "subjects",
    "creator",
    "rights",
    "city",
    "state",
    "country",
    "latitude",
    "longitude",
    "camera",
    "redacted",
)
REDACTED = {"id": "ID numbers", "card": "whole photo (ID or bank card)", "face": "faces"}


def export_dir(settings: Settings) -> Path:
    return (settings.library_path / "exports").resolve()


def zip_path(settings: Settings, export_id: uuid.UUID) -> Path:
    return export_dir(settings) / f"{export_id}.zip"


def _clean_name(name: str) -> str:
    name = " ".join(name.split())[:200]
    if not name:
        raise ValueError(N_("Give the export a name."))
    return name


def create_export(
    s: Session,
    asset_ids: Iterable[uuid.UUID],
    *,
    name: str,
    files: str = "original",
    xmp: bool = True,
    bagit: bool = True,
    hide_ids: bool = True,
    blur_faces: bool = False,
    actor: str,
    user: User | None = None,
) -> Export:
    """Queue an export of these library photos (trashed ones are left out)."""
    if files not in FILE_CHOICES:
        raise ValueError(N_("Choose originals, JPEG, WebP or access copies."))
    wanted = list(dict.fromkeys(asset_ids))
    if not wanted:
        raise ValueError(N_("Choose at least one photo."))
    if len(wanted) > MAX_ASSETS:
        raise ValueError(N_("An export can hold at most 10,000 photos."))
    ready = set(
        s.scalars(select(Asset.id).where(Asset.id.in_(wanted), Asset.status == AssetStatus.READY))
    )
    ids = [i for i in wanted if i in ready]
    if not ids:
        raise ValueError(N_("None of those photos are in the library."))
    export = Export(
        name=_clean_name(name),
        asset_ids=[str(i) for i in ids],
        options={
            "files": files,
            "xmp": xmp,
            "bagit": bagit,
            "hide_ids": hide_ids,
            "blur_faces": blur_faces,
        },
        created_by=user.id if user else None,
        actor=actor,
        count=len(ids),
    )
    s.add(export)
    s.flush()
    enqueue(s, "export.build", {"export_id": str(export.id)}, dedupe_key=f"export:{export.id}")
    audit.record(
        s,
        actor=actor,
        action="export.create",
        entity="export",
        entity_id=export.id,
        after={"name": export.name, "count": len(ids), **export.options},
    )
    return export


def list_exports(s: Session, user: User | None = None) -> list[Export]:
    """Newest first: one person's exports, or all (None)."""
    q = select(Export).order_by(Export.created_at.desc()).limit(200)
    if user is not None:
        q = q.where(Export.created_by == user.id)
    return list(s.scalars(q))


def delete_export(s: Session, settings: Settings, export: Export, *, actor: str) -> None:
    zip_path(settings, export.id).unlink(missing_ok=True)
    audit.record(
        s,
        actor=actor,
        action="export.delete",
        entity="export",
        entity_id=export.id,
        before={"name": export.name, "status": export.status},
    )
    s.delete(export)


def expire_due(s: Session, settings: Settings, now: datetime | None = None) -> int:
    """Remove the zips of exports past their expiry (the row stays, marked expired)."""
    now = now or utcnow()
    due = s.scalars(select(Export).where(Export.status == "ready", Export.expires_at <= now)).all()
    for e in due:
        zip_path(settings, e.id).unlink(missing_ok=True)
        e.status = "expired"
        audit.record(s, actor=audit.SYSTEM, action="export.expire", entity="export", entity_id=e.id)
    return len(due)


# ---------- records ----------


@dataclass
class Record:
    """What we say about one photo in the export."""

    asset: Asset
    path: str  # inside the payload
    sha256: str
    bytes: int
    format: str
    title: str = ""
    description: str = ""
    subjects: list[str] = field(default_factory=list)
    creator: str = ""
    rights: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    lat: float | None = None
    lon: float | None = None
    camera: str = ""
    redacted: list[str] = field(default_factory=list)  # what was hidden: "id", "face"

    @property
    def date(self) -> str:
        return self.asset.taken_at.isoformat() if self.asset.taken_at else ""


def _record(s: Session, a: Asset, path: str, f: Any) -> Record:
    m = a.meta
    notes = annotations.for_asset(s, a.id, "en")
    # A person's caption first (either kind), then the detailed AI caption, then the short.
    shown = [notes.captions[k] for k in ("detailed", "short") if k in notes.captions]
    caption = next((c for c in shown if c.source == "human"), shown[0] if shown else None)
    subjects = list(dict.fromkeys([*(m.keywords if m else []), *(t.name for t in notes.tags)]))
    camera = " ".join(
        x for x in ((m.camera_make or "") if m else "", (m.camera_model or "") if m else "") if x
    )
    return Record(
        asset=a,
        path=path,
        sha256=f.sha256,
        bytes=f.bytes,
        format=f.format,
        title=(m.title or "") if m else "",
        description=(m.description or "")
        if m and m.description
        else (caption.text if caption else ""),
        subjects=subjects,
        creator=(m.artist or "") if m else "",
        rights=(m.copyright or "") if m else "",
        city=(m.city or "") if m else "",
        state=(m.state or "") if m else "",
        country=(m.country or "") if m else "",
        lat=m.gps_lat if m else None,
        lon=m.gps_lon if m else None,
        camera=camera,
    )


def _gps(value: float, pos: str, neg: str) -> str:
    """XMP GPS form: degrees,minutes.fraction plus the hemisphere ("3,8.5000N")."""
    ref = pos if value >= 0 else neg
    v = abs(value)
    deg = int(v)
    return f"{deg},{(v - deg) * 60:.4f}{ref}"


def xmp_for(r: Record) -> bytes:
    """An XMP sidecar other tools (Lightroom, digiKam, Tropy) read: Dublin Core + places."""

    def alt(tag: str, text: str) -> str:
        if not text:
            return ""
        return (
            f'   <{tag}><rdf:Alt><rdf:li xml:lang="x-default">{escape(text)}</rdf:li>'
            f"</rdf:Alt></{tag}>\n"
        )

    def simple(tag: str, text: str) -> str:
        return f"   <{tag}>{escape(text)}</{tag}>\n" if text else ""

    bag = "".join(f"<rdf:li>{escape(x)}</rdf:li>" for x in r.subjects)
    parts = [
        alt("dc:title", r.title),
        alt("dc:description", r.description),
        alt("dc:rights", r.rights),
        f"   <dc:creator><rdf:Seq><rdf:li>{escape(r.creator)}</rdf:li></rdf:Seq></dc:creator>\n"
        if r.creator
        else "",
        f"   <dc:subject><rdf:Bag>{bag}</rdf:Bag></dc:subject>\n" if r.subjects else "",
        simple("dc:identifier", f"urn:uuid:{r.asset.id}"),
        simple("dc:format", r.format),
        simple("photoshop:DateCreated", r.date),
        simple("photoshop:City", r.city),
        simple("photoshop:State", r.state),
        simple("photoshop:Country", r.country),
    ]
    if r.lat is not None and r.lon is not None:
        parts.append(simple("exif:GPSLatitude", _gps(r.lat, "N", "S")))
        parts.append(simple("exif:GPSLongitude", _gps(r.lon, "E", "W")))
    body = "".join(parts)
    doc = (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk={quoteattr("PixelArchive " + __version__)}>\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about=""\n'
        '    xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
        '    xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"\n'
        '    xmlns:exif="http://ns.adobe.com/exif/1.0/">\n'
        f"{body}"
        "  </rdf:Description>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
        '<?xpacket end="w"?>\n'
    )
    return doc.encode()


def manifest_csv(records: list[Record]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(MANIFEST_COLUMNS)
    for r in records:
        a = r.asset
        row = (
            a.id,
            r.path,
            a.original_filename,
            r.sha256,
            r.bytes,
            r.format,
            a.width or "",
            a.height or "",
            r.date,
            r.title,
            r.description,
            "; ".join(r.subjects),
            r.creator,
            r.rights,
            r.city,
            r.state,
            r.country,
            "" if r.lat is None else f"{r.lat:.6f}",
            "" if r.lon is None else f"{r.lon:.6f}",
            r.camera,
            "; ".join(REDACTED[k] for k in r.redacted),
        )
        w.writerow([cell(v) for v in row])
    return buf.getvalue().encode("utf-8-sig")  # BOM: spreadsheets then read UTF-8 correctly


def dublin_core_xml(records: list[Record]) -> bytes:
    def el(tag: str, text: str) -> str:
        return f"    <dc:{tag}>{escape(text)}</dc:{tag}>\n" if text else ""

    out = [
        '<?xml version="1.0" encoding="UTF-8"?>\n',
        '<records xmlns:dc="http://purl.org/dc/elements/1.1/">\n',
    ]
    for r in records:
        place = ", ".join(x for x in (r.city, r.state, r.country) if x)
        out.append("  <record>\n")
        out.append(el("identifier", f"urn:uuid:{r.asset.id}"))
        out.append(el("identifier", r.path))
        out.append(el("title", r.title or r.asset.original_filename))
        out.append(el("description", r.description))
        out.extend(el("subject", x) for x in r.subjects)
        out.append(el("creator", r.creator))
        out.append(el("rights", r.rights))
        out.append(el("date", r.date))
        out.append(el("format", r.format))
        out.append(el("type", "StillImage"))
        out.append(el("coverage", place))
        out.append("  </record>\n")
    out.append("</records>\n")
    return "".join(out).encode()


_UNSAFE = re.compile(r"[^\w.\- ()]+", re.UNICODE)


def safe_name(name: str) -> str:
    """Without characters some systems do not allow in file names."""
    return _UNSAFE.sub("_", name).strip(" .") or "photo"


def _unique(name: str, taken: set[str]) -> str:
    """A safe file name not used yet in this export ("a.jpg", "a-2.jpg", …)."""
    name = safe_name(name)
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    candidate, n = name, 1
    while candidate.lower() in taken:
        n += 1
        candidate = f"{stem}-{n}.{ext}" if ext else f"{stem}-{n}"
    taken.add(candidate.lower())
    return candidate


# ---------- building ----------


class _Hashing:
    """Writes into a zip member while hashing what went in (for the BagIt manifest)."""

    def __init__(self, z: zipfile.ZipFile, arcname: str, *, deflate: bool = False) -> None:
        self.out = z.open(zip_info(arcname, deflate=deflate), "w", force_zip64=True)
        self.sha = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> None:
        self.out.write(data)
        self.sha.update(data)
        self.size += len(data)

    def close(self) -> tuple[str, int]:
        self.out.close()
        return self.sha.hexdigest(), self.size


def zip_info(arcname: str, *, deflate: bool) -> zipfile.ZipInfo:
    t = utcnow()
    info = zipfile.ZipInfo(arcname, date_time=(t.year, t.month, t.day, t.hour, t.minute, t.second))
    # Photos are already compressed, so they are stored; text is deflated.
    info.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
    return info


def _put(z: zipfile.ZipFile, arcname: str, data: bytes, *, deflate: bool = True) -> tuple[str, int]:
    w = _Hashing(z, arcname, deflate=deflate)
    w.write(data)
    return w.close()


def _copy(z: zipfile.ZipFile, arcname: str, src: BinaryIO) -> tuple[str, int]:
    w = _Hashing(z, arcname)
    try:
        while chunk := src.read(CHUNK):
            w.write(chunk)
    finally:
        src.close()
    return w.close()


def _redacted(store: Storage, f: File, hide: list[redact.Region]) -> bytes:
    """A JPEG of the photo with `hide` covered. The source is checked against its record
    first, like a plain copy."""
    with tempfile.TemporaryDirectory(prefix="pa-redact-") as tmp:
        src = materialize(store, f.storage_key, Path(tmp), "source")
        if sha256_file(src) != f.sha256:
            raise PermanentError(f"checksum mismatch: {f.asset_id} {f.role}")
        try:
            return redact.redacted_jpeg(src, hide)
        except MediaError as e:
            raise PermanentError(f"cannot hide sensitive parts of {f.asset_id}: {e}") from e


def _rebuilt(
    ctx: JobContext, store: Storage, a: Asset, z: zipfile.ZipFile, arcname: str
) -> tuple[str, int]:
    """The original rebuilt from the archival JPEG XL, written into the zip and checked."""
    with tempfile.TemporaryDirectory(prefix="pa-export-") as tmp:
        try:
            path = trash.rebuild_into(store, ctx.settings, a, Path(tmp))
        except (ValueError, MediaError) as e:
            raise PermanentError(f"cannot rebuild the original of {a.id}: {e}") from e
        return _copy(z, arcname, path.open("rb"))


def _converted(ctx: JobContext, store: Storage, a: Asset, fmt: str) -> Converted | None:
    """None: this photo cannot be converted, so it goes out as it is stored."""
    try:
        return convert.as_format(store, ctx.settings, a, fmt)
    except MediaError as e:
        log.info("export.not_converted", asset_id=str(a.id), format=fmt, reason=str(e))
        return None


def _batches(ids: list[str], size: int = 200) -> Iterator[list[uuid.UUID]]:
    for i in range(0, len(ids), size):
        yield [uuid.UUID(x) for x in ids[i : i + size]]


def build(ctx: JobContext, export_id: uuid.UUID) -> dict[str, Any]:
    settings = ctx.settings
    with session_scope(ctx.session_factory) as s:
        e = s.get(Export, export_id)
        if e is None or e.status != "queued":
            return {"skipped": True}  # built already (job ran twice) or deleted
        ids, opts, name = list(e.asset_ids), dict(e.options), e.name
    root = Path(_UNSAFE.sub("_", name).strip(" .") or "export")
    payload = Path("data") if opts.get("bagit", True) else Path()
    out = zip_path(settings, export_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_suffix(".zip.part")
    records: list[Record] = []

    try:
        _write(ctx, part, root, payload, ids, opts, name, records)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    shutil.move(part, out)
    total = out.stat().st_size
    with session_scope(ctx.session_factory) as s:
        e = s.get(Export, export_id)
        if e is None:  # deleted while building
            out.unlink(missing_ok=True)
            return {"skipped": True}
        e.status, e.finished_at = "ready", utcnow()
        e.expires_at = e.finished_at + timedelta(days=KEEP_DAYS)
        e.count, e.bytes, e.error = len(records), total, None
        webhooks.emit(
            s,
            "export.ready",
            {"export_id": e.id, "name": e.name, "count": e.count, "bytes": total},
        )
    log.info("export.ready", export_id=str(export_id), photos=len(records), bytes=total)
    return {"photos": len(records), "bytes": total}


def _write(
    ctx: JobContext,
    part: Path,
    root: Path,
    payload: Path,
    ids: list[str],
    opts: dict[str, Any],
    name: str,
    records: list[Record],
) -> None:
    store = resources.storage(ctx)
    sums: list[tuple[str, str]] = []  # (sha256, path within the bag) for payload files
    payload_bytes = 0
    taken: set[str] = set()
    with zipfile.ZipFile(part, "w", allowZip64=True) as z:
        for batch in _batches(ids):
            with ctx.session_factory() as s:
                assets = s.scalars(
                    select(Asset)
                    .where(Asset.id.in_(batch), Asset.status == AssetStatus.READY)
                    .options(selectinload(Asset.files), selectinload(Asset.meta))
                ).all()
                for a in sorted(assets, key=lambda x: (x.taken_at or x.created_at, x.id)):
                    f = None
                    if opts.get("files") == "access":
                        f = a.file(FileRole.ACCESS)
                    # After safe compression the original may be gone. When the archival JPEG
                    # XL rebuilds it byte for byte, the rebuilt JPEG goes out (other tools
                    # read JPEG); otherwise the archival file stands in.
                    rebuild = f is None and trash.rebuildable(a) is not None
                    f = f or a.file(FileRole.ORIGINAL) or a.file(FileRole.ARCHIVAL)
                    if f is None:
                        continue
                    hide = sensitive.regions(
                        s,
                        a.id,
                        ids=bool(opts.get("hide_ids")),
                        faces=bool(opts.get("blur_faces")),
                    )
                    fname = a.original_filename
                    made = None
                    if not hide and opts.get("files") in FORMATS:
                        made = _converted(ctx, store, a, opts["files"])
                    if made is not None:
                        if a.format != made.format:  # else the original's own name fits
                            fname = f"{fname.rsplit('.', 1)[0]}.{made.extension}"
                    elif hide:
                        fname = fname.rsplit(".", 1)[0] + ".jpg"
                    elif rebuild:
                        pass  # the original's own name and bytes
                    elif f.role != FileRole.ORIGINAL:
                        fname = fname.rsplit(".", 1)[0] + "." + f.storage_key.rsplit(".", 1)[-1]
                    rel = (payload / "photos" / _unique(fname, taken)).as_posix()
                    if made is not None:
                        digest, size = _put(z, f"{root}/{rel}", made.data, deflate=False)
                    elif hide:
                        data = _redacted(store, f, hide)
                        digest, size = _put(z, f"{root}/{rel}", data, deflate=False)
                    elif rebuild:
                        digest, size = _rebuilt(ctx, store, a, z, f"{root}/{rel}")
                    else:
                        digest, size = _copy(z, f"{root}/{rel}", store.open(f.storage_key))
                        if digest != f.sha256:  # never ship a file that no longer matches
                            raise PermanentError(f"checksum mismatch: {a.id} {f.role}")
                    sums.append((digest, rel))
                    payload_bytes += size
                    rec = _record(s, a, rel, f)
                    if made is not None:
                        rec.sha256, rec.bytes, rec.format = digest, size, made.format
                    elif rebuild and not hide:
                        rec.sha256, rec.bytes, rec.format = digest, size, a.format or "jpeg"
                    if hide:
                        rec.sha256, rec.bytes, rec.format = digest, size, "jpeg"
                        rec.redacted = sorted({r.kind for r in hide}, key=list(REDACTED).index)
                    records.append(rec)
                    if opts.get("xmp", True):
                        side = f"{rel}.xmp"
                        digest, size = _put(z, f"{root}/{side}", xmp_for(rec))
                        sums.append((digest, side))
                        payload_bytes += size
        for fname, data in (
            ("manifest.csv", manifest_csv(records)),
            ("dublin_core.xml", dublin_core_xml(records)),
        ):
            rel = (payload / fname).as_posix()
            digest, size = _put(z, f"{root}/{rel}", data)
            sums.append((digest, rel))
            payload_bytes += size
        if opts.get("bagit", True):
            _bag_tags(z, root, name, sums, payload_bytes)


def _bag_tags(
    z: zipfile.ZipFile, root: Path, name: str, sums: list[tuple[str, str]], payload_bytes: int
) -> None:
    """BagIt 1.0 (RFC 8493) tag files, so receivers can check every byte arrived."""
    tags: list[tuple[str, bytes]] = [
        ("bagit.txt", b"BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n"),
        (
            "bag-info.txt",
            (
                f"Bag-Software-Agent: PixelArchive {__version__}\n"
                f"Bagging-Date: {utcnow().date().isoformat()}\n"
                f"External-Description: {name}\n"
                f"Payload-Oxum: {payload_bytes}.{len(sums)}\n"
            ).encode(),
        ),
        ("manifest-sha256.txt", "".join(f"{d}  {p}\n" for d, p in sums).encode()),
    ]
    tag_sums = []
    for fname, data in tags:
        z.writestr(zip_info(f"{root}/{fname}", deflate=True), data)
        tag_sums.append((hashlib.sha256(data).hexdigest(), fname))
    manifest = "".join(f"{d}  {p}\n" for d, p in tag_sums).encode()
    z.writestr(zip_info(f"{root}/tagmanifest-sha256.txt", deflate=True), manifest)


@handler("export.build", queue="io")
def build_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    export_id = uuid.UUID(payload["export_id"])
    try:
        return build(ctx, export_id)
    except Exception as e:
        last = isinstance(e, PermanentError) or ctx.attempt >= 5
        if last:
            with session_scope(ctx.session_factory) as s:
                ex = s.get(Export, export_id)
                if ex is not None:
                    ex.status, ex.error = "failed", f"{type(e).__name__}: {e}"[:2000]
        raise
