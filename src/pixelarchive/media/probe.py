"""Identify an image file and read its basic properties without decoding all pixels."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyvips

from pixelarchive.media.tools import ImageTooLarge, MediaError, UnsupportedImage

RAW_SUFFIXES = frozenset(
    {
        ".cr2",
        ".cr3",
        ".nef",
        ".nrw",
        ".arw",
        ".srf",
        ".sr2",
        ".dng",
        ".orf",
        ".rw2",
        ".raf",
        ".pef",
        ".srw",
        ".x3f",
        ".3fr",
        ".iiq",
        ".rwl",
    }
)

# vips loader → (format, mime)
_LOADERS: dict[str, tuple[str, str]] = {
    "jpegload": ("jpeg", "image/jpeg"),
    "pngload": ("png", "image/png"),
    "tiffload": ("tiff", "image/tiff"),
    "webpload": ("webp", "image/webp"),
    "jxlload": ("jxl", "image/jxl"),
    "gifload": ("gif", "image/gif"),
    "bmpload": ("bmp", "image/bmp"),
}
LOSSLESS_SOURCE_FORMATS = frozenset({"png", "tiff", "bmp"})


@dataclass(frozen=True)
class ImageInfo:
    format: str  # jpeg, png, tiff, webp, heic, avif, jxl, gif, bmp, raw
    mime: str
    width: int | None  # as displayed, after EXIF orientation
    height: int | None
    orientation: int  # EXIF orientation 1..8
    has_alpha: bool
    pages: int
    is_raw: bool = False

    @property
    def pixels(self) -> int:
        return (self.width or 0) * (self.height or 0)


def probe(path: Path, *, max_pixels: int, max_file_bytes: int) -> ImageInfo:
    size = path.stat().st_size
    if size > max_file_bytes:
        raise ImageTooLarge(f"file is {size} bytes, limit {max_file_bytes}")
    if size == 0:
        raise UnsupportedImage("empty file")
    if path.suffix.lower() in RAW_SUFFIXES:
        return ImageInfo("raw", "image/x-raw", None, None, 1, False, 1, is_raw=True)

    try:
        # Header only: vips is lazy, so this does not decode pixels.
        img = pyvips.Image.new_from_file(str(path), access="sequential")
    except pyvips.Error as e:
        raise UnsupportedImage("not a readable image") from e

    loader = str(img.get("vips-loader")).removesuffix("_source").removesuffix("_buffer")
    if loader == "heifload":
        compression = _get(img, "heif-compression", "hevc")
        fmt, mime = ("avif", "image/avif") if compression == "av1" else ("heic", "image/heic")
    elif loader in _LOADERS:
        fmt, mime = _LOADERS[loader]
    else:
        raise UnsupportedImage(f"unsupported format ({loader})")

    orientation = int(_get(img, "orientation", 1) or 1)
    if not 1 <= orientation <= 8:
        orientation = 1
    w, h = img.width, img.height
    if orientation in (5, 6, 7, 8):
        w, h = h, w
    if w * h > max_pixels:
        raise ImageTooLarge(f"{w}x{h} exceeds {max_pixels} pixels")
    return ImageInfo(
        format=fmt,
        mime=mime,
        width=w,
        height=h,
        orientation=orientation,
        has_alpha=img.hasalpha(),
        pages=int(_get(img, "n-pages", 1) or 1),
    )


def _get(img: pyvips.Image, field: str, default: Any) -> Any:
    try:
        return img.get(field) if img.get_typeof(field) != 0 else default
    except pyvips.Error:  # pragma: no cover
        return default


__all__ = ["LOSSLESS_SOURCE_FORMATS", "RAW_SUFFIXES", "ImageInfo", "MediaError", "probe"]
