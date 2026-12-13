"""A visible watermark for photos shown through share links (ADR 0019).

Two layers: the text repeated faintly across the whole photo at an angle, so cropping a
corner does not remove it, and once clearly in the bottom-right corner with a soft shadow,
so it reads on light and dark photos alike.
"""

import html
import math

import pyvips

FONT = "DejaVu Sans Bold"  # shipped in the Docker image (fonts-dejavu-core)
TILE_OPACITY = 0.14
TEXT_OPACITY = 0.9
SHADOW_OPACITY = 0.55
ANGLE = -30


def _mask(text: str, px: int) -> pyvips.Image:
    """The text as a one-band 0-255 mask, `px` pixels high (at 72 dpi a point is a pixel)."""
    return pyvips.Image.text(
        html.escape(text),  # Pango markup
        font=f"{FONT} {px}",
        dpi=72,
    )


def _paint(img: pyvips.Image, mask: pyvips.Image, value: int, opacity: float) -> pyvips.Image:
    alpha = mask * (opacity / 255.0)
    return img * (1 - alpha) + alpha * value


def _tiled(text: str, px: int, width: int, height: int) -> pyvips.Image:
    tile = _mask(text, px).rotate(ANGLE)
    gap = px * 3
    tile = tile.embed(0, 0, tile.width + gap, tile.height + gap)
    across = math.ceil(width / tile.width) + 1
    down = math.ceil(height / tile.height) + 1
    return tile.replicate(across, down).crop(0, 0, width, height)


def _corner(text: str, px: int, width: int, height: int) -> tuple[pyvips.Image, pyvips.Image]:
    margin = max(6, px // 2)
    mask = _mask(text, px)
    if mask.width > width - 2 * margin:  # long text on a narrow photo: make it fit
        px = max(8, int(px * (width - 2 * margin) / mask.width))
        mask = _mask(text, px)
    x = max(0, width - mask.width - margin)
    y = max(0, height - mask.height - margin)
    text_mask = mask.embed(x, y, width, height)
    shadow = text_mask.gaussblur(max(1.0, px / 6)) * 1.6
    return text_mask, (shadow > 255).ifthenelse(255, shadow)


def apply(img: pyvips.Image, text: str) -> pyvips.Image:
    """`img` (sRGB, no alpha) with `text` drawn on it."""
    text = " ".join(text.split())
    if not text:
        return img
    px = max(12, round(min(img.width, img.height) * 0.04))
    out = _paint(img, _tiled(text, round(px * 1.5), img.width, img.height), 255, TILE_OPACITY)
    text_mask, shadow = _corner(text, px, img.width, img.height)
    out = _paint(out, shadow, 0, SHADOW_OPACITY)
    out = _paint(out, text_mask, 255, TEXT_OPACITY)
    return out.cast("uchar")
