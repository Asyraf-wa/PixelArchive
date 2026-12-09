"""Media layer against real libvips, cjxl/djxl and exiftool (all in the Docker image)."""

from pathlib import Path

import pytest

from pixelarchive.config import CompressionSettings
from pixelarchive.media import phash as ph
from pixelarchive.media.compress import Compressor, Exactness, Outcome
from pixelarchive.media.metadata import ExifTool, to_metadata
from pixelarchive.media.probe import probe
from pixelarchive.media.renditions import load_display, make_renditions
from pixelarchive.media.tools import ImageTooLarge, UnsupportedImage, run
from pixelarchive.storage import sha256_file
from tests.fixtures.images import CAMERA_TAGS, exif, jpeg, picture, save

BIG = 10**9


@pytest.fixture(scope="module")
def et() -> ExifTool:
    tool = ExifTool()
    yield tool  # type: ignore[misc]
    tool.close()


def _compressor(et: ExifTool, **cfg: float) -> Compressor:
    return Compressor(CompressionSettings(**cfg), exiftool=et)  # type: ignore[arg-type]


# ---- probe ----------------------------------------------------------------------------------


def test_probe_jpeg_and_orientation(tmp_path: Path) -> None:
    p = jpeg(tmp_path / "a.jpg", width=400, height=300)
    info = probe(p, max_pixels=BIG, max_file_bytes=BIG)
    assert (info.format, info.mime, info.width, info.height) == ("jpeg", "image/jpeg", 400, 300)
    exif(p, **{"Orientation#": "6"})
    rotated = probe(p, max_pixels=BIG, max_file_bytes=BIG)
    assert (rotated.orientation, rotated.width, rotated.height) == (6, 300, 400)


@pytest.mark.parametrize(
    ("ext", "fmt"),
    [(".png", "png"), (".tif", "tiff"), (".webp", "webp"), (".avif", "avif"), (".jxl", "jxl")],
)
def test_probe_formats(tmp_path: Path, ext: str, fmt: str) -> None:
    p = save(picture(200, 100), tmp_path / f"x{ext}")
    assert probe(p, max_pixels=BIG, max_file_bytes=BIG).format == fmt


def test_probe_guards(tmp_path: Path) -> None:
    p = jpeg(tmp_path / "a.jpg", width=400, height=300)
    with pytest.raises(ImageTooLarge):
        probe(p, max_pixels=1000, max_file_bytes=BIG)
    with pytest.raises(ImageTooLarge):
        probe(p, max_pixels=BIG, max_file_bytes=10)
    junk = tmp_path / "junk.jpg"
    junk.write_bytes(b"not an image")
    with pytest.raises(UnsupportedImage):
        probe(junk, max_pixels=BIG, max_file_bytes=BIG)
    raw = tmp_path / "x.CR2"
    raw.write_bytes(b"raw")
    assert probe(raw, max_pixels=BIG, max_file_bytes=BIG).is_raw


# ---- metadata -------------------------------------------------------------------------------


def test_exiftool_reads_batch(tmp_path: Path, et: ExifTool) -> None:
    a = jpeg(tmp_path / "a b.jpg", width=200, height=150, tags=CAMERA_TAGS)
    b = jpeg(tmp_path / "b.jpg", width=200, height=150)
    ta, tb = et.read([a, b])
    md = to_metadata(ta)
    assert md.camera_model == "EOS R6"
    assert md.gps_lat == pytest.approx(3.139)
    assert md.keywords == ["launch"]
    assert md.offset_known
    assert to_metadata(tb).camera_model is None
    assert not any(k.startswith("System:") for k in ta)  # no local paths leak into raw


# ---- renditions & hashes --------------------------------------------------------------------


def test_renditions_sizes_and_no_metadata(tmp_path: Path, et: ExifTool) -> None:
    src = jpeg(
        tmp_path / "a.jpg", width=3000, height=2000, tags={**CAMERA_TAGS, "Orientation#": "6"}
    )
    out = tmp_path / "out"
    out.mkdir()
    rends, medium = make_renditions(
        src, out, thumb_s=384, thumb_m=1024, access=2560, thumb_quality=50, access_quality=60
    )
    by_role = {r.role: r for r in rends}
    assert (by_role["access"].width, by_role["access"].height) == (1707, 2560)  # rotated
    assert max(by_role["thumb_m"].width, by_role["thumb_m"].height) == 1024
    assert max(by_role["thumb_s"].width, by_role["thumb_s"].height) == 384
    assert medium.width == by_role["thumb_m"].width
    tags = et.read([by_role["access"].path])[0]
    assert to_metadata(tags).gps_lat is None  # location never leaks into shared copies
    assert to_metadata(tags).camera_model is None


def test_phash_finds_near_duplicates(tmp_path: Path) -> None:
    a = jpeg(tmp_path / "a.jpg", seed=0.1)
    small = save(picture(seed=0.1).resize(0.5), tmp_path / "small.jpg", Q=60)
    other = save(picture(1200, 900, seed=0.9).flip("horizontal"), tmp_path / "other.jpg")
    ha, hs, ho = (ph.phash(load_display(p, 512)) for p in (a, small, other))
    assert ph.hamming(ha, hs) <= 10
    assert ph.hamming(ha, ho) > 20
    assert ph.hamming(ha, ha) == 0
    assert -(2**63) <= ha < 2**63


# ---- compression ----------------------------------------------------------------------------


def test_archival_jpeg_is_byte_exact(tmp_path: Path, et: ExifTool) -> None:
    src = jpeg(tmp_path / "a.jpg", tags=CAMERA_TAGS)
    info = probe(src, max_pixels=BIG, max_file_bytes=BIG)
    r = _compressor(et).compress(src, info, "archival", tmp_path)
    assert r.outcome is Outcome.COMPRESSED, r.reason
    assert r.exactness is Exactness.BYTES
    assert r.output is not None
    assert r.bytes_out is not None
    assert r.bytes_out < src.stat().st_size
    rebuilt = tmp_path / "again.jpg"
    run(["djxl", r.output, rebuilt])
    assert sha256_file(rebuilt) == sha256_file(src)


def test_archival_png_and_16bit_tiff_are_pixel_exact(tmp_path: Path, et: ExifTool) -> None:
    c = _compressor(et)
    (tmp_path / "w1").mkdir()
    png = save(picture(), tmp_path / "a.png")
    r = c.compress(png, probe(png, max_pixels=BIG, max_file_bytes=BIG), "archival", tmp_path / "w1")
    assert (r.outcome, r.exactness) == (Outcome.COMPRESSED, Exactness.PIXELS), r.reason

    tif = save(
        (picture().cast("ushort") * 257).cast("ushort").copy(interpretation="rgb16"),
        tmp_path / "b.tif",
    )
    exif(tif, Artist="Scanner", Copyright="CC0", DateTimeOriginal="1987:06:01 10:00:00")
    (tmp_path / "w2").mkdir()
    r = c.compress(tif, probe(tif, max_pixels=BIG, max_file_bytes=BIG), "archival", tmp_path / "w2")
    assert (r.outcome, r.exactness) == (Outcome.COMPRESSED, Exactness.PIXELS), r.reason
    assert r.metadata_diff == []


def test_already_compressed_formats_are_kept(tmp_path: Path, et: ExifTool) -> None:
    webp = save(picture(), tmp_path / "a.webp")
    r = _compressor(et).compress(
        webp, probe(webp, max_pixels=BIG, max_file_bytes=BIG), "archival", tmp_path
    )
    assert r.outcome is Outcome.KEPT
    assert r.output is None


def test_balanced_passes_gate_and_keeps_metadata(tmp_path: Path, et: ExifTool) -> None:
    src = jpeg(tmp_path / "a.jpg", q=95, tags=CAMERA_TAGS)
    r = _compressor(et).compress(
        src, probe(src, max_pixels=BIG, max_file_bytes=BIG), "balanced", tmp_path
    )
    assert r.outcome is Outcome.COMPRESSED, r.reason
    assert r.exactness is Exactness.VISUAL
    assert r.quality_score is not None
    assert r.quality_score >= 85
    assert r.metadata_diff == []


def test_quality_gate_rejects(tmp_path: Path, et: ExifTool) -> None:
    src = save(picture(), tmp_path / "a.png")
    c = _compressor(et, balanced_threshold=99.5, balanced_distance=4.0)
    r = c.compress(src, probe(src, max_pixels=BIG, max_file_bytes=BIG), "balanced", tmp_path)
    assert r.outcome is Outcome.REJECTED
    assert "below threshold" in r.reason


def test_aggressive_downscales(tmp_path: Path, et: ExifTool) -> None:
    src = save(picture(2000, 1500), tmp_path / "a.png")
    c = _compressor(et, aggressive_max_edge=1000, aggressive_threshold=55)
    r = c.compress(src, probe(src, max_pixels=BIG, max_file_bytes=BIG), "aggressive", tmp_path)
    assert r.outcome is Outcome.COMPRESSED, r.reason
    assert r.output is not None
    out = probe(r.output, max_pixels=BIG, max_file_bytes=BIG)
    assert (out.width, out.height) == (1000, 750)


def test_collection_threshold_overrides_the_mode(tmp_path: Path, et: ExifTool) -> None:
    src = save(picture(), tmp_path / "a.png")
    info = probe(src, max_pixels=BIG, max_file_bytes=BIG)
    c = _compressor(et, balanced_distance=4.0)
    strict = c.compress(src, info, "balanced", tmp_path, threshold=99.5)
    assert strict.outcome is Outcome.REJECTED
    assert "99.5" in strict.reason


def test_xmp_sidecar_carries_metadata_and_place(tmp_path: Path, et: ExifTool) -> None:
    from pixelarchive.media.metadata import write_xmp_sidecar

    src = jpeg(tmp_path / "a.jpg", tags=CAMERA_TAGS)
    out = write_xmp_sidecar(et, src, tmp_path / "a.xmp", {"XMP-photoshop:City": "Kuala Lumpur"})
    [tags] = et.read([out])
    assert tags["XMP-tiff:Model"] == "EOS R6"
    assert tags["XMP-photoshop:City"] == "Kuala Lumpur"
    assert "XMP-exif:GPSLatitude" in tags
