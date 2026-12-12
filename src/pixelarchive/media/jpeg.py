"""Estimate the quality setting a JPEG was saved at, from its luminance quantisation table.

Most encoders (libjpeg, cameras, phones, editors) scale the example table of the JPEG standard
by the IJG formula, so the quality that best rebuilds the stored table is the setting used.
Encoders with their own tables still get the nearest IJG quality, which compares fairly.
"""

# Luminance table from Annex K of the JPEG standard, in natural (row by row) order.
_BASE = (
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
)  # fmt: skip
# DQT segments store tables in zigzag order; entry k sits at natural index _ZIGZAG[k].
_ZIGZAG = (
    0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5,
    12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63,
)  # fmt: skip
HEADER_BYTES = 256 * 1024  # DQT comes before the image data; EXIF thumbnails can be large


def ijg_table(quality: int) -> list[int]:
    scale = 5000 // quality if quality < 50 else 200 - 2 * quality
    return [min(255, max(1, (v * scale + 50) // 100)) for v in _BASE]


_TABLES = {q: ijg_table(q) for q in range(1, 101)}


def luminance_table(data: bytes) -> list[int] | None:
    """Table 0 of the first frame, in natural order; None if this is not a readable JPEG."""
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0xD9, 0xDA):  # end of image, start of scan: no table found before it
            return None
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if marker == 0xDB:
            table = _table_zero(data[i + 4 : i + 2 + length])
            if table is not None:
                return table
        i += 2 + length
    return None


def _table_zero(segment: bytes) -> list[int] | None:
    j = 0
    while j < len(segment):
        precision, ident = segment[j] >> 4, segment[j] & 0x0F
        size = 128 if precision else 64
        raw = segment[j + 1 : j + 1 + size]
        if len(raw) < size:
            return None
        if precision:
            zig = [int.from_bytes(raw[k : k + 2], "big") for k in range(0, size, 2)]
        else:
            zig = list(raw)
        if ident == 0:
            natural = [0] * 64
            for k, v in enumerate(zig):
                natural[_ZIGZAG[k]] = v
            return natural
        j += 1 + size
    return None


def estimate_quality(data: bytes) -> int | None:
    """1-100, or None when `data` (the start of a file is enough) holds no luminance table."""
    table = luminance_table(data)
    if table is None:
        return None
    return min(
        _TABLES, key=lambda q: (sum(abs(a - b) for a, b in zip(_TABLES[q], table, strict=True)), -q)
    )
