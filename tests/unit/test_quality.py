import numpy as np
import pyvips

from pixelarchive.analysis.quality.basic import measure
from pixelarchive.services import quality
from tests.fixtures.images import picture, solid


def _px(img: pyvips.Image) -> np.ndarray:
    return np.ndarray(
        buffer=img.write_to_memory(), dtype=np.uint8, shape=(img.height, img.width, img.bands)
    )


def test_blur_lowers_sharpness() -> None:
    img = picture(640, 480)
    sharp = measure(_px(img))
    soft = measure(_px(img.gaussblur(4).cast("uchar")))
    assert sharp.sharpness > soft.sharpness + 0.2
    assert 0 <= soft.sharpness <= sharp.sharpness <= 1


def test_exposure() -> None:
    assert measure(_px(solid((128, 128, 128)))).exposure == 1.0
    black = measure(_px(solid((0, 0, 0))))
    white = measure(_px(solid((255, 255, 255))))
    assert black.exposure == 0.0
    assert white.exposure == 0.0
    assert black.details["dark"] == 1.0


def test_combine_and_labels() -> None:
    assert quality.combine(1, 1, None) == 1.0
    assert quality.combine(1, 1, 0) == 0.8
    assert quality.label(0.9) == "good"
    assert quality.label(0.5) == "fair"
    assert quality.label(0.1) == "low"
    toward = np.array([1, 0, 0], dtype=np.float32)
    assert quality.aesthetic([1, 0, 0], toward) > 0.99
    assert quality.aesthetic([0, 1, 0], toward) == 0.5
