"""SigLIP 2 image/text embeddings (Apache-2.0, multilingual incl. Malay).

Needs the `ai` extra (torch, transformers). Weights come from the Hugging Face hub on first
load and are cached under the library (`analysis.model_dir`), so they download once.
"""

from pathlib import Path
from typing import Any

import numpy as np
import structlog
import torch
from transformers import AutoModel, AutoProcessor

from pixelarchive.analysis import hf
from pixelarchive.analysis.base import AnalysisResult, ImageInput, Vector, normalize

log = structlog.get_logger()
DEFAULT_MODEL = "google/siglip2-base-patch16-224"
TEXT_LENGTH = 64  # SigLIP 2 was trained with 64 text tokens, padded to that length


def _features(out: Any) -> torch.Tensor:
    # Newer transformers return a model output object instead of a bare tensor.
    if isinstance(out, torch.Tensor):
        return out
    return out.pooler_output  # type: ignore[no-any-return]


class SigLIP2Embedder:
    module = "embed"
    provider = "siglip2"
    model_version = "1"
    requires: tuple[str, ...] = ()
    # Text-to-image similarity below this is noise for this model (see search.min_text_score).
    text_score_floor = 0.06

    def __init__(self, model: str = DEFAULT_MODEL, cache_dir: Path | None = None, **_: object):
        self.model = model
        self.cache_dir = cache_dir
        self._model: Any = None
        self._processor: Any = None
        self._device = "cpu"

    def load(self, device: str) -> None:
        if self._model is not None:
            return
        self._device = hf.pick_device(device)
        log.info("analyzer.load", provider=self.provider, model=self.model, device=self._device)
        self._processor, self._model = hf.load(
            AutoProcessor, AutoModel, self.model, self.cache_dir, self._device
        )

    @torch.inference_mode()
    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        inputs = self._processor(images=[item.pixels for item in batch], return_tensors="pt")
        feats = _features(self._model.get_image_features(**inputs.to(self._device)))
        return [AnalysisResult(embedding=normalize(row)) for row in feats.float().cpu().numpy()]

    @torch.inference_mode()
    def embed_text(self, texts: list[str]) -> list[Vector]:
        inputs = self._processor(
            text=[t.lower() for t in texts],  # SigLIP 2 expects lower-case text
            padding="max_length",
            max_length=TEXT_LENGTH,
            truncation=True,
            return_tensors="pt",
        )
        feats = _features(self._model.get_text_features(**inputs.to(self._device)))
        return [normalize(row) for row in np.asarray(feats.float().cpu().numpy())]
