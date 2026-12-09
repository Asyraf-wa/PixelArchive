"""Deterministic embeddings for tests: no model, no downloads.

Images map to a vector built from their average colour and a coarse 4x4 layout, so the same
picture gives the same vector and similar pictures land close together. Text maps through a
small colour vocabulary ("red", "merah", …), enough to test hybrid search end to end.
"""

import hashlib

import numpy as np

from pixelarchive.analysis.base import AnalysisResult, ImageInput, Vector, normalize

DIM = 64
COLOURS = {
    "red": (1.0, 0.0, 0.0),
    "merah": (1.0, 0.0, 0.0),
    "green": (0.0, 1.0, 0.0),
    "hijau": (0.0, 1.0, 0.0),
    "blue": (0.0, 0.0, 1.0),
    "biru": (0.0, 0.0, 1.0),
}


def _base(rgb: tuple[float, float, float]) -> Vector:
    v = np.zeros(DIM, dtype=np.float32)
    v[:3] = rgb
    return v


class FakeEmbedder:
    module = "embed"
    provider = "fake"
    model = "fake-colour-64"
    model_version = "1"
    requires: tuple[str, ...] = ()
    # Text-to-image similarity below this is noise for this model (see search.min_text_score).
    text_score_floor = 0.5

    def __init__(self, **_: object) -> None:
        self.loaded = False

    def load(self, device: str) -> None:
        self.loaded = True

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        out = []
        for item in batch:
            px = item.pixels.astype(np.float32) / 255.0
            mean = px.reshape(-1, 3).mean(axis=0)
            v = _base((float(mean[0]), float(mean[1]), float(mean[2])))
            h, w = px.shape[:2]
            cells = [
                px[i * h // 4 : (i + 1) * h // 4, j * w // 4 : (j + 1) * w // 4].mean()
                for i in range(4)
                for j in range(4)
            ]
            v[3:19] = np.asarray(cells, dtype=np.float32) * 0.3
            out.append(AnalysisResult(embedding=normalize(v)))
        return out

    def embed_text(self, texts: list[str]) -> list[Vector]:
        out = []
        for text in texts:
            words = text.lower().split()
            hits = [COLOURS[w] for w in words if w in COLOURS]
            if hits:
                v = _base(tuple(float(x) for x in np.mean(hits, axis=0)))  # type: ignore[arg-type]
            else:  # unknown words: a fixed pseudo-random direction, far from every colour
                seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], "big")
                v = np.random.default_rng(seed).normal(size=DIM).astype(np.float32)
                v[:3] = 0
            out.append(normalize(v))
        return out
