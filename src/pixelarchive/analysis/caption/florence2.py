"""Captions with Florence-2 base (MIT): a short and a detailed English caption per photo.

Needs the `ai` extra. About 0.5 GB of weights; a few seconds per photo on a CPU. Florence-2
writes English only; the analysis service adds translations (analysis/translate/).
"""

import re
from pathlib import Path
from typing import Any

import structlog
import torch
from transformers import AutoProcessor, Florence2ForConditionalGeneration

from pixelarchive.analysis import hf
from pixelarchive.analysis.base import AnalysisResult, CaptionOut, ImageInput

log = structlog.get_logger()
DEFAULT_MODEL = "florence-community/Florence-2-base"
# kind -> (Florence task prompt, longest caption in tokens)
TASKS = {"short": ("<CAPTION>", 40), "detailed": ("<DETAILED_CAPTION>", 120)}
BEAMS = 3
SPECIAL = re.compile(r"</?s>|<pad>|<unk>")


def _clean(text: str) -> str:
    """Drop any special token left over and tidy spaces."""
    return " ".join(SPECIAL.sub(" ", text).split())


class Florence2Captioner:
    module = "caption"
    provider = "florence2"
    model_version = "2"  # 2: padding tokens removed from batched captions
    requires: tuple[str, ...] = ()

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
            AutoProcessor,
            Florence2ForConditionalGeneration,
            self.model,
            self.cache_dir,
            self._device,
        )

    @torch.inference_mode()
    def _caption(self, images: list[Any], task: str, max_tokens: int) -> list[str]:
        inputs = self._processor(text=[task] * len(images), images=images, return_tensors="pt").to(
            self._device
        )
        generated = self._model.generate(
            input_ids=inputs["input_ids"],
            pixel_values=inputs["pixel_values"],
            max_new_tokens=max_tokens,
            num_beams=BEAMS,
            do_sample=False,
        )
        texts = self._processor.batch_decode(generated, skip_special_tokens=False)
        pad = self._processor.tokenizer.pad_token or "<pad>"
        out = []
        for text, px in zip(texts, images, strict=True):
            text = text.replace(pad, "")  # shorter captions in a batch are padded
            parsed = self._processor.post_process_generation(
                text, task=task, image_size=(int(px.shape[1]), int(px.shape[0]))
            )
            out.append(_clean(str(parsed.get(task, ""))))
        return out

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        images = [item.pixels for item in batch]
        results = [AnalysisResult() for _ in batch]
        for kind, (task, max_tokens) in TASKS.items():
            for result, text in zip(results, self._caption(images, task, max_tokens), strict=True):
                if text:
                    result.captions.append(CaptionOut("en", kind, text))
        return results
