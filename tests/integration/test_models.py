"""Real model checks. Slow and they download weights, so they only run when asked:
PIXELARCHIVE_TEST_MODELS=1 pytest -m slow"""

import os
import uuid
from pathlib import Path

import numpy as np
import pytest

from pixelarchive.analysis.base import ImageInput
from pixelarchive.media.pixels import thumbnail_pixels
from tests.fixtures.images import save, solid

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        not os.environ.get("PIXELARCHIVE_TEST_MODELS"), reason="set PIXELARCHIVE_TEST_MODELS=1"
    ),
]


def test_siglip2_embeds_images_and_malay_text(tmp_path: Path) -> None:
    pytest.importorskip("transformers")
    from pixelarchive.analysis.embed.siglip2 import SigLIP2Embedder

    cache = Path(os.environ.get("PIXELARCHIVE_TEST_MODEL_DIR", tmp_path / "models"))
    e = SigLIP2Embedder(cache_dir=cache)
    e.load("cpu")
    red = thumbnail_pixels(save(solid((220, 20, 20)), tmp_path / "r.png").read_bytes())
    green = thumbnail_pixels(save(solid((20, 200, 30)), tmp_path / "g.png").read_bytes())
    [r, g] = e.analyze([ImageInput(uuid.uuid4(), red), ImageInput(uuid.uuid4(), green)])
    assert r.embedding is not None
    assert g.embedding is not None
    assert r.embedding.shape == (768,)
    assert abs(float(np.linalg.norm(r.embedding)) - 1) < 1e-4

    words = ["warna merah", "warna hijau", "a red square", "a green square"]
    t = e.embed_text(words)
    # Each picture is closer to its own colour, in Malay and in English.
    assert float(r.embedding @ t[0]) > float(r.embedding @ t[1])
    assert float(g.embedding @ t[1]) > float(g.embedding @ t[0])
    assert float(r.embedding @ t[2]) > float(r.embedding @ t[3])
