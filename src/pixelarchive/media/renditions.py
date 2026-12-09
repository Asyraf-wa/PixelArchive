"""Browser-facing images: thumbnails and access copies (AVIF, sRGB, metadata stripped).

Renditions never carry EXIF/GPS: they are what we show and share, so they must not leak
location or camera serials. The archival file keeps all metadata.
"""

from dataclasses import dataclass
from pathlib import Path

import pyvips

from pixelarchive.media.tools import MediaError


@dataclass(frozen=True)
class Rendition:
    role: str
    path: Path
    width: int
    height: int
    bytes: int
    format: str = "avif"


def load_display(src: Path, long_edge: int) -> pyvips.Image:
    """Decode, apply EXIF orientation, convert to sRGB and shrink to `long_edge` (never enlarge)."""
    try:
        img = pyvips.Image.thumbnail(
            str(src), long_edge, height=long_edge, size="down", export_profile="srgb"
        )
    except pyvips.Error as e:
        raise MediaError(f"cannot decode image: {str(e).splitlines()[0]}") from e
    if img.interpretation not in ("srgb", "b-w"):
        img = img.colourspace("srgb")
    if img.format != "uchar":
        img = img.cast("uchar")  # 16-bit sources were scaled to 8-bit by colourspace()
    return img


def save_avif(img: pyvips.Image, dest: Path, *, quality: int, role: str) -> Rendition:
    try:
        img.write_to_file(str(dest), Q=quality, effort=4, keep="none")
    except pyvips.Error as e:
        raise MediaError(f"cannot write {role}: {str(e).splitlines()[0]}") from e
    return Rendition(role, dest, img.width, img.height, dest.stat().st_size)


def make_renditions(
    src: Path,
    out_dir: Path,
    *,
    thumb_s: int,
    thumb_m: int,
    access: int,
    thumb_quality: int,
    access_quality: int,
) -> tuple[list[Rendition], pyvips.Image]:
    """Returns the renditions plus the decoded thumb_m image (reused for hashing)."""
    # Decoded once into memory (≤ access px): the sequential loader cannot be read twice.
    big = load_display(src, access).copy_memory()
    access_r = save_avif(big, out_dir / "access.avif", quality=access_quality, role="access")
    medium = big.thumbnail_image(thumb_m, height=thumb_m, size="down").copy_memory()
    m_r = save_avif(medium, out_dir / "thumb_m.avif", quality=thumb_quality, role="thumb_m")
    small = medium.thumbnail_image(thumb_s, height=thumb_s, size="down")
    s_r = save_avif(small, out_dir / "thumb_s.avif", quality=thumb_quality, role="thumb_s")
    return [s_r, m_r, access_r], medium
