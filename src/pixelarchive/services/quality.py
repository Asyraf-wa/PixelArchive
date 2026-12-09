"""Quality scores: sharpness and exposure from pixels, plus an aesthetic score read from the
image embedding (how much closer it sits to "a beautiful photo" than to "a bad snapshot").

Used for the "keep best" pick among duplicates and the quality filter.
"""

import math
import uuid
from collections.abc import Iterable

import numpy as np
import numpy.typing as npt
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.analysis.base import TextEmbedder, normalize
from pixelarchive.db.models import Analysis, QualityScore

GOOD = 0.65  # score at or over this: "good"
LOW = 0.4  # score under this: "low" (blurry, badly exposed or dull)

POSITIVE = (
    "a beautiful, well composed photograph",
    "a sharp, high quality photo",
    "gambar yang cantik dan tajam",
)
NEGATIVE = (
    "a blurry, badly composed snapshot",
    "a dark, low quality photo",
    "gambar kabur dan gelap",
)
# Differences of SigLIP similarities are small (about ±0.05); this spreads them over 0-1.
AESTHETIC_SPREAD = 40.0

_directions: dict[str, npt.NDArray[np.float32]] = {}


def direction(embedder: TextEmbedder) -> npt.NDArray[np.float32]:
    """Unit vector from "bad snapshot" to "beautiful photo" in the embedder's space."""
    cached = _directions.get(embedder.model)
    if cached is None:
        vecs = embedder.embed_text([*POSITIVE, *NEGATIVE])
        pos = np.mean(vecs[: len(POSITIVE)], axis=0)
        neg = np.mean(vecs[len(POSITIVE) :], axis=0)
        cached = _directions[embedder.model] = normalize(pos - neg)
    return cached


def aesthetic(vector: npt.ArrayLike, toward: npt.NDArray[np.float32]) -> float:
    raw = float(np.asarray(vector, dtype=np.float32) @ toward)
    return round(1.0 / (1.0 + math.exp(-raw * AESTHETIC_SPREAD)), 4)


def combine(sharpness: float, exposure: float, aesthetic_score: float | None) -> float:
    """One 0-1 score. Blur and bad exposure weigh most: they are faults, taste is not."""
    if aesthetic_score is None:
        return round(0.6 * sharpness + 0.4 * exposure, 4)
    return round(0.5 * sharpness + 0.3 * exposure + 0.2 * aesthetic_score, 4)


def current(s: Session, asset_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, QualityScore]:
    ids = list(asset_ids)
    if not ids:
        return {}
    rows = s.scalars(
        select(QualityScore)
        .join(Analysis, Analysis.id == QualityScore.analysis_id)
        .where(QualityScore.asset_id.in_(ids), Analysis.is_current)
    )
    return {q.asset_id: q for q in rows}


def label(score: float) -> str:
    return "good" if score >= GOOD else "low" if score < LOW else "fair"
