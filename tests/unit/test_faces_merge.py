import numpy as np
import pytest

from pixelarchive.analysis.base import FaceOut, iou

pytest.importorskip("cv2")
from pixelarchive.analysis.faces.sface import _merge


def _face(x: float, w: float, conf: float) -> FaceOut:
    return FaceOut((x, 0.1, w, w), (0.0,) * 10, conf, np.zeros(128, dtype=np.float32))


def test_iou() -> None:
    assert iou((0, 0, 1, 1), (0, 0, 1, 1)) == 1.0
    assert iou((0, 0, 1, 1), (2, 2, 1, 1)) == 0.0
    assert iou((0, 0, 2, 1), (1, 0, 2, 1)) == pytest.approx(1 / 3)


def test_two_scales_keep_one_face_per_place() -> None:
    # The same big face from both passes, plus a small face only the large pass saw.
    small_pass = _face(0.47, 0.42, 0.71)
    large_pass = _face(0.46, 0.43, 0.94)
    tiny = _face(0.05, 0.04, 0.9)
    kept = _merge([small_pass, tiny, large_pass])
    assert [f.confidence for f in kept] == [0.94, 0.9]
