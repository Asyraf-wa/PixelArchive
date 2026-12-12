from pathlib import Path

import pytest

from pixelarchive.media import jpeg
from tests.fixtures.images import picture


@pytest.mark.parametrize("q", [35, 55, 75, 90, 97])
def test_estimate_matches_the_saved_quality(tmp_path: Path, q: int) -> None:
    path = tmp_path / "x.jpg"
    picture(320, 240).write_to_file(str(path), Q=q)
    assert jpeg.estimate_quality(path.read_bytes()[: jpeg.HEADER_BYTES]) == q


def test_not_a_jpeg(tmp_path: Path) -> None:
    path = tmp_path / "x.png"
    picture(64, 48).write_to_file(str(path))
    assert jpeg.estimate_quality(path.read_bytes()) is None
    assert jpeg.estimate_quality(b"") is None
    assert jpeg.estimate_quality(b"\xff\xd8\xff\xdb\x00") is None  # cut short
