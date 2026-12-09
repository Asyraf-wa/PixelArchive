"""Perceptual hashes (64-bit) for near-duplicate detection.

Stored as signed 64-bit ints (BIGINT). Compare with `hamming()`: 0 = identical, ≤ 10 = very
likely the same picture (resized, recompressed, small edits), > 20 = different.
"""

import numpy as np
import numpy.typing as npt
import pyvips

_N = 32  # pHash works on a 32x32 grey image and keeps the 8x8 lowest frequencies


def _grey(img: pyvips.Image, w: int, h: int) -> npt.NDArray[np.float64]:
    if img.hasalpha():
        img = img.flatten(background=[255, 255, 255])
    img = img.colourspace("b-w")[0].resize(w / img.width, vscale=h / img.height, kernel="lanczos3")
    img = img.cast("uchar")
    raw: bytes = img.write_to_memory()
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(int(img.height), int(img.width))
    out: npt.NDArray[np.float64] = arr.astype(np.float64)
    return out


def _dct_matrix(n: int) -> npt.NDArray[np.float64]:
    k = np.arange(n)
    m: npt.NDArray[np.float64] = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / (2 * n))
    m *= np.sqrt(2 / n)
    m[0] /= np.sqrt(2)
    return m


_DCT = _dct_matrix(_N)


def _bits_to_int(bits: npt.NDArray[np.bool_]) -> int:
    value = 0
    for b in bits.flatten():
        value = (value << 1) | int(b)
    return value - (1 << 64) if value >= 1 << 63 else value  # to signed int64


def phash(img: pyvips.Image) -> int:
    px = _grey(img, _N, _N)
    freq = _DCT @ px @ _DCT.T
    low = freq[:8, :8]
    med = np.median(low.flatten()[1:])  # ignore the DC term
    return _bits_to_int(low > med)


def dhash(img: pyvips.Image) -> int:
    px = _grey(img, 9, 8)
    return _bits_to_int(px[:, 1:] > px[:, :-1])


def hamming(a: int, b: int) -> int:
    return ((a ^ b) & 0xFFFFFFFFFFFFFFFF).bit_count()
