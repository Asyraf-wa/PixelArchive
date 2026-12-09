"""Perceptual quality score for the compression gate (SSIMULACRA 2: 100 = identical,
≥ 85 visually lossless at normal viewing, 70 good, < 50 visible artefacts).

The reference Python implementation is slow on big images, so we score two views and keep the
worse: the whole picture scaled to `max_edge`, and a full-resolution centre crop (catches fine
artefacts that scaling hides).
"""

import tempfile
from pathlib import Path

import pyvips
import ssimulacra2 as _ss2

from pixelarchive.media.tools import MediaError


def _prepare(path: Path) -> pyvips.Image:
    try:
        img = pyvips.Image.new_from_file(str(path)).autorot()
    except pyvips.Error as e:
        raise MediaError(f"cannot decode {path.name}: {str(e).splitlines()[0]}") from e
    if img.hasalpha():
        img = img.flatten(background=[255, 255, 255])
    if img.interpretation != "srgb":
        img = img.colourspace("srgb")
    if img.bands == 1:
        img = img.bandjoin([img, img])
    return img.cast("uchar").copy_memory()


def _score(a: pyvips.Image, b: pyvips.Image, tmp: Path, tag: str) -> float:
    pa, pb = tmp / f"{tag}-a.png", tmp / f"{tag}-b.png"
    a.write_to_file(str(pa), compression=1)
    b.write_to_file(str(pb), compression=1)
    return float(_ss2.compute_ssimulacra2(str(pa), str(pb)))


def ssimulacra2(
    reference: Path, distorted: Path, *, max_edge: int = 1536, crop: int = 768
) -> float:
    ref, dist = _prepare(reference), _prepare(distorted)
    if (ref.width, ref.height) != (dist.width, dist.height):
        # Downscaled output (aggressive mode): compare against the reference at the same size.
        ref = ref.resize(dist.width / ref.width, vscale=dist.height / ref.height)
    with tempfile.TemporaryDirectory(prefix="pxa-q-") as tmp_name:
        tmp = Path(tmp_name)
        scale = min(1.0, max_edge / max(ref.width, ref.height))
        if scale < 1.0:
            scores = [_score(ref.resize(scale), dist.resize(scale), tmp, "full")]
        else:
            scores = [_score(ref, dist, tmp, "full")]
        if min(ref.width, ref.height) >= crop * 1.5:
            left, top = (ref.width - crop) // 2, (ref.height - crop) // 2
            scores.append(
                _score(
                    ref.crop(left, top, crop, crop), dist.crop(left, top, crop, crop), tmp, "crop"
                )
            )
    return min(scores)


def pixels_identical(a: Path, b: Path) -> bool:
    """True when both files decode to exactly the same pixels (bit depth included)."""
    try:
        ia, ib = pyvips.Image.new_from_file(str(a)), pyvips.Image.new_from_file(str(b))
    except pyvips.Error as e:
        raise MediaError(f"cannot decode for comparison: {str(e).splitlines()[0]}") from e
    if (ia.width, ia.height, ia.bands) != (ib.width, ib.height, ib.bands):
        return False
    if ia.format != ib.format:
        return False
    return bool((ia.cast("double") - ib.cast("double")).abs().max() == 0)
