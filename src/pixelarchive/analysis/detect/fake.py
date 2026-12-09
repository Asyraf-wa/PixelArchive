"""Deterministic object detector for tests: a picture whose average colour is clearly one
channel "contains" one object in the middle. No model, no downloads."""

import numpy as np

from pixelarchive.analysis.base import (
    AnalysisResult,
    DetectionOut,
    ImageInput,
    tags_from_detections,
)

# One COCO label per dominant channel, so the Malay names are exercised too.
LABELS = ("apple", "broccoli", "boat")


class FakeDetector:
    module = "detect"
    provider = "fake"
    model = "fake-colour-detector"
    model_version = "1"
    requires: tuple[str, ...] = ()

    def __init__(self, min_confidence: float = 0.5, **_: object) -> None:
        self.min_confidence = min_confidence

    def load(self, device: str) -> None:
        pass

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        out = []
        for item in batch:
            mean = item.pixels.reshape(-1, 3).astype(np.float32).mean(axis=0) / 255.0
            top = int(np.argmax(mean))
            confidence = float(mean[top] - np.sort(mean)[-2])  # how clearly one colour wins
            found = []
            if confidence >= self.min_confidence:
                found.append(
                    DetectionOut(LABELS[top], (0.25, 0.25, 0.5, 0.5), round(confidence, 4))
                )
            out.append(AnalysisResult(detections=found, tags=tags_from_detections(found)))
        return out
