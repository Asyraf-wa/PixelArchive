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


@dataclass(frozen=True)
class CaptionOut:
    lang: str  # "en", "ms", …
    kind: str  # "short" | "detailed"
    text: str


@dataclass(frozen=True)
class DetectionOut:
    label: str  # the model's English label
    bbox: tuple[float, float, float, float]  # x, y, width, height as fractions of the image
    confidence: float


@dataclass(frozen=True)
class TextOut:
    """A line of text read from the image."""

    text: str
    bbox: tuple[float, float, float, float]  # x, y, width, height as fractions of the image
    confidence: float  # 0-1


@dataclass(frozen=True)
class FaceOut:
    """A face: where it is and a unit-length identity vector (never leaves the machine)."""

    bbox: tuple[float, float, float, float]  # x, y, width, height as fractions of the image
    landmarks: tuple[float, ...]  # eyes, nose, mouth corners: 5 x/y pairs as fractions
    confidence: float
    embedding: Vector


@dataclass(frozen=True)
class TagOut:
    name: str  # lower case; English for model labels (translated for display and search)
    confidence: float
    lang: str = "en"


@dataclass(frozen=True)
class QualityOut:
    """Technical quality, each 0-1 (higher is better); `details` keeps the raw measurements."""

    sharpness: float
    exposure: float
    details: dict[str, float] = field(default_factory=dict)


@dataclass
class AnalysisResult:
    """What one analyzer found in one image; each module fills its own parts."""

    embedding: Vector | None = None
    captions: list[CaptionOut] = field(default_factory=list)
    detections: list[DetectionOut] = field(default_factory=list)
    tags: list[TagOut] = field(default_factory=list)
    quality: QualityOut | None = None
    texts: list[TextOut] = field(default_factory=list)
    faces: list[FaceOut] = field(default_factory=list)
    extra: dict[str, object] = field(default_factory=dict)


class AnalyzerUnavailable(RuntimeError):
    """The provider's libraries or weights are missing (e.g. the `ai` extra is not installed)."""


@runtime_checkable
class Analyzer(Protocol):
    module: str  # "embed", "detect", "caption", ...
    provider: str  # "siglip2", "fake", ...
    model: str  # model id, e.g. "google/siglip2-base-patch16-224"
    model_version: str  # bump when outputs change for the same model id
    requires: tuple[str, ...]  # modules that must run first

    def load(self, device: str) -> None: ...

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]: ...


@runtime_checkable
class Translator(Protocol):
    """Translates short English texts (captions) into another language."""

    provider: str
    model: str

    def load(self, device: str) -> None: ...

    def translate(self, texts: list[str], target: str) -> list[str]: ...


@runtime_checkable
class TextEmbedder(Protocol):
    """Embedding analyzers that can also embed search text into the same space."""

    model: str

    def load(self, device: str) -> None: ...

    def embed_text(self, texts: list[str]) -> list[Vector]: ...


def iou(a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]) -> float:
    """Overlap of two x, y, w, h boxes: intersection over union, 0-1."""
    ix = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def normalize(v: npt.ArrayLike) -> Vector:
    arr = np.asarray(v, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 0 else arr


def tags_from_detections(found: list[DetectionOut]) -> list[TagOut]:
    """One tag per label, with the best confidence it was seen at."""
    from pixelarchive.analysis.labels import canonical

    best: dict[str, float] = {}
    for d in found:
        name = canonical(d.label)
        best[name] = max(best.get(name, 0.0), d.confidence)
    return [TagOut(name, round(c, 4)) for name, c in sorted(best.items())]
