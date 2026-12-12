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


def test_subject_sharpness_ignores_a_soft_background() -> None:
    # A sharp subject in the middle of a blurred picture: the whole photo reads soft, the
    # subject reads as sharp as a photo that is sharp all over.
    soft = picture(640, 480).gaussblur(6).cast("uchar")
    mixed = soft.insert(picture(240, 180, seed=0.5), 200, 150)
    q = measure(_px(mixed))
    sharp_all_over = measure(_px(picture(640, 480)))
    assert q.details["subject_sharpness"] > q.sharpness + 0.1
    assert abs(q.details["subject_sharpness"] - sharp_all_over.sharpness) < 0.05
    assert q.details["subject_sharpness"] > measure(_px(soft)).details["subject_sharpness"] + 0.3


def test_noise_rises_with_grain() -> None:
    clean = measure(_px(solid((120, 130, 140))))
    grainy = measure(_px(solid((120, 130, 140), noise=8)))
    assert clean.details["noise"] < 0.5
    assert 5 < grainy.details["noise"] < 12  # about the sigma of the grain added
