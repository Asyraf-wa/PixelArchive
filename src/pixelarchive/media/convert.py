"""Full-size JPEG or WebP copies for sending out: other programs often cannot open the
archival JPEG XL (ADR 0023). The archive itself never stores these.

Metadata (EXIF, GPS, XMP) goes along, as in the original. Colours are converted to sRGB and
the photo is turned upright.
"""

from dataclasses import dataclass
from pathlib import Path

import pyvips

from pixelarchive.media.probe import RAW_SUFFIXES
from pixelarchive.media.renditions import load_display
from pixelarchive.media.tools import MediaError

FORMATS = ("jpeg", "webp")
EXTENSIONS = {"jpeg": "jpg", "webp": "webp"}
MEDIA_TYPES = {"jpeg": "image/jpeg", "webp": "image/webp"}
QUALITY = {"jpeg": 92, "webp": 90}
WEBP_MAX = 16383  # px per side, a limit of the format
FULL_SIZE = 100_000  # long edge for load_display: never shrink


@dataclass(frozen=True)
class Converted:
    data: bytes
    format: str  # may differ from what was asked: a photo too large for WebP becomes JPEG

    @property
    def extension(self) -> str:
        return EXTENSIONS[self.format]


def convertible(src: Path) -> bool:
    """RAW files and pictures with several pages or frames would lose what matters."""
    if src.suffix.lower() in RAW_SUFFIXES:
        return False
    try:
        head = pyvips.Image.new_from_file(str(src))
    except pyvips.Error:
        return False
    return not (head.get_typeof("n-pages") and head.get("n-pages") > 1)


def convert(src: Path, fmt: str) -> Converted:
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}")
    if not convertible(src):
        raise MediaError(f"{src.suffix or 'this file'} cannot be converted")
    img = load_display(src, FULL_SIZE)
    if fmt == "webp" and max(img.width, img.height) > WEBP_MAX:
        fmt = "jpeg"
    if fmt == "jpeg" and img.hasalpha():
        img = img.flatten(background=[255, 255, 255])
    options = {"smart_subsample": True} if fmt == "webp" else {"optimize_coding": True}
    try:
        data: bytes = img.write_to_buffer(f".{EXTENSIONS[fmt]}", Q=QUALITY[fmt], **options)
    except pyvips.Error as e:
        raise MediaError(f"cannot write {fmt}: {str(e).splitlines()[0]}") from e
    return Converted(data, fmt)
