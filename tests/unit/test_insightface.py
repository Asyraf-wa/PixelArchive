"""InsightFace provider: the parts that need no weights (decoding, NMS, alignment, packs)."""

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")
from pixelarchive.analysis.faces import insightface as m  # noqa: E402


def test_pack_falls_back_to_buffalo_l() -> None:
    assert m.pack_files("buffalo_s") == ("buffalo_s", ("det_500m.onnx", "w600k_mbf.onnx"))
    # The SFace label left in the config picks the default pack.
    assert m.pack_files("yunet-2023mar+sface-2021dec")[0] == "buffalo_l"


def test_distances_to_boxes_and_points() -> None:
    centres = np.array([[100.0, 50.0]], dtype=np.float32)
    box = m.distance2bbox(centres, np.array([[10, 20, 30, 40]], dtype=np.float32))
    assert box.tolist() == [[90.0, 30.0, 130.0, 90.0]]
    kps = m.distance2kps(centres, np.arange(10, dtype=np.float32).reshape(1, 10))
    assert kps.shape == (1, 5, 2)
    assert kps[0, 0].tolist() == [100.0, 51.0]
    assert kps[0, 4].tolist() == [108.0, 59.0]


def test_nms_keeps_the_best_of_overlapping_boxes() -> None:
    boxes = np.array([[0, 0, 10, 10], [1, 1, 11, 11], [50, 50, 60, 60]], dtype=np.float32)
    scores = np.array([0.8, 0.9, 0.7], dtype=np.float32)
    assert m.nms(boxes, scores) == [1, 2]


def test_decode_reads_one_face_per_stride_grid() -> None:
    faces = m.InsightFaces(min_confidence=0.5)
    side = 64
    outs: list[np.ndarray] = []
    sizes = [(side // s) ** 2 * m.ANCHORS for s in m.STRIDES]
    scores = [np.zeros((n, 1), dtype=np.float32) for n in sizes]
    scores[2][0, 0] = 0.95  # stride 32, first cell: centre (0, 0)
    boxes = [np.ones((n, 4), dtype=np.float32) for n in sizes]
    kps = [np.zeros((n, 10), dtype=np.float32) for n in sizes]
    outs = [*scores, *boxes, *kps]
    b, p, s = faces._decode(outs, side)
    assert s.tolist() == pytest.approx([0.95])
    assert b.tolist() == [[-32.0, -32.0, 32.0, 32.0]]  # 1 x stride on each side
    assert p.shape == (1, 5, 2)


def test_align_puts_landmarks_where_arcface_expects_them() -> None:
    img = np.zeros((300, 300, 3), dtype=np.uint8)
    points = m.ARCFACE_POINTS * 2 + 20  # the same face, twice as big and moved
    for x, y in points.astype(int):
        cv2.circle(img, (int(x), int(y)), 3, (255, 255, 255), -1)
    face = m.align(img, points.astype(np.float32))
    assert face.shape == (112, 112, 3)
    for x, y in m.ARCFACE_POINTS.astype(int):
        assert face[y, x].max() > 100  # each dot landed on its template spot
