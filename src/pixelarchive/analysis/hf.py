"""Loading Hugging Face models for analyzers. Imported only by analyzer modules (rule 9).

Cached weights load without touching the network (works offline and tells no one which model
runs here); only the first load downloads, into `analysis.model_dir`.
"""

from pathlib import Path
from typing import Any

import structlog
import torch
from huggingface_hub import try_to_load_from_cache

log = structlog.get_logger()


def pick_device(device: str) -> str:
    if device == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    return device


def load(
    processor_cls: Any, model_cls: Any, model_id: str, cache_dir: Path | None, device: str
) -> tuple[Any, Any]:
    """(processor, model) moved to `device`, in eval mode."""
    cache = str(cache_dir) if cache_dir else None

    def fetch(local_only: bool) -> tuple[Any, Any]:
        processor = processor_cls.from_pretrained(
            model_id, cache_dir=cache, local_files_only=local_only
        )
        model = model_cls.from_pretrained(model_id, cache_dir=cache, local_files_only=local_only)
        return processor, model

    if is_cached(model_id, cache):
        processor, model = fetch(local_only=True)
    else:
        log.info("analyzer.download", model=model_id, cache=cache)
        processor, model = fetch(local_only=False)
    return processor, model.to(device).eval()


def is_cached(model_id: str, cache: str | None) -> bool:
    """Whether the model was downloaded before. Asking the cache (not trying a load) avoids
    loaders that fail in their own ways when files are missing."""
    found = try_to_load_from_cache(model_id, "config.json", cache_dir=cache)
    return isinstance(found, str)
