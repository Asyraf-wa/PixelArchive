"""Comparing two to four photos: which is sharper, cleaner, better exposed, bigger.

The measures come from the current quality analysis (ADR 0006). Photos analysed before the
newer measures existed, or never analysed, are measured here from the same 1024 px rendition
the analyzer reads, so the numbers match. Nothing is stored: comparing changes no state.
"""

import shutil
import tempfile
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from pixelarchive.analysis.quality.basic import measure
from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, AssetStatus, FileRole
from pixelarchive.i18n import N_
from pixelarchive.media import jpeg
from pixelarchive.media.pixels import rgb_pixels
from pixelarchive.media.tools import MediaError
from pixelarchive.services import quality, trash
from pixelarchive.storage.base import Storage

MAX = 4
# Formats every current browser shows, so the full-size original can sit in the compare view.
VIEWABLE = {"jpeg", "png", "webp", "gif", "avif"}
NOISE_LOW = 2.0  # 8-bit levels of grain: under this looks clean
NOISE_HIGH = 5.0  # over this the grain shows at normal viewing size
ASPECT_TOLERANCE = 0.02


def parse_ids(values: Iterable[str]) -> list[uuid.UUID]:
    """Valid ids in the order given, without repeats; anything else is ignored."""
    out: list[uuid.UUID] = []
    for v in values:
        try:
            aid = uuid.UUID(v)
        except ValueError:
            continue
        if aid not in out:
            out.append(aid)
    return out


def load(s: Session, ids: Sequence[uuid.UUID]) -> list[Asset]:
    """Ready, untrashed photos among `ids`, in that order, at most MAX of them."""
    out: list[Asset] = []
    for aid in ids:
        asset = s.get(Asset, aid)
        if asset is None or asset.trashed_at is not None or asset.status != AssetStatus.READY:
            continue
        if asset.file(FileRole.ACCESS) is None:
            continue
        out.append(asset)
        if len(out) == MAX:
            break
    return out


def full_size_role(asset: Asset) -> str | None:
    """The file role to show at full resolution, if a browser can display it."""
    if (asset.format or "").lower() not in VIEWABLE:
        return None
    if asset.file(FileRole.ORIGINAL) is not None or trash.rebuildable(asset) is not None:
        return FileRole.ORIGINAL.value
    return None


def same_shape(assets: Sequence[Asset]) -> bool:
    """Whether all photos have the same aspect ratio, so a slider lines them up."""
    ratios = [a.width / a.height for a in assets if a.width and a.height]
    if not ratios or len(ratios) < len(assets):
        return True  # none or unknown sizes: assume they match rather than warn wrongly
    return max(ratios) - min(ratios) <= ASPECT_TOLERANCE * min(ratios)


@dataclass
class Measures:
    asset_id: uuid.UUID
    sharpness: float | None = None
    subject_sharpness: float | None = None
    exposure: float | None = None
    dark: float | None = None  # fraction of pixels clipped to black
    bright: float | None = None  # fraction clipped to white
    noise: float | None = None  # 8-bit levels
    aesthetic: float | None = None
    score: float | None = None
    jpeg_quality: int | None = None
    megapixels: float | None = None
    bytes: int = 0
    measured_now: bool = False  # not from a stored analysis


@dataclass
class Row:
    key: str
    label: str  # msgid, translated in the template
    values: list[str]  # formatted, one per photo ("" when unknown)
    best: set[int] = field(default_factory=set)  # indexes of the best photos, if any stands out
    notes: list[str] = field(default_factory=list)  # msgid per photo, shown before the value


def _from_pixels(storage: Storage, asset: Asset, m: Measures) -> None:
    source = asset.file(FileRole.THUMB_M) or asset.file(FileRole.ACCESS)
    if source is None:
        return
    with storage.open(source.storage_key) as fh:
        q = measure(rgb_pixels(fh.read()))
    m.measured_now = True
    m.sharpness = m.sharpness if m.sharpness is not None else q.sharpness
    m.exposure = m.exposure if m.exposure is not None else q.exposure
    # The subject is the sharpest part, so it never scores under the whole photo, even when
    # whole-photo sharpness comes from an older stored run.
    m.subject_sharpness = max(q.details["subject_sharpness"], m.sharpness)
    m.noise = q.details["noise"]
    m.dark = q.details["dark"]
    m.bright = q.details["bright"]


def _jpeg_quality(storage: Storage, settings: Settings, asset: Asset) -> int | None:
    if (asset.format or "").lower() != "jpeg":
        return None
    original = asset.file(FileRole.ORIGINAL)
    if original is not None:
        with storage.open(original.storage_key) as fh:
            return jpeg.estimate_quality(fh.read(jpeg.HEADER_BYTES))
    if trash.rebuildable(asset) is None:
        return None
    work = Path(tempfile.mkdtemp(prefix="pxa-compare-"))
    try:
        path = trash.rebuild_into(storage, settings, asset, work)
        with path.open("rb") as fh:
            return jpeg.estimate_quality(fh.read(jpeg.HEADER_BYTES))
    except (ValueError, MediaError):
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def measures(
    s: Session, storage: Storage, settings: Settings, assets: Sequence[Asset]
) -> list[Measures]:
    stored = quality.current(s, [a.id for a in assets])
    out: list[Measures] = []
    for a in assets:
        m = Measures(asset_id=a.id, bytes=a.bytes_original)
        if a.width and a.height:
            m.megapixels = round(a.width * a.height / 1_000_000, 1)
        q = stored.get(a.id)
        if q is not None:
            m.sharpness, m.exposure = q.sharpness, q.exposure
            m.aesthetic, m.score = q.aesthetic, q.score
            details = q.details or {}
            m.subject_sharpness = details.get("subject_sharpness")
            m.noise = details.get("noise")
            m.dark, m.bright = details.get("dark"), details.get("bright")
        if m.subject_sharpness is None or m.noise is None or m.dark is None:
            _from_pixels(storage, a, m)
        m.jpeg_quality = _jpeg_quality(storage, settings, a)
        out.append(m)
    return out


def noise_label(sigma: float) -> str:
    if sigma < NOISE_LOW:
        return N_("Low")
    return N_("Some") if sigma < NOISE_HIGH else N_("High")


def _best(values: Sequence[float | None], *, higher: bool, margin: float) -> set[int]:
    """Indexes holding the best value, when it beats the worst by more than `margin`."""
    known = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(known) < 2:
        return set()
    nums = [v for _, v in known]
    top, bottom = (max(nums), min(nums)) if higher else (min(nums), max(nums))
    if abs(top - bottom) <= margin:
        return set()
    return {i for i, v in known if abs(v - top) <= margin / 2}


def _pct(v: float | None) -> str:
    return "" if v is None else f"{round(v * 100)}"


def rows(found: Sequence[Measures]) -> list[Row]:
    """The comparison table, one row per measure. Rows nothing is known for are left out."""

    def col(attr: str) -> list[float | None]:
        return [getattr(m, attr) for m in found]

    clipped = [None if m.dark is None or m.bright is None else m.dark + m.bright for m in found]
    table = [
        Row(
            "score",
            N_("Overall quality"),
            [_pct(m.score) for m in found],
            _best(col("score"), higher=True, margin=0.03),
        ),
        Row(
            "subject_sharpness",
            N_("Subject sharpness"),
            [_pct(m.subject_sharpness) for m in found],
            _best(col("subject_sharpness"), higher=True, margin=0.03),
        ),
        Row(
            "sharpness",
            N_("Whole-photo sharpness"),
            [_pct(m.sharpness) for m in found],
            _best(col("sharpness"), higher=True, margin=0.03),
        ),
        Row(
            "exposure",
            N_("Brightness"),
            [_pct(m.exposure) for m in found],
            _best(col("exposure"), higher=True, margin=0.03),
        ),
        Row(
            "clipped",
            N_("Clipped to black or white"),
            ["" if c is None else f"{c * 100:.1f}%" for c in clipped],
            _best(clipped, higher=False, margin=0.005),
        ),
        Row(
            "noise",
            N_("Noise"),
            ["" if m.noise is None else f"{m.noise:.1f}" for m in found],
            _best(col("noise"), higher=False, margin=0.5),
            ["" if m.noise is None else noise_label(m.noise) for m in found],
        ),
        Row(
            "aesthetic",
            N_("Looks (AI)"),
            [_pct(m.aesthetic) for m in found],
            _best(col("aesthetic"), higher=True, margin=0.05),
        ),
        Row(
            "jpeg_quality",
            N_("JPEG quality"),
            ["" if m.jpeg_quality is None else str(m.jpeg_quality) for m in found],
            _best(
                [None if m.jpeg_quality is None else float(m.jpeg_quality) for m in found],
                higher=True,
                margin=2,
            ),
        ),
        Row(
            "megapixels",
            N_("Megapixels"),
            ["" if m.megapixels is None else f"{m.megapixels:.1f}" for m in found],
            _best(col("megapixels"), higher=True, margin=0.2),
        ),
    ]
    return [r for r in table if any(r.values)]


@dataclass
class Photo:
    """One image on the compare page: what to show at fit size and at full size."""

    asset: Asset
    src: str  # shown at first (the viewing copy)
    full: str | None  # full resolution, None when the browser cannot show it
    name: str
    link: str


def photos_json(found: Sequence[Photo]) -> list[dict[str, str | None]]:
    return [{"access": p.src, "full": p.full} for p in found]


def photos(assets: Sequence[Asset]) -> list[Photo]:
    out = []
    for a in assets:
        role = full_size_role(a)
        full = f"/media/{a.id}/{role}" if role else None
        out.append(Photo(a, f"/media/{a.id}/access", full, a.original_filename, f"/photos/{a.id}"))
    return out
