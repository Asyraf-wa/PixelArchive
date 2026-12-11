"""Archive totals for the CLI `status` command, the storage page and the sidebar meter."""

import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pixelarchive.db.models import Asset, Collection, File, FileRole, Job


@dataclass
class CollectionUsage:
    id: uuid.UUID | None  # None: photos in no collection
    name: str
    slug: str | None
    mode: str
    remove_originals: bool
    assets: int
    original_bytes: int
    stored_bytes: int  # what this collection costs now (archival + kept originals + renditions)
    lossless_saving: int = 0  # removing originals the archival copy rebuilds exactly would free


# What each mode keeps of a typical phone or camera JPEG, measured on real photos
# (ADR 0015): lossless JPEG XL about 85%, balanced 56-61%, aggressive 29-36%.
SIZE_RATIO = {"archival": 0.85, "balanced": 0.58, "aggressive": 0.33}
LOSSLESS = ("bytes", "pixels")


@dataclass(frozen=True)
class Projection:
    mode: str
    remove_originals: bool
    bytes: int  # estimated storage once the trash is purged
    current: bool
    estimated: bool  # False: measured from the files stored now


@dataclass
class ArchiveStats:
    assets_by_status: dict[str, int] = field(default_factory=dict)
    originals_ingested_bytes: int = 0
    compressed_originals_bytes: int = 0  # originals that now have an archival file
    archival_bytes: int = 0
    kept_original_bytes: int = 0
    trash_files: int = 0
    trash_bytes: int = 0
    renditions: dict[str, tuple[int, int]] = field(default_factory=dict)  # role → (files, bytes)
    jobs_by_status: dict[str, int] = field(default_factory=dict)
    fixity_failures: int = 0
    collections: list[CollectionUsage] = field(default_factory=list)

    @property
    def assets(self) -> int:
        return sum(self.assets_by_status.values())

    @property
    def saved_bytes(self) -> int:
        return self.compressed_originals_bytes - self.archival_bytes

    @property
    def saved_percent(self) -> float:
        if not self.compressed_originals_bytes:
            return 0.0
        return 100 * self.saved_bytes / self.compressed_originals_bytes

    @property
    def stored_bytes(self) -> int:
        """Bytes on disk now, trash included."""
        return (
            self.archival_bytes
            + self.kept_original_bytes
            + self.trash_bytes
            + sum(b for _, b in self.renditions.values())
        )


def archive_stats(
    s: Session, *, with_collections: bool = False, remove_default: bool = True
) -> ArchiveStats:
    st = ArchiveStats()
    st.assets_by_status = dict(
        s.execute(select(Asset.status, func.count()).group_by(Asset.status)).all()
    )
    by_role = {
        r: (n, int(b or 0))
        for r, n, b in s.execute(
            select(File.role, func.count(), func.sum(File.bytes))
            .where(File.trashed_at.is_(None))
            .group_by(File.role)
        )
    }
    st.archival_bytes = by_role.get(FileRole.ARCHIVAL, (0, 0))[1]
    st.kept_original_bytes = by_role.get(FileRole.ORIGINAL, (0, 0))[1]
    st.renditions = {
        r: by_role.get(r, (0, 0)) for r in (FileRole.THUMB_S, FileRole.THUMB_M, FileRole.ACCESS)
    }
    trash = s.execute(
        select(func.count(), func.sum(File.bytes)).where(File.trashed_at.is_not(None))
    ).one()
    st.trash_files, st.trash_bytes = int(trash[0]), int(trash[1] or 0)
    st.originals_ingested_bytes = int(s.scalar(select(func.sum(Asset.bytes_original))) or 0)
    st.compressed_originals_bytes = int(
        s.scalar(
            select(func.sum(Asset.bytes_original)).where(
                Asset.id.in_(
                    select(File.asset_id).where(
                        File.role == FileRole.ARCHIVAL, File.trashed_at.is_(None)
                    )
                )
            )
        )
        or 0
    )
    st.jobs_by_status = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    st.fixity_failures = int(
        s.scalar(select(func.count()).where(File.fixity_failed_at.is_not(None))) or 0
    )
    if with_collections:
        st.collections = collection_usage(s, remove_default)
    return st


def collection_usage(s: Session, remove_default: bool = True) -> list[CollectionUsage]:
    rows = s.execute(
        select(Asset.collection_id, func.count(), func.sum(Asset.bytes_original)).group_by(
            Asset.collection_id
        )
    ).all()
    stored = dict(
        s.execute(
            select(Asset.collection_id, func.sum(File.bytes))
            .join(File, File.asset_id == Asset.id)
            .group_by(Asset.collection_id)
        ).all()
    )
    names = {c.id: c for c in s.scalars(select(Collection))}
    # Empty collections too: a new one must show up to have its policy set.
    counted: list[tuple[uuid.UUID | None, int, int]] = [(r[0], r[1], r[2]) for r in rows]
    seen = {r[0] for r in counted}
    counted += [(cid, 0, 0) for cid in names if cid not in seen]
    out = []
    for cid, n, orig in counted:
        c = names.get(cid) if cid else None
        out.append(
            CollectionUsage(
                id=c.id if c else None,
                name=c.name if c else "",
                slug=c.slug if c else None,
                mode=c.compression_mode if c else "archival",
                remove_originals=c.remove_originals if c else remove_default,
                assets=n,
                original_bytes=int(orig or 0),
                stored_bytes=int(stored.get(cid) or 0),
                lossless_saving=_lossless_saving(s, cid),
            )
        )
    return sorted(out, key=lambda u: -u.original_bytes)


@dataclass
class _Parts:
    compressible: int = 0  # originals of photos with an archival copy
    lossless_archival: int = 0
    lossless_originals: int = 0  # originals of photos whose archival copy is lossless
    lossy_archival: int = 0
    kept_originals: int = 0  # of photos with an archival copy
    uncompressed: int = 0  # originals with no archival copy (kept whatever the policy)
    renditions: int = 0  # thumbnails, viewing copies, sidecars


def _parts(s: Session, collection_id: uuid.UUID | None) -> _Parts:
    in_collection = (
        Asset.collection_id.is_(None)
        if collection_id is None
        else Asset.collection_id == collection_id
    )
    live = File.trashed_at.is_(None)
    p = _Parts()
    archived = select(File.asset_id).where(File.role == FileRole.ARCHIVAL, live)
    for exactness, n_orig, n_arch in s.execute(
        select(File.exactness, func.sum(Asset.bytes_original), func.sum(File.bytes))
        .join(Asset, Asset.id == File.asset_id)
        .where(in_collection, File.role == FileRole.ARCHIVAL, live)
        .group_by(File.exactness)
    ):
        p.compressible += int(n_orig or 0)
        if exactness in LOSSLESS:
            p.lossless_archival += int(n_arch or 0)
            p.lossless_originals += int(n_orig or 0)
        else:
            p.lossy_archival += int(n_arch or 0)
    for role, compressed, n in s.execute(
        select(File.role, Asset.id.in_(archived), func.sum(File.bytes))
        .join(Asset, Asset.id == File.asset_id)
        .where(in_collection, live, File.role != FileRole.ARCHIVAL)
        .group_by(File.role, Asset.id.in_(archived))
    ):
        if role != FileRole.ORIGINAL:
            p.renditions += int(n or 0)
        elif compressed:
            p.kept_originals += int(n or 0)
        else:
            p.uncompressed += int(n or 0)
    return p


def _lossless_saving(s: Session, collection_id: uuid.UUID | None) -> int:
    """Bytes of kept originals whose archival copy rebuilds them exactly: removing them
    loses nothing."""
    in_collection = (
        Asset.collection_id.is_(None)
        if collection_id is None
        else Asset.collection_id == collection_id
    )
    exact = select(File.asset_id).where(
        File.role == FileRole.ARCHIVAL, File.trashed_at.is_(None), File.exactness.in_(LOSSLESS)
    )
    return int(
        s.scalar(
            select(func.sum(File.bytes))
            .join(Asset, Asset.id == File.asset_id)
            .where(
                in_collection,
                File.role == FileRole.ORIGINAL,
                File.trashed_at.is_(None),
                File.asset_id.in_(exact),
            )
        )
        or 0
    )


def projections(
    s: Session, collection_id: uuid.UUID | None, *, mode: str, remove_originals: bool
) -> list[Projection]:
    """Storage for this collection under each policy, once the trash is purged. The current
    policy is measured from the files stored now; the others are estimates from SIZE_RATIO,
    except lossless archival, which is measured where photos already have it."""
    p = _parts(s, collection_id)
    base = p.uncompressed + p.renditions
    out = []
    for option_mode, option_remove in (
        ("archival", False),
        ("archival", True),
        ("balanced", True),
        ("aggressive", True),
    ):
        current = option_mode == mode and option_remove == remove_originals
        kept = p.compressible if not option_remove else 0
        estimated = False
        if current:
            total = base + p.lossless_archival + p.lossy_archival + p.kept_originals
        elif option_mode == mode:  # same archival copies, other choice for originals
            total = base + p.lossless_archival + p.lossy_archival + kept
        elif option_mode == "archival":
            lossy_originals = p.compressible - p.lossless_originals
            archival = p.lossless_archival + int(lossy_originals * SIZE_RATIO["archival"])
            total, estimated = base + archival + kept, lossy_originals > 0
        else:
            # Scale from the lossless copy where it exists: scans and PNGs shrink far more
            # than JPEGs, and their lossless size already shows it.
            ratio = SIZE_RATIO[option_mode]
            lossy_originals = p.compressible - p.lossless_originals
            lossy = p.lossless_archival * ratio / SIZE_RATIO["archival"] + lossy_originals * ratio
            total, estimated = base + int(lossy), True
        out.append(Projection(option_mode, option_remove, total, current, estimated))
    return out


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"  # pragma: no cover
