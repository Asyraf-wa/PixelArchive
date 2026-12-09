"""The contract every analyzer implements (docs/ARCHITECTURE.md §8).

Analyzers get decoded RGB pixels and return plain numpy/Python results; the analysis service
stores them append-only (ADR 0006). Keep this module free of heavy imports.
"""

import uuid
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

import numpy as np
import numpy.typing as npt

Pixels = npt.NDArray[np.uint8]  # height x width x 3, RGB
Vector = npt.NDArray[np.float32]


@dataclass(frozen=True)
class ImageInput:
    asset_id: uuid.UUID
    pixels: Pixels


@dataclass
class AnalysisResult:
    """What one analyzer found in one image. Later modules add captions, tags, detections."""

    embedding: Vector | None = None
    extra: dict[str, object] = field(default_factory=dict)


class AnalyzerUnavailable(RuntimeError):
    """The provider's libraries or weights are missing (e.g. the `ai` extra is not installed)."""


@runtime_checkable
class Analyzer(Protocol):
    module: str  # "embed", "caption", ...
    provider: str  # "siglip2", "fake", ...
    model: str  # model id, e.g. "google/siglip2-base-patch16-224"
    model_version: str  # bump when outputs change for the same model id
    requires: tuple[str, ...]  # modules that must run first

    def load(self, device: str) -> None: ...

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]: ...


@runtime_checkable
class TextEmbedder(Protocol):
    """Embedding analyzers that can also embed search text into the same space."""

    model: str

    def load(self, device: str) -> None: ...

    def embed_text(self, texts: list[str]) -> list[Vector]: ...


def normalize(v: npt.ArrayLike) -> Vector:
    arr = np.asarray(v, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 0 else arr
