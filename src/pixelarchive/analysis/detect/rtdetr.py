"""Object detection with RT-DETR v2 (Apache-2.0; COCO's 80 objects). Not Ultralytics YOLO,
which is AGPL (AGENTS.md rule 2).

Needs the `ai` extra. About 80 MB of weights; roughly a second per photo on a CPU.
"""

from pathlib import Path
from typing import Any

import structlog
import torch
from transformers import AutoImageProcessor, AutoModelForObjectDetection

from pixelarchive.analysis import hf
from pixelarchive.analysis.base import (
    AnalysisResult,
    DetectionOut,
    ImageInput,
    tags_from_detections,
)
from pixelarchive.analysis.labels import canonical

log = structlog.get_logger()
DEFAULT_MODEL = "PekingU/rtdetr_v2_r18vd"
MAX_OBJECTS = 50


class RTDetrDetector:
    module = "detect"
    provider = "rtdetr"
    model_version = "2"  # 2: current COCO spellings ("potted plant", not "pottedplant")
    requires: tuple[str, ...] = ()

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        cache_dir: Path | None = None,
        min_confidence: float = 0.5,
        **_: object,
    ):
        self.model = model
        self.cache_dir = cache_dir
        self.min_confidence = min_confidence
        self._model: Any = None
        self._processor: Any = None
        self._device = "cpu"

    def load(self, device: str) -> None:
        if self._model is not None:
            return
        self._device = hf.pick_device(device)
        log.info("analyzer.load", provider=self.provider, model=self.model, device=self._device)
        self._processor, self._model = hf.load(
            AutoImageProcessor,
            AutoModelForObjectDetection,
            self.model,
            self.cache_dir,
            self._device,
        )

    @torch.inference_mode()
    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        images = [item.pixels for item in batch]
        sizes = [(int(px.shape[0]), int(px.shape[1])) for px in images]  # height, width
        inputs = self._processor(images=images, return_tensors="pt").to(self._device)
        outputs = self._model(**inputs)
        found = self._processor.post_process_object_detection(
            outputs, target_sizes=torch.tensor(sizes), threshold=self.min_confidence
        )
        names = self._model.config.id2label
        results = []
        for (h, w), r in zip(sizes, found, strict=True):
            dets = []
            for score, label, box in zip(r["scores"], r["labels"], r["boxes"], strict=True):
                x0, y0, x1, y1 = (float(v) for v in box)
                x0, y0 = max(x0, 0.0), max(y0, 0.0)
                x1, y1 = min(x1, float(w)), min(y1, float(h))
                if x1 <= x0 or y1 <= y0:
                    continue
                bbox = (x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h)
                dets.append(
                    DetectionOut(canonical(str(names[int(label)])), bbox, round(float(score), 4))
                )
            dets.sort(key=lambda d: -d.confidence)
            dets = dets[:MAX_OBJECTS]
            results.append(AnalysisResult(detections=dets, tags=tags_from_detections(dets)))
        return results
