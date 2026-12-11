"""Find analyzer classes by "<module>.<provider>".

Built-in providers are listed here; third parties add their own through the
`pixelarchive.analyzers` entry point group without forking (docs/ARCHITECTURE.md §8).
"""

from collections.abc import Callable
from importlib import import_module
from importlib.metadata import entry_points
from typing import cast

from pixelarchive.analysis.base import Analyzer, AnalyzerUnavailable, Translator

BUILTIN = {
    "embed.fake": "pixelarchive.analysis.embed.fake:FakeEmbedder",
    "embed.siglip2": "pixelarchive.analysis.embed.siglip2:SigLIP2Embedder",
    "detect.fake": "pixelarchive.analysis.detect.fake:FakeDetector",
    "detect.rtdetr": "pixelarchive.analysis.detect.rtdetr:RTDetrDetector",
    "caption.fake": "pixelarchive.analysis.caption.fake:FakeCaptioner",
    "caption.florence2": "pixelarchive.analysis.caption.florence2:Florence2Captioner",
    "ocr.fake": "pixelarchive.analysis.ocr.fake:FakeOCR",
    "ocr.tesseract": "pixelarchive.analysis.ocr.tesseract:TesseractOCR",
    "faces.fake": "pixelarchive.analysis.faces.fake:FakeFaces",
    "faces.sface": "pixelarchive.analysis.faces.sface:SFaceFaces",
    # Non-commercial weights: optional only, never a default (AGENTS.md rule 2, ADR 0012).
    "faces.insightface": "pixelarchive.analysis.faces.insightface:InsightFaces",
    "quality.basic": "pixelarchive.analysis.quality.basic:BasicQuality",
    "translate.fake": "pixelarchive.analysis.translate.fake:FakeTranslator",
    "translate.opus": "pixelarchive.analysis.translate.opus:OpusTranslator",
}
GROUP = "pixelarchive.analyzers"


def available() -> dict[str, str]:
    found = dict(BUILTIN)
    for ep in entry_points(group=GROUP):
        found.setdefault(ep.name, ep.value)
    return found


def _load_class(target: str) -> Callable[..., Analyzer]:
    module_name, _, attr = target.partition(":")
    try:
        module = import_module(module_name)
    except ImportError as e:  # the provider's extra is not installed
        raise AnalyzerUnavailable(f"{target}: {e}") from e
    cls: Callable[..., Analyzer] = getattr(module, attr)
    return cls


def create_translator(name: str, **options: object) -> Translator:
    target = available().get(name)
    if target is None:
        raise KeyError(f"unknown translator {name!r}")
    return cast(Translator, _load_class(target)(**options))


def create(name: str, **options: object) -> Analyzer:
    """A new, not yet loaded analyzer. `options` go to the provider's constructor."""
    target = available().get(name)
    if target is None:
        raise KeyError(f"unknown analyzer {name!r}; known: {', '.join(sorted(available()))}")
    return _load_class(target)(**options)
