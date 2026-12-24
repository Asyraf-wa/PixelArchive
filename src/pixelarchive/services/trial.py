"""Try a compression policy on a few photos before applying it (ADR 0018).

The real compressor runs on the original (kept, or rebuilt byte for byte from the archival
JPEG XL), so the size, quality score and pass or fail are what applying the policy would
give. Nothing is stored in the archive: results live in the work folder for a day, so the
compare page and its numbers can share one run.
"""

import json
import shutil
import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import pyvips
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, AssetStatus, FileRole
from pixelarchive.media.compress import Compressor, Outcome
from pixelarchive.media.metadata import ExifTool
from pixelarchive.media.probe import probe
from pixelarchive.media.tools import MediaError, run
from pixelarchive.services import trash
from pixelarchive.storage.base import Storage, materialize

SAMPLES = 3
KEEP_SECONDS = 24 * 3600
# Formats a browser shows as they are; others are shown as a lossless PNG.
VIEWABLE = {"jpeg", "png", "webp", "gif", "avif"}

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


@dataclass
class Trial:
    outcome: str  # compressed | kept | rejected
    reason: str
    bytes_in: int
    bytes_out: int | None
    quality: float | None
    width: int | None
    height: int | None
    source_width: int | None
    source_height: int | None

    @property
    def saving(self) -> float | None:
        if self.bytes_out is None or not self.bytes_in:
            return None
        return 1 - self.bytes_out / self.bytes_in


def has_source(asset: Asset) -> bool:
    return asset.file(FileRole.ORIGINAL) is not None or trash.rebuildable(asset) is not None


def samples(s: Session, collection_id: uuid.UUID | None, n: int = SAMPLES) -> list[Asset]:
    """The largest photos in the collection whose original can be read: they show the most
    about what a size limit or lossy mode costs."""
    rows = s.scalars(
        select(Asset)
        .where(
            Asset.collection_id == collection_id,
            Asset.status == AssetStatus.READY,
            Asset.trashed_at.is_(None),
        )
        .order_by(Asset.bytes_original.desc())
        .limit(n * 10)
    )
    return [a for a in rows if has_source(a)][:n]


def _key(asset: Asset, mode: str, max_edge: int | None, threshold: float | None) -> str:
    edge = max_edge or "full"
    bar = f"{threshold:g}" if threshold is not None else "default"
    return f"{asset.sha256_original[:24]}-{mode}-{edge}-{bar}"


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _root(settings: Settings) -> Path:
    root = settings.work_dir / "trials"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _sweep(root: Path) -> None:
    cutoff = time.time() - KEEP_SECONDS
    for d in root.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)


def _original(storage: Storage, settings: Settings, asset: Asset, work: Path) -> Path:
    f = asset.file(FileRole.ORIGINAL)
    if f is not None:
        suffix = Path(f.storage_key).suffix
        return materialize(storage, f.storage_key, work, f"original{suffix}")
    return trash.rebuild_into(storage, settings, asset, work)


def run_trial(
    storage: Storage,
    settings: Settings,
    asset: Asset,
    *,
    mode: str,
    max_edge: int | None,
    threshold: float | None,
) -> tuple[Trial, Path]:
    """The result, and a folder holding `proposed.png` (what would be stored) and, for
    formats a browser cannot show, `original.png`. Raises ValueError when the original
    cannot be read."""
    if not has_source(asset):
        raise ValueError("original not available")
    root = _root(settings)
    key = _key(asset, mode, max_edge, threshold)
    folder = root / key
    with _lock(key):
        done = folder / "trial.json"
        if done.is_file():
            return Trial(**json.loads(done.read_text())), folder
        _sweep(root)
        work = root / f"{key}.work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        try:
            trial = _compress(storage, settings, asset, work, mode, max_edge, threshold)
            folder.mkdir(exist_ok=True)
            for name in ("proposed.png", "original.png"):
                if (work / name).is_file():
                    shutil.move(work / name, folder / name)
            done.write_text(json.dumps(asdict(trial)))
        except (MediaError, pyvips.Error) as e:
            raise ValueError(str(e)) from e
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return trial, folder


def _compress(
    storage: Storage,
    settings: Settings,
    asset: Asset,
    work: Path,
    mode: str,
    max_edge: int | None,
    threshold: float | None,
) -> Trial:
    media = settings.media
    src = _original(storage, settings, asset, work)
    info = probe(src, max_pixels=media.max_pixels, max_file_bytes=media.max_file_bytes)
    with ExifTool(media.exiftool) as et:
        compressor = Compressor(settings.compression, exiftool=et, cjxl=media.cjxl, djxl=media.djxl)
        out = work / "out"
        out.mkdir()
        res = compressor.compress(src, info, mode, out, threshold=threshold, max_edge=max_edge)
    if (info.format or "") not in VIEWABLE:
        _png(src, work / "original.png")
    if res.outcome is Outcome.COMPRESSED and res.output is not None:
        run([media.djxl, res.output, work / "proposed.png"])
    return Trial(
        outcome=res.outcome.value,
        reason=res.reason,
        bytes_in=res.bytes_in,
        bytes_out=res.bytes_out if res.outcome is Outcome.COMPRESSED else None,
        quality=round(res.quality_score, 1) if res.quality_score is not None else None,
        width=res.width,
        height=res.height,
        source_width=info.width,
        source_height=info.height,
    )


def _png(src: Path, dest: Path) -> None:
    img = pyvips.Image.new_from_file(str(src))
    img.autorot().write_to_file(str(dest), compression=1)


def original_png(folder: Path) -> Path | None:
    p = folder / "original.png"
    return p if p.is_file() else None


def proposed_png(folder: Path) -> Path | None:
    p = folder / "proposed.png"
    return p if p.is_file() else None


def describe(found: Sequence[Trial]) -> tuple[int, int]:
    """Bytes before and after over the samples (photos left as they are count as before)."""
    before = sum(t.bytes_in for t in found)
    after = sum(t.bytes_out if t.bytes_out is not None else t.bytes_in for t in found)
    return before, after
