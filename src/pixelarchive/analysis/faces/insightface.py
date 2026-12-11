"""Faces with InsightFace models: SCRFD finds faces and five landmarks, ArcFace turns each
aligned face into a 512-d identity vector. Run with onnxruntime directly (the `insightface`
extra), so the `insightface` package and its build step are not needed.

LICENCE: the InsightFace model weights are for **non-commercial research use only**. This
provider is never a default (AGENTS.md rule 2): it is chosen with
`analysis.faces_provider = "insightface"` and logs a warning when loaded. The code here is
ours (MIT); the weights are downloaded by the user's server from the InsightFace release.

Packs: buffalo_l (SCRFD-10G + ArcFace R50, about 280 MB download, most accurate) or
buffalo_s (SCRFD-500M + MobileFaceNet, about 120 MB). Weights download once into
`analysis.model_dir`; later loads stay offline. Face data never leaves the machine.
"""

import zipfile
from pathlib import Path
from typing import Any

import cv2
import httpx
import numpy as np
import numpy.typing as npt
import structlog

from pixelarchive.analysis.base import AnalysisResult, FaceOut, ImageInput, normalize
from pixelarchive.analysis.faces.sface import MAX_FACES, _merge

log = structlog.get_logger()
RELEASE = "https://github.com/deepinsight/insightface/releases/download/v0.7/{pack}.zip"
PACKS = {
    "buffalo_l": ("det_10g.onnx", "w600k_r50.onnx"),
    "buffalo_s": ("det_500m.onnx", "w600k_mbf.onnx"),
}
DEFAULT_MODEL = "buffalo_l"
LICENCE = "InsightFace model weights: non-commercial research use only"
# SCRFD sees a square input; a big face close to the camera and small faces in a group photo
# are found at different sizes, so two passes, merged like the SFace provider does.
SCALES = (640, 1280)
STRIDES = (8, 16, 32)
ANCHORS = 2  # per position in the SCRFD models above
NMS = 0.4
# Where ArcFace expects the eyes, nose and mouth corners in its 112 x 112 input.
ARCFACE_POINTS = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)

Array = npt.NDArray[np.float32]


def pack_files(model: str) -> tuple[str, tuple[str, str]]:
    """The pack to use for `model` and its detector and recognizer files. The config label
    of another provider (the SFace default) falls back to buffalo_l."""
    pack = model if model in PACKS else DEFAULT_MODEL
    return pack, PACKS[pack]


def _weights(pack: str, files: tuple[str, str], cache_dir: Path | None) -> tuple[Path, Path]:
    root = (cache_dir or Path.home() / ".cache" / "pixelarchive") / "insightface" / pack
    det, rec = root / files[0], root / files[1]
    if det.is_file() and rec.is_file():
        return det, rec
    root.mkdir(parents=True, exist_ok=True)
    url = RELEASE.format(pack=pack)
    part = root / f"{pack}.zip.part"
    log.warning("analyzer.download", model=pack, url=url, licence=LICENCE)
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with part.open("wb") as out:
            for chunk in r.iter_bytes(1 << 20):
                out.write(chunk)
    with zipfile.ZipFile(part) as z:
        for name in z.namelist():
            base = name.rsplit("/", 1)[-1]
            if base in files:  # only the two models we use, never a path from the zip
                (root / base).write_bytes(z.read(name))
    part.unlink(missing_ok=True)
    if not (det.is_file() and rec.is_file()):
        raise RuntimeError(f"{pack}.zip did not hold {files}")
    return det, rec


def distance2bbox(centres: Array, d: Array) -> Array:
    """SCRFD box offsets (left, top, right, bottom from the anchor centre) to x1, y1, x2, y2."""
    return np.stack(
        [
            centres[:, 0] - d[:, 0],
            centres[:, 1] - d[:, 1],
            centres[:, 0] + d[:, 2],
            centres[:, 1] + d[:, 3],
        ],
        axis=-1,
    )


def distance2kps(centres: Array, d: Array) -> Array:
    """SCRFD landmark offsets to five x, y points per face: shape (n, 5, 2)."""
    xs = centres[:, 0:1] + d[:, 0::2]
    ys = centres[:, 1:2] + d[:, 1::2]
    return np.stack([xs, ys], axis=-1)


def nms(boxes: Array, scores: Array, threshold: float = NMS) -> list[int]:
    """Indices kept by greedy non-maximum suppression, best first."""
    x1, y1, x2, y2 = boxes.T
    areas = (x2 - x1) * (y2 - y1)
    order = list(np.argsort(-scores))
    keep: list[int] = []
    while order:
        i = int(order.pop(0))
        keep.append(i)
        rest = np.array(order, dtype=np.int64)
        if rest.size == 0:
            break
        w = np.maximum(0.0, np.minimum(x2[i], x2[rest]) - np.maximum(x1[i], x1[rest]))
        h = np.maximum(0.0, np.minimum(y2[i], y2[rest]) - np.maximum(y1[i], y1[rest]))
        overlap = w * h / (areas[i] + areas[rest] - w * h)
        order = [int(j) for j, o in zip(rest, overlap, strict=True) if o <= threshold]
    return keep


def align(bgr: np.ndarray, points: Array) -> np.ndarray:
    """The face warped so its landmarks sit where ArcFace expects them (112 x 112)."""
    matrix, _ = cv2.estimateAffinePartial2D(points, ARCFACE_POINTS, method=cv2.LMEDS)
    return cv2.warpAffine(bgr, matrix, (112, 112), borderValue=0.0)


class InsightFaces:
    module = "faces"
    provider = "insightface"
    model_version = "1"
    requires: tuple[str, ...] = ()
    sources = ("access", "thumb_m")

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        cache_dir: Path | None = None,
        min_confidence: float = 0.8,
        min_size: int = 24,
        **_: object,
    ):
        self.pack, self.files = pack_files(model)
        self.model = self.pack
        self.cache_dir = cache_dir
        self.min_confidence = min_confidence
        self.min_size = min_size
        self._det: Any = None
        self._rec: Any = None

    def load(self, device: str) -> None:
        if self._det is not None:
            return
        import onnxruntime as ort  # the `insightface` extra; not a core import (rule 9)

        log.warning("analyzer.licence", provider=self.provider, model=self.pack, note=LICENCE)
        det, rec = _weights(self.pack, self.files, self.cache_dir)
        providers = ["CPUExecutionProvider"]
        if device != "cpu" and "CUDAExecutionProvider" in ort.get_available_providers():
            providers.insert(0, "CUDAExecutionProvider")
        log.info("analyzer.load", provider=self.provider, model=self.pack, device=providers[0])
        options = ort.SessionOptions()
        # SCRFD's outputs are sized by the input; onnxruntime warns about it on every image.
        options.log_severity_level = 3
        self._det = ort.InferenceSession(str(det), options, providers=providers)
        self._rec = ort.InferenceSession(str(rec), options, providers=providers)

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        return [AnalysisResult(faces=self._faces(item.pixels)) for item in batch]

    def _faces(self, pixels: np.ndarray) -> list[FaceOut]:
        bgr = np.ascontiguousarray(pixels[:, :, ::-1])
        found: list[FaceOut] = []
        for side in SCALES:
            found.extend(self._detect(bgr, side))
        return _merge(found)[:MAX_FACES]

    def _detect(self, bgr: np.ndarray, side: int) -> list[FaceOut]:
        h, w = bgr.shape[:2]
        scale = min(side / w, side / h)
        rw, rh = max(1, round(w * scale)), max(1, round(h * scale))
        board = np.zeros((side, side, 3), dtype=np.uint8)  # padded right and below
        board[:rh, :rw] = cv2.resize(bgr, (rw, rh), interpolation=cv2.INTER_AREA)
        blob = cv2.dnn.blobFromImage(board, 1 / 128, (side, side), (127.5,) * 3, swapRB=True)
        outs = self._det.run(None, {self._det.get_inputs()[0].name: blob})
        boxes, points, scores = self._decode(outs, side)
        out = []
        for i in nms(boxes, scores):
            x1, y1, x2, y2 = (float(v) / scale for v in boxes[i])
            x1, y1, x2, y2 = max(x1, 0.0), max(y1, 0.0), min(x2, float(w)), min(y2, float(h))
            if min(x2 - x1, y2 - y1) < self.min_size:
                continue
            marks = points[i] / scale
            vector = self._embed(bgr, marks)
            out.append(
                FaceOut(
                    bbox=(x1 / w, y1 / h, (x2 - x1) / w, (y2 - y1) / h),
                    landmarks=tuple(
                        round(float(v) / (w if j % 2 == 0 else h), 5)
                        for j, v in enumerate(marks.reshape(-1))
                    ),
                    confidence=round(float(scores[i]), 4),
                    embedding=vector,
                )
            )
        return out

    def _decode(self, outs: list[np.ndarray], side: int) -> tuple[Array, Array, Array]:
        """SCRFD outputs (scores, boxes, landmarks per stride) to boxes above the bar."""
        boxes, points, scores = [], [], []
        n = len(STRIDES)
        for k, stride in enumerate(STRIDES):
            score = outs[k].reshape(-1)
            box = outs[k + n].reshape(-1, 4) * stride
            kps = outs[k + 2 * n].reshape(-1, 10) * stride
            cells = side // stride
            ys, xs = np.mgrid[:cells, :cells]
            grid = np.stack([xs, ys], axis=-1).astype(np.float32)
            centres = np.repeat((grid * stride).reshape(-1, 2), ANCHORS, axis=0)
            keep = score >= self.min_confidence
            boxes.append(distance2bbox(centres[keep], box[keep]))
            points.append(distance2kps(centres[keep], kps[keep]))
            scores.append(score[keep])
        return (
            np.concatenate(boxes).astype(np.float32),
            np.concatenate(points).astype(np.float32),
            np.concatenate(scores).astype(np.float32),
        )

    def _embed(self, bgr: np.ndarray, points: Array) -> Array:
        face = align(bgr, points.astype(np.float32))
        blob = cv2.dnn.blobFromImage(face, 1 / 127.5, (112, 112), (127.5,) * 3, swapRB=True)
        vector = self._rec.run(None, {self._rec.get_inputs()[0].name: blob})[0]
        return normalize(np.asarray(vector, dtype=np.float32).reshape(-1))
