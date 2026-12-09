"""Hybrid search: vector kNN + full-text, fused with Reciprocal Rank Fusion, then filters.

Each hit says why it matched ("looks like …", "file name", "place", …) so people can trust or
correct the result. Without the `ai` extra, search falls back to full-text only.
"""

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import numpy.typing as npt
import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pixelarchive.analysis.base import AnalyzerUnavailable, ImageInput
from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, SearchDoc
from pixelarchive.services.filters import Filters
from pixelarchive.services.search import fulltext, vectors

log = structlog.get_logger()
RRF_K = 60  # standard RRF constant: damps the weight of top ranks
CANDIDATES = 500


@dataclass(frozen=True)
class Reason:
    kind: str  # "visual", "similar", a search_docs field name ("filename", "place", …)
    detail: str = ""
    score: float | None = None


@dataclass
class Hit:
    asset: Asset
    score: float
    reasons: list[Reason] = field(default_factory=list)


@dataclass
class Results:
    hits: list[Hit]
    total: int
    visual: bool  # vector search took part


# -- the shared embedder (one per process, loaded on first use) ---------------------------------

_embedder: dict[tuple[str, str], Any] = {}
_embedder_lock = threading.Lock()


def embedder(settings: Settings) -> Any | None:
    """The loaded embedding analyzer, or None when the `ai` extra is missing."""
    from pixelarchive.services.analysis import make_analyzer  # avoid a cycle at import time

    key = (settings.analysis.embed_provider, settings.analysis.embed_model)
    with _embedder_lock:
        if key in _embedder:
            return _embedder[key]
        try:
            a = make_analyzer(settings, "embed")
            a.load(settings.analysis.device)
        except AnalyzerUnavailable as e:
            log.warning("search.visual_off", error=str(e))
            a = None
        _embedder[key] = a
        return a


def text_floor(emb: Any, settings: Settings) -> float:
    configured = settings.search.min_text_score
    if configured is not None:
        return configured
    return float(getattr(emb, "text_score_floor", 0.0))


# -- fusion and reasons -------------------------------------------------------------------------


def _fuse(*ranked: list[uuid.UUID]) -> dict[uuid.UUID, float]:
    scores: dict[uuid.UUID, float] = {}
    for ids in ranked:
        for rank, aid in enumerate(ids):
            scores[aid] = scores.get(aid, 0.0) + 1.0 / (RRF_K + rank + 1)
    return scores


def _field_reasons(doc: SearchDoc | None, words: list[str]) -> list[Reason]:
    if doc is None or not words:
        return []
    out = []
    for name, value in (doc.fields or {}).items():
        tokens = fulltext.words(value)
        # Same rule as the query: every word whole, the last may be a prefix.
        if any(w in tokens for w in words[:-1]) or any(t.startswith(words[-1]) for t in tokens):
            out.append(Reason(name, value[:120]))
    return out


def _apply(
    s: Session,
    scores: dict[uuid.UUID, float],
    reasons: dict[uuid.UUID, list[Reason]],
    filters: Filters,
    offset: int,
    limit: int,
) -> tuple[list[Hit], int]:
    if not scores:
        return [], 0
    allowed = set(s.scalars(filters.apply(select(Asset.id).where(Asset.id.in_(list(scores))))))
    ordered = sorted(allowed, key=lambda a: (-scores[a], str(a)))  # ties: stable order
    window = ordered[offset : offset + limit]
    assets = {
        a.id: a
        for a in s.scalars(
            select(Asset)
            .where(Asset.id.in_(window))
            .options(selectinload(Asset.files), selectinload(Asset.meta))
        )
    }
    hits = [Hit(assets[a], scores[a], reasons.get(a, [])) for a in window if a in assets]
    return hits, len(ordered)


# -- entry points -------------------------------------------------------------------------------


def search(
    s: Session,
    settings: Settings,
    query: str,
    filters: Filters | None = None,
    *,
    offset: int = 0,
    limit: int = 60,
    emb: Any | None = None,
) -> Results:
    filters = filters or Filters()
    words = fulltext.words(query)
    text_hits = fulltext.search(s, query, k=CANDIDATES)
    emb = emb if emb is not None else (embedder(settings) if words else None)

    vec_hits: list[vectors.Neighbour] = []
    if emb is not None and words:
        [qv] = emb.embed_text([query])
        vec_hits = vectors.nearest(
            s, emb.model, qv, k=CANDIDATES, min_score=text_floor(emb, settings)
        )

    scores = _fuse([h.asset_id for h in text_hits], [n.asset_id for n in vec_hits])
    reasons: dict[uuid.UUID, list[Reason]] = {}
    for n in vec_hits:
        reasons.setdefault(n.asset_id, []).append(Reason("visual", query, n.score))
    if text_hits:
        docs = {
            d.asset_id: d
            for d in s.scalars(
                select(SearchDoc).where(SearchDoc.asset_id.in_([h.asset_id for h in text_hits]))
            )
        }
        for h in text_hits:
            reasons.setdefault(h.asset_id, []).extend(_field_reasons(docs.get(h.asset_id), words))
    hits, total = _apply(s, scores, reasons, filters, offset, limit)
    return Results(hits, total, visual=emb is not None)


def _by_vector(
    s: Session,
    settings: Settings,
    model: str,
    query: npt.NDArray[np.float32],
    filters: Filters,
    *,
    exclude: uuid.UUID | None,
    kind: str,
    offset: int,
    limit: int,
) -> Results:
    found = vectors.nearest(
        s, model, query, k=CANDIDATES, min_score=settings.search.similar_min_score
    )
    found = [n for n in found if n.asset_id != exclude]
    scores = {n.asset_id: n.score for n in found}
    reasons = {n.asset_id: [Reason(kind, "", n.score)] for n in found}
    hits, total = _apply(s, scores, reasons, filters, offset, limit)
    return Results(hits, total, visual=True)


def similar(
    s: Session,
    settings: Settings,
    asset_id: uuid.UUID,
    filters: Filters | None = None,
    *,
    offset: int = 0,
    limit: int = 60,
    model: str | None = None,
) -> Results | None:
    """Photos that look like this one; None when it has no embedding yet."""
    from pixelarchive.services.analysis import make_analyzer

    if model is None:
        try:
            model = make_analyzer(settings, "embed").model
        except AnalyzerUnavailable:
            return None
    v = vectors.current_vector(s, asset_id, model)
    if v is None:
        return None
    return _by_vector(
        s,
        settings,
        model,
        v,
        filters or Filters(),
        exclude=asset_id,
        kind="similar",
        offset=offset,
        limit=limit,
    )


def by_image(
    s: Session,
    settings: Settings,
    pixels: npt.NDArray[np.uint8],
    filters: Filters | None = None,
    *,
    offset: int = 0,
    limit: int = 60,
    emb: Any | None = None,
) -> Results | None:
    """Photos that look like an uploaded picture (not stored). None when search is text-only."""
    emb = emb if emb is not None else embedder(settings)
    if emb is None:
        return None
    [result] = emb.analyze([ImageInput(uuid.UUID(int=0), pixels)])
    return _by_vector(
        s,
        settings,
        emb.model,
        result.embedding,
        filters or Filters(),
        exclude=None,
        kind="similar",
        offset=offset,
        limit=limit,
    )


__all__ = ["Hit", "Reason", "Results", "by_image", "embedder", "search", "similar"]
