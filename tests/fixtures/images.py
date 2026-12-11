"""Generate test images at test time: no binary files in git, no licence questions.

The pictures have smooth gradients plus blurred noise texture, so encoders and quality metrics
behave roughly as they do on photos.
"""

import subprocess
from pathlib import Path

import pyvips


def picture(width: int = 1200, height: int = 900, seed: float = 0.0) -> pyvips.Image:
    xyz = pyvips.Image.xyz(width, height)
    x, y = xyz[0], xyz[1]
    r = (x * (200 / width) + 30 + seed * 40) % 256
    g = (y * (180 / height) + 40) % 256
    b = ((x + y) * (120 / (width + height)) + 60 + seed * 90) % 256
    base = r.bandjoin([g, b])
    noise = pyvips.Image.gaussnoise(width, height, sigma=30, mean=0, seed=int(seed * 1000) + 1)
    texture = noise.gaussblur(1.2)
    img = (base + texture.bandjoin([texture, texture])).cast("uchar")
    return img.copy(interpretation="srgb")


def exif(path: Path, **tags: str) -> Path:
    args = [f"-{k}={v}" for k, v in tags.items()]
    subprocess.run(  # noqa: S603
        ["exiftool", "-q", "-overwrite_original", *args, str(path)],  # noqa: S607
        check=True,
    )
    return path


CAMERA_TAGS = {
    "DateTimeOriginal": "2024:03:12 14:05:33",
    "OffsetTimeOriginal": "+08:00",
    "Make": "Canon",
    "Model": "EOS R6",
    "GPSLatitude": "3.139",
    "GPSLatitudeRef": "N",
    "GPSLongitude": "101.6869",
    "GPSLongitudeRef": "E",
    "Artist": "Test Photographer",
    "Copyright": "CC0",
    "XMP-dc:Subject": "launch",
}


def jpeg(
    path: Path,
    *,
    width: int = 1200,
    height: int = 900,
    seed: float = 0.0,
    q: int = 90,
    tags: dict[str, str] | None = None,
) -> Path:
    picture(width, height, seed).write_to_file(str(path), Q=q)
    if tags:
        exif(path, **tags)
    return path


def save(img: pyvips.Image, path: Path, **opts: object) -> Path:
    img.write_to_file(str(path), **opts)
    return path


def solid(
    rgb: tuple[int, int, int],
    width: int = 480,
    height: int = 360,
    noise: float = 0.0,
    seed: int = 1,
) -> pyvips.Image:
    """A flat colour. Flat pictures share the same pHash whatever their colour, which is what
    embedding confirmation of near-duplicates has to catch."""
    img = pyvips.Image.black(width, height).new_from_image(list(rgb))
    if noise:
        grain = pyvips.Image.gaussnoise(width, height, sigma=noise, mean=0, seed=seed)
        img = img + grain.bandjoin([grain, grain])
    return img.cast("uchar").copy(interpretation="srgb")


def sign(text: str = "PANTAI CENANG", width: int = 1400, height: int = 500) -> pyvips.Image:
    """Black words on a white board, like a photographed sign: for OCR tests."""
    words = pyvips.Image.text(text, dpi=300, font="sans bold")
    board = (pyvips.Image.black(width, height) + 255).cast("uchar")
    x = max(0, (width - words.width) // 2)
    y = max(0, (height - words.height) // 2)
    ink = board.insert((255 - words).cast("uchar"), x, y)
    return ink.bandjoin([ink, ink]).copy(interpretation="srgb")
