"""A fake face finder for tests: one face in any clearly coloured picture, with an identity
vector made from the colour, so pictures of the same colour are "the same person"."""

import numpy as np

from pixelarchive.analysis.base import AnalysisResult, FaceOut, ImageInput, normalize

DIM = 128


class FakeFaces:
    module = "faces"
    provider = "fake"
    model = "fake-faces"
    model_version = "1"
    requires: tuple[str, ...] = ()

    def __init__(self, **_: object) -> None:
        pass

    def load(self, device: str) -> None:
        pass

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        out = []
        for item in batch:
            mean = item.pixels.reshape(-1, 3).mean(axis=0)
            if float(mean.max() - mean.min()) < 40:  # grey: nobody there
                out.append(AnalysisResult())
                continue
            vec = np.zeros(DIM, dtype=np.float32)
            vec[:3] = mean - 128
            face = FaceOut(
                bbox=(0.3, 0.2, 0.3, 0.4),
                landmarks=(0.4, 0.3, 0.5, 0.3, 0.45, 0.4, 0.4, 0.5, 0.5, 0.5),
                confidence=0.95,
                embedding=normalize(vec),
            )
            out.append(AnalysisResult(faces=[face]))
        return out
