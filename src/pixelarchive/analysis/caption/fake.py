"""Deterministic captions for tests: names the average colour. No model, no downloads."""

import numpy as np

from pixelarchive.analysis.base import AnalysisResult, CaptionOut, ImageInput

NAMES = ("red", "green", "blue")


class FakeCaptioner:
    module = "caption"
    provider = "fake"
    model = "fake-colour-captions"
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
            colour = NAMES[int(np.argmax(mean))]
            out.append(
                AnalysisResult(
                    captions=[
                        CaptionOut("en", "short", f"a mostly {colour} picture"),
                        CaptionOut(
                            "en",
                            "detailed",
                            f"The picture is mostly {colour}, with no clear subject.",
                        ),
                    ]
                )
            )
        return out
