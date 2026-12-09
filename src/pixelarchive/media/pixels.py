"""Decode an image into RGB pixels for analyzers."""

import numpy as np
import pyvips

from pixelarchive.analysis.base import Pixels


def rgb_pixels(data: bytes) -> Pixels:
    """8-bit sRGB, alpha flattened onto white. Renditions are already upright."""
    img = pyvips.Image.new_from_buffer(data, "", access="sequential")
    if img.hasalpha():
        img = img.flatten(background=[255, 255, 255])
    if img.interpretation not in ("srgb", "b-w"):
        img = img.colourspace("srgb")
    if img.bands == 1:
        img = img.bandjoin([img, img])
    if img.format != "uchar":
        img = img.cast("uchar")
    return np.asarray(img.numpy(), dtype=np.uint8)[:, :, :3]


def thumbnail_pixels(data: bytes, size: int = 1024) -> Pixels:
    """Shrink-on-load decode for untrusted uploads: memory stays bounded by `size`, not by
    the picture's claimed dimensions."""
    try:
        img = pyvips.Image.thumbnail_buffer(data, size, size=pyvips.enums.Size.DOWN)
    except pyvips.Error as e:
        raise ValueError("not an image this archive can read") from e
    return rgb_pixels(img.write_to_buffer(".png"))
