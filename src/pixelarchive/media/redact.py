"""Hide parts of a photo before it leaves the archive (ADR 0013).

ID numbers are covered with solid black: a blur of printed digits can sometimes be read
back, a filled box cannot. Faces are pixelated into a few large blocks, which hides who it
is but keeps the photo readable. A photo of an ID or bank card is pixelated whole. The
library's own files are never changed: this makes a new JPEG with no metadata.
"""

from dataclasses import dataclass
from pathlib import Path

import pyvips

from pixelarchive.media.renditions import load_display
from pixelarchive.media.tools import MediaError

FULL_SIZE = 100_000  # long edge for load_display: never shrink
PAD = 0.15  # grow each box by this share of its size: OCR and face boxes are tight
FACE_BLOCKS = 8  # a pixelated face is this many blocks across
CARD_BLOCKS = 24  # a photo of a card: still a card, but no line of it can be read
QUALITY = 90


@dataclass(frozen=True)
class Region:
    kind: str  # "id" is filled black; "face" and "card" (the whole photo) are pixelated
    bbox: tuple[float, float, float, float]  # x, y, w, h as fractions of the upright image


def _pixels(img: pyvips.Image, bbox: tuple[float, float, float, float]) -> tuple[int, ...]:
    x, y, w, h = bbox
    px, py = w * PAD, h * PAD
    left = max(0, int((x - px) * img.width))
    top = max(0, int((y - py) * img.height))
    right = min(img.width, int((x + w + px) * img.width + 1))
    bottom = min(img.height, int((y + h + py) * img.height + 1))
    return left, top, max(0, right - left), max(0, bottom - top)


def _pixelate(img: pyvips.Image, left: int, top: int, w: int, h: int, blocks: int) -> pyvips.Image:
    patch = img.crop(left, top, w, h)
    scale = max(blocks / w, 1 / w)
    small = patch.resize(scale, kernel="linear")
    big = small.resize(w / small.width, vscale=h / small.height, kernel="nearest")
    return img.insert(big.crop(0, 0, w, h), left, top)


def apply(img: pyvips.Image, regions: list[Region]) -> pyvips.Image:
    """`img` with every region hidden. Pixelation first, so an ID box over it stays black."""
    img = img.copy_memory()
    for r in sorted(regions, key=lambda r: r.kind == "id"):
        left, top, w, h = _pixels(img, r.bbox)
        if w < 1 or h < 1:
            continue
        if r.kind in ("face", "card"):
            blocks = CARD_BLOCKS if r.kind == "card" else FACE_BLOCKS
            img = _pixelate(img, left, top, w, h, blocks)
        else:
            img = img.draw_rect([0] * img.bands, left, top, w, h, fill=True)
    return img


def redacted_jpeg(src: Path, regions: list[Region]) -> bytes:
    """The photo at full size, upright, sRGB, with the regions hidden; JPEG without metadata
    (EXIF could carry GPS and serial numbers, and a thumbnail of the unhidden photo)."""
    img = load_display(src, FULL_SIZE)
    if img.hasalpha():
        img = img.flatten(background=[255, 255, 255])
    img = apply(img, regions)
    try:
        data: bytes = img.write_to_buffer(".jpg", Q=QUALITY, keep="none")
    except pyvips.Error as e:
        raise MediaError(f"cannot write redacted copy: {str(e).splitlines()[0]}") from e
    return data
