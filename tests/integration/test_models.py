"""Real model checks. Slow and they download weights, so they only run when asked:
PIXELARCHIVE_TEST_MODELS=1 pytest -m slow"""

import itertools
import os
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import pyvips

from pixelarchive.analysis.base import ImageInput
from pixelarchive.media.pixels import thumbnail_pixels
from tests.fixtures.images import picture, save, solid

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


def _model_dir(tmp_path: Path) -> Path:
    return Path(os.environ.get("PIXELARCHIVE_TEST_MODEL_DIR", tmp_path / "models"))


def test_rtdetr_finds_nothing_in_a_flat_picture(tmp_path: Path) -> None:
    pytest.importorskip("transformers")
    from pixelarchive.analysis.detect.rtdetr import RTDetrDetector

    d = RTDetrDetector(cache_dir=_model_dir(tmp_path))
    d.load("cpu")
    flat = thumbnail_pixels(save(solid((120, 120, 120)), tmp_path / "g.png").read_bytes())
    [r] = d.analyze([ImageInput(uuid.uuid4(), flat)])
    assert r.detections == []


def test_florence2_writes_both_captions(tmp_path: Path) -> None:
    pytest.importorskip("transformers")
    from pixelarchive.analysis.caption.florence2 import Florence2Captioner

    c = Florence2Captioner(cache_dir=_model_dir(tmp_path))
    c.load("cpu")
    red = thumbnail_pixels(save(solid((220, 20, 20)), tmp_path / "r.png").read_bytes())
    busy = thumbnail_pixels(save(picture(640, 480), tmp_path / "p.png").read_bytes())
    # A batch of two: the shorter caption gets padded, and no padding may leak out.
    r, other = c.analyze([ImageInput(uuid.uuid4(), red), ImageInput(uuid.uuid4(), busy)])
    for result in (r, other):
        kinds = {x.kind: x.text for x in result.captions}
        assert set(kinds) == {"short", "detailed"}
        assert all(t and "<" not in t for t in kinds.values())  # no special tokens left
    assert "red" in " ".join(x.text for x in r.captions).lower()


def test_opus_translates_captions_to_malay(tmp_path: Path) -> None:
    pytest.importorskip("transformers")
    from pixelarchive.analysis.translate.opus import OpusTranslator

    t = OpusTranslator(cache_dir=_model_dir(tmp_path))
    t.load("cpu")
    out = t.translate(["A man and a woman sitting with two children."], "ms")
    assert "lelaki" in out[0].lower()
    assert "anak" in out[0].lower()
    with pytest.raises(ValueError, match="cannot translate"):
        t.translate(["hello"], "xx")


FIXTURES = Path(__file__).parent.parent / "fixtures" / "images"


def _face_model(provider: str, tmp_path: Path) -> Any:
    if provider == "insightface":
        pytest.importorskip("onnxruntime")
        from pixelarchive.analysis.faces.insightface import InsightFaces

        return InsightFaces(cache_dir=_model_dir(tmp_path))
    pytest.importorskip("cv2")
    from pixelarchive.analysis.faces.sface import SFaceFaces

    return SFaceFaces(cache_dir=_model_dir(tmp_path))


@pytest.mark.parametrize("provider", ["sface", "insightface"])
def test_faces_find_and_match_real_people(provider: str, tmp_path: Path) -> None:
    """crew.jpg: seven astronauts side by side (NASA, public domain; SOURCES.md)."""
    from pixelarchive.services.people import LIMITS

    model = _face_model(provider, tmp_path)
    model.load("cpu")
    data = (FIXTURES / "crew.jpg").read_bytes()
    whole = thumbnail_pixels(data, 2048)
    # The right half, enlarged by half: the same people at another size and position.
    right = pyvips.Image.new_from_buffer(data, "").crop(480, 0, 480, 300).resize(1.5)
    half = thumbnail_pixels(right.write_to_buffer(".png"), 2048)
    a, b = model.analyze([ImageInput(uuid.uuid4(), whole), ImageInput(uuid.uuid4(), half)])

    faces = sorted(a.faces, key=lambda f: f.bbox[0])
    assert len(faces) == 7
    assert all(f.confidence >= 0.8 for f in faces)
    centres = [f.bbox[0] + f.bbox[2] / 2 for f in faces]
    assert all(right - left > 0.08 for left, right in itertools.pairwise(centres))

    limits = LIMITS[provider]
    known = np.stack([f.embedding for f in faces])
    # Different people stay apart: no two of the seven would be merged into one person.
    sims = known @ known.T
    np.fill_diagonal(sims, -1)
    assert float(sims.max()) < limits.cluster

    # The same people in the enlarged half match their own face, above the match bar.
    seen = sorted(b.faces, key=lambda f: f.bbox[0])
    assert len(seen) >= 3
    for f in seen:
        x = 0.5 + (f.bbox[0] + f.bbox[2] / 2) / 2  # back to the whole picture's frame
        own = int(np.argmin([abs(c - x) for c in centres]))
        scores = known @ f.embedding
        assert int(np.argmax(scores)) == own
        assert float(scores[own]) >= limits.match
