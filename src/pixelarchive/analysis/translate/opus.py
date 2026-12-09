"""Translation with Helsinki-NLP OPUS-MT (Marian, Apache-2.0). The default model,
opus-mt-en-mul, turns English into many languages, Malay among them; the target is chosen
with a `>>lang<<` token at the start of each sentence.

Needs the `ai` extra. About 300 MB of weights; a caption takes well under a second on a CPU.
"""

import re
from pathlib import Path
from typing import Any

import structlog
import torch
from transformers import MarianMTModel, MarianTokenizer

from pixelarchive.analysis import hf

log = structlog.get_logger()
DEFAULT_MODEL = "Helsinki-NLP/opus-mt-en-mul"
# Our language codes -> the model's target tokens. The model card lists zsm_Latn, but the
# tokenizer only knows zlm_Latn for Malay; an unknown token silently gives mixed-language text.
TARGETS = {"ms": "zlm_Latn"}
BEAMS = 4
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class OpusTranslator:
    provider = "opus"

    def __init__(self, model: str = DEFAULT_MODEL, cache_dir: Path | None = None, **_: object):
        self.model = model
        self.cache_dir = cache_dir
        self._model: Any = None
        self._tokenizer: Any = None
        self._device = "cpu"

    def load(self, device: str) -> None:
        if self._model is not None:
            return
        self._device = hf.pick_device(device)
        log.info("translator.load", provider=self.provider, model=self.model, device=self._device)
        self._tokenizer, self._model = hf.load(
            MarianTokenizer, MarianMTModel, self.model, self.cache_dir, self._device
        )

    @torch.inference_mode()
    def translate(self, texts: list[str], target: str) -> list[str]:
        if not texts:
            return []
        token = TARGETS.get(target, target)
        if f">>{token}<<" not in self._tokenizer.supported_language_codes:
            raise ValueError(f"{self.model} cannot translate into {target!r} ({token})")
        # Sentence by sentence: given a paragraph, Marian models tend to drop sentences.
        parts = [SENTENCE_END.split(text.strip()) for text in texts]
        flat = [p for sentences in parts for p in sentences if p]
        prefixed = [f">>{token}<< {p}" for p in flat]
        inputs = self._tokenizer(prefixed, return_tensors="pt", padding=True, truncation=True)
        out = self._model.generate(
            **inputs.to(self._device), num_beams=BEAMS, max_new_tokens=256, do_sample=False
        )
        done = iter(
            " ".join(x.split()) for x in self._tokenizer.batch_decode(out, skip_special_tokens=True)
        )
        return [" ".join(next(done) for p in sentences if p) for sentences in parts]
