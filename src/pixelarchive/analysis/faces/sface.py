"""Faces with OpenCV Zoo models: YuNet finds faces and five landmarks (MIT), SFace turns each
aligned face into a 128-d identity vector (Apache-2.0). Needs the `faces` extra.

Weights (about 37 MB) download once into `analysis.model_dir`; later loads stay offline.
Face data never leaves the machine (AGENTS.md rule 8).
"""

from pathlib import Path
from typing import Any

import cv2
import numpy as np
import structlog
from huggingface_hub import hf_hub_download, try_to_load_from_cache

from pixelarchive.analysis.base import AnalysisResult, FaceOut, ImageInput, iou, normalize

log = structlog.get_logger()
DEFAULT_MODEL = "yunet-2023mar+sface-2021dec"
DETECTOR = ("opencv/face_detection_yunet", "face_detection_yunet_2023mar.onnx")
RECOGNIZER = ("opencv/face_recognition_sface", "face_recognition_sface_2021dec.onnx")
# YuNet finds faces of roughly 10-300 px in its input. One pass at 1920 px finds small faces
# in group photos but misses big ones close to the camera (a real case: 42% of the width at
# 0.71 confidence, 0.94 at 960 px). So two passes, merged.
SCALES = (1920, 960)
OVERLAP = 0.4  # boxes overlapping more than this (IoU) are the same face
MAX_FACES = 100


def _weights(repo: str, filename: str, cache_dir: Path | None) -> str:
    cache = str(cache_dir) if cache_dir else None
    found = try_to_load_from_cache(repo, filename, cache_dir=cache)
    if isinstance(found, str):
        return found
    log.info("analyzer.download", model=f"{repo}/{filename}", cache=cache)
    return hf_hub_download(repo, filename, cache_dir=cache)


class SFaceFaces:
    module = "faces"
    provider = "sface"
    model_version = "2"  # 2: two-scale detection (finds faces close to the camera)
    requires: tuple[str, ...] = ()
    sources = ("access", "thumb_m")  # small faces need the larger copy

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        cache_dir: Path | None = None,
        min_confidence: float = 0.8,
        min_size: int = 24,
        **_: object,
    ):
        self.model = model
        self.cache_dir = cache_dir
        self.min_confidence = min_confidence
        self.min_size = min_size
        self._detector: Any = None
        self._recognizer: Any = None

    def load(self, device: str) -> None:
        if self._detector is not None:
            return
        log.info("analyzer.load", provider=self.provider, model=self.model, device="cpu")
        det = _weights(*DETECTOR, self.cache_dir)
        rec = _weights(*RECOGNIZER, self.cache_dir)
        self._detector = cv2.FaceDetectorYN.create(det, "", (320, 320), self.min_confidence, 0.3)
        self._recognizer = cv2.FaceRecognizerSF.create(rec, "")

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        return [AnalysisResult(faces=self._faces(item.pixels)) for item in batch]

    def _faces(self, pixels: np.ndarray) -> list[FaceOut]:
        bgr = np.ascontiguousarray(pixels[:, :, ::-1])  # OpenCV wants BGR
        found: list[FaceOut] = []
        for side in SCALES:
            found.extend(self._detect(bgr, side))
        return _merge(found)[:MAX_FACES]

    def _detect(self, bgr: np.ndarray, side: int) -> list[FaceOut]:
        h, w = bgr.shape[:2]
        scale = min(1.0, side / max(h, w))
        img = bgr
        if scale < 1.0:
            w, h = round(w * scale), round(h * scale)
            img = cv2.resize(bgr, (w, h), interpolation=cv2.INTER_AREA)
        self._detector.setInputSize((w, h))
        _, rows = self._detector.detect(img)
        if rows is None:
            return []
        out = []
        for row in rows:
            x, y, fw, fh = (float(v) for v in row[:4])
            if min(fw, fh) < self.min_size * scale:
                continue
            x0, y0 = max(x, 0.0), max(y, 0.0)
            x1, y1 = min(x + fw, float(w)), min(y + fh, float(h))
            if x1 <= x0 or y1 <= y0:
                continue
            aligned = self._recognizer.alignCrop(img, row)
            vector = normalize(self._recognizer.feature(aligned).flatten())
            marks = tuple(
                round(float(v) / (w if i % 2 == 0 else h), 5) for i, v in enumerate(row[4:14])
            )
            out.append(
                FaceOut(
                    bbox=(x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h),
                    landmarks=marks,
                    confidence=round(float(row[14]), 4),
                    embedding=vector,
                )
            )
        return out


def _merge(faces: list[FaceOut]) -> list[FaceOut]:
    """One face per place: the most confident of boxes that overlap."""
    kept: list[FaceOut] = []
    for f in sorted(faces, key=lambda f: -f.confidence):
        if all(iou(f.bbox, k.bbox) <= OVERLAP for k in kept):
            kept.append(f)
    return kept
