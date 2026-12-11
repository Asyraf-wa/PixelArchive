"""Deterministic OCR for tests: a picture with both very dark and very light areas "reads"
as one line of text in the middle. Flat colours read as nothing. No binary needed."""

import numpy as np

from pixelarchive.analysis.base import AnalysisResult, ImageInput, TextOut

TEXT = "SELAMAT DATANG KE PANTAI CENANG"


class FakeOCR:
    module = "ocr"
    provider = "fake"
    model = "fake-contrast-reader"
    model_version = "1"
    requires: tuple[str, ...] = ()
    sources = ("access", "thumb_m")

    def __init__(self, min_confidence: float = 0.6, **_: object) -> None:
        self.min_confidence = min_confidence

    def load(self, device: str) -> None:
        pass

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        out = []
        for item in batch:
            grey = item.pixels.astype(np.float32).mean(axis=2)
            dark = float((grey < 60).mean())
            light = float((grey > 200).mean())
            texts = []
            if dark > 0.002 and light > 0.2:
                texts.append(TextOut(TEXT, (0.1, 0.4, 0.8, 0.2), 0.91))
            out.append(AnalysisResult(texts=texts))
        return out
