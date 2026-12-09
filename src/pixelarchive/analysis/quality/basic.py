"""Technical quality from pixels alone: sharpness and exposure. numpy only, so it runs
anywhere, with or without the `ai` extra.

- Sharpness: variance of the Laplacian of the grey image (the classic blur measure), on the
  1024 px rendition so photos of any size compare fairly.
- Exposure: how far the average brightness is from mid grey, plus how much of the picture is
  clipped to black or white.
"""

import math

import numpy as np
import numpy.typing as npt

from pixelarchive.analysis.base import AnalysisResult, ImageInput, QualityOut

# Laplacian variance is spread over decades (blurred ~5, soft ~100, in focus 1,000+ on the
# 1024 px rendition), so sharpness is its log: 10 -> 0.33, 100 -> 0.67, 1,000+ -> 1.
SHARP_DECADES = 3.0
CLIP_DARK = 0.02  # luminance at or under this is black
CLIP_BRIGHT = 0.98


def _grey(pixels: npt.NDArray[np.uint8]) -> npt.NDArray[np.float32]:
    px = pixels.astype(np.float32) / 255.0
    grey: npt.NDArray[np.float32] = (
        0.2126 * px[..., 0] + 0.7152 * px[..., 1] + 0.0722 * px[..., 2]
    ).astype(np.float32)
    return grey


def laplacian_variance(grey: npt.NDArray[np.float32]) -> float:
    g = grey * 255.0
    lap = -4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    return float(lap.var()) if lap.size else 0.0


def measure(pixels: npt.NDArray[np.uint8]) -> QualityOut:
    grey = _grey(pixels)
    lap = laplacian_variance(grey)
    sharpness = min(1.0, math.log10(1.0 + lap) / SHARP_DECADES)
    mean = float(grey.mean())
    dark = float((grey <= CLIP_DARK).mean())
    bright = float((grey >= CLIP_BRIGHT).mean())
    # Mid-tones anywhere from 0.25 to 0.75 are fine; beyond that, and clipping, cost points.
    off = max(0.0, abs(mean - 0.5) - 0.25) * 2.0
    exposure = max(0.0, 1.0 - off - 1.5 * (dark + bright))
    return QualityOut(
        sharpness=round(sharpness, 4),
        exposure=round(exposure, 4),
        details={
            "laplacian_var": round(lap, 2),
            "mean": round(mean, 4),
            "dark": round(dark, 4),
            "bright": round(bright, 4),
        },
    )


class BasicQuality:
    module = "quality"
    provider = "basic"
    model = "laplacian-histogram"
    model_version = "1"
    # The aesthetic part reads the image embedding, so this runs after `embed`.
    requires: tuple[str, ...] = ("embed",)

    def __init__(self, **_: object) -> None:
        pass

    def load(self, device: str) -> None:
        pass

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        return [AnalysisResult(quality=measure(item.pixels)) for item in batch]
