"""Safe compression (docs/ARCHITECTURE.md §7, ADR 0004).

Nothing here deletes anything. It produces a candidate archival file and evidence that it is
safe: exactness (bytes / pixels / visual), a quality score, and a metadata comparison. Callers
decide what to do with the original based on that evidence and the collection policy.
"""

import shutil
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import pyvips

from pixelarchive.config import CompressionSettings
from pixelarchive.media.metadata import ExifTool, to_metadata
from pixelarchive.media.probe import LOSSLESS_SOURCE_FORMATS, ImageInfo
from pixelarchive.media.quality import pixels_identical, ssimulacra2
from pixelarchive.media.tools import MediaError, run
from pixelarchive.storage import sha256_file

ALREADY_COMPRESSED = frozenset({"webp", "avif", "heic", "jxl", "gif"})
# Keep EXIF/XMP boxes uncompressed so every metadata tool can read them (Brotli boxes need
# optional libraries in exiftool and others).
_BOXES = ("--compress_boxes=0",)


class Exactness(StrEnum):
    BYTES = "bytes"  # original file can be rebuilt byte for byte
    PIXELS = "pixels"  # same pixels and metadata, different container
    VISUAL = "visual"  # lossy, passed the quality gate


class Outcome(StrEnum):
    COMPRESSED = "compressed"
    KEPT = "kept"  # nothing to gain or unsupported: the original stays the archival file
    REJECTED = "rejected"  # tried, failed a safety check: the original stays


@dataclass
class CompressResult:
    outcome: Outcome
    reason: str
    mode: str
    output: Path | None = None
    format: str | None = None
    bytes_in: int = 0
    bytes_out: int | None = None
    exactness: Exactness | None = None
    quality_score: float | None = None
    method: str | None = None
    metadata_diff: list[str] = field(default_factory=list)
    width: int | None = None  # of the output (smaller than the source when shrunk)
    height: int | None = None
    max_edge: int | None = None  # the collection's size limit this was made under

    def details(self) -> dict[str, object]:
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "mode": self.mode,
            "method": self.method,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "exactness": self.exactness.value if self.exactness else None,
            "quality_score": round(self.quality_score, 2)
            if self.quality_score is not None
            else None,
            "metadata_diff": self.metadata_diff,
            "max_edge": self.max_edge,
            "width": self.width,
            "height": self.height,
        }


class Compressor:
    def __init__(
        self,
        cfg: CompressionSettings,
        *,
        exiftool: ExifTool,
        cjxl: str = "cjxl",
        djxl: str = "djxl",
    ) -> None:
        self.cfg = cfg
        self.exiftool = exiftool
        self.cjxl = cjxl
        self.djxl = djxl

    def compress(
        self,
        src: Path,
        info: ImageInfo,
        mode: str,
        work: Path,
        *,
        threshold: float | None = None,
        max_edge: int | None = None,
    ) -> CompressResult:
        """`threshold` overrides the mode's minimum SSIMULACRA2 and `max_edge` shrinks larger
        photos in lossy modes (per-collection settings)."""
        size = src.stat().st_size
        res = CompressResult(Outcome.KEPT, "", mode, bytes_in=size, max_edge=max_edge)
        res.width, res.height = info.width, info.height
        lossy = mode in ("balanced", "aggressive")
        shrink = bool(lossy and max_edge and max(info.width or 0, info.height or 0) > max_edge)
        if info.is_raw:
            res.reason = "RAW files are archived as is"
            return res
        if info.pages > 1:
            res.reason = "multi-page or animated images are archived as is"
            return res
        if info.format in ALREADY_COMPRESSED and not (shrink and info.format != "gif"):
            # Re-encoding a modern format gains little, unless it is also made smaller.
            res.reason = f"{info.format} is already a modern compressed format"
            return res
        if (
            info.format != "jpeg"
            and info.format not in LOSSLESS_SOURCE_FORMATS
            and info.format not in ALREADY_COMPRESSED
        ):
            res.reason = f"no compression path for {info.format}"  # pragma: no cover
            return res

        out = work / "archival.jxl"
        try:
            if mode == "archival":
                self._archival(src, info, out, work, res)
            elif lossy:
                self._lossy(
                    src,
                    info,
                    out,
                    work,
                    res,
                    aggressive=mode == "aggressive",
                    threshold=threshold,
                    max_edge=max_edge,
                )
            else:
                raise MediaError(f"unknown compression mode {mode!r}")
        except MediaError as e:
            res.outcome, res.reason = Outcome.REJECTED, str(e)
            return res
        if res.outcome is Outcome.REJECTED:
            return res

        res.bytes_out = out.stat().st_size
        if res.bytes_out >= size:
            res.outcome, res.reason = Outcome.KEPT, "no saving over the original"
            return res

        if res.exactness is not Exactness.BYTES:  # byte-exact already proves metadata survived
            res.metadata_diff = self.metadata_diff(src, out)
            if res.metadata_diff:
                # cjxl drops EXIF/XMP when it re-encodes pixels; copy them over, then check again.
                self.copy_metadata(src, out)
                res.bytes_out = out.stat().st_size
                res.metadata_diff = self.metadata_diff(src, out)
            if res.metadata_diff:
                res.outcome = Outcome.REJECTED
                res.reason = "metadata changed: " + ", ".join(res.metadata_diff)
                return res

        res.outcome, res.output, res.format = Outcome.COMPRESSED, out, "jxl"
        saved = 100 * (1 - res.bytes_out / size)
        res.reason = f"saved {saved:.1f}% ({res.exactness})"
        return res

    # -- modes -------------------------------------------------------------------------------

    def _archival(
        self, src: Path, info: ImageInfo, out: Path, work: Path, res: CompressResult
    ) -> None:
        if info.format == "jpeg":
            res.method = "jpeg→jxl lossless transcode"
            run([self.cjxl, src, out, "--lossless_jpeg=1", "-e", str(self.cfg.effort), *_BOXES])
            rebuilt = work / "rebuilt.jpg"
            run([self.djxl, out, rebuilt])
            if sha256_file(rebuilt) != sha256_file(src):
                res.outcome, res.reason = Outcome.REJECTED, "JPEG rebuild did not match original"
                return
            res.exactness = Exactness.BYTES
            return
        res.method = f"{info.format}→jxl lossless"
        run(
            [
                self.cjxl,
                self._cjxl_input(src, info, work),
                out,
                "-d",
                "0",
                "-e",
                str(self.cfg.effort),
                *_BOXES,
            ]
        )
        if not pixels_identical(src, out):
            res.outcome, res.reason = Outcome.REJECTED, "lossless output pixels differ"
            return
        res.exactness = Exactness.PIXELS

    def _lossy(
        self,
        src: Path,
        info: ImageInfo,
        out: Path,
        work: Path,
        res: CompressResult,
        *,
        aggressive: bool,
        threshold: float | None = None,
        max_edge: int | None = None,
    ) -> None:
        distance = self.cfg.aggressive_distance if aggressive else self.cfg.balanced_distance
        if threshold is None:
            threshold = self.cfg.aggressive_threshold if aggressive else self.cfg.balanced_threshold
        limits = [e for e in (max_edge, self.cfg.aggressive_max_edge if aggressive else None) if e]
        edge = min(limits) if limits else None
        if edge and max(info.width or 0, info.height or 0) > edge:
            source = self._downscale(src, work, edge)
            res.method = f"{info.format}→jxl d{distance}, max edge {edge}"
            shrunk = pyvips.Image.new_from_file(str(source))
            res.width, res.height = int(shrunk.width), int(shrunk.height)
            if (info.orientation or 1) >= 5:  # stored sideways; sizes are reported upright
                res.width, res.height = res.height, res.width
        else:
            source = self._cjxl_input(src, info, work)
            res.method = f"{info.format}→jxl d{distance}"
        args: list[str | Path] = [
            self.cjxl,
            source,
            out,
            "-d",
            str(distance),
            "-e",
            str(self.cfg.effort),
            *_BOXES,
        ]
        if source.suffix.lower() in (".jpg", ".jpeg"):
            args.append("--lossless_jpeg=0")
        run(args)
        res.quality_score = ssimulacra2(src, out)
        res.exactness = Exactness.VISUAL
        if res.quality_score < threshold:
            res.outcome = Outcome.REJECTED
            res.reason = f"quality {res.quality_score:.1f} below threshold {threshold:g}"

    # -- helpers -----------------------------------------------------------------------------

    def _cjxl_input(self, src: Path, info: ImageInfo, work: Path) -> Path:
        """cjxl reads JPEG/PNG directly; TIFF/BMP go through a lossless PNG with metadata."""
        if info.format in ("jpeg", "png"):
            if src.suffix.lower() in (".jpg", ".jpeg", ".png"):
                return src
            link = work / ("source.jpg" if info.format == "jpeg" else "source.png")
            shutil.copyfile(src, link)
            return link
        png = work / "source.png"
        try:
            pyvips.Image.new_from_file(str(src)).write_to_file(str(png), compression=1, keep="all")
        except pyvips.Error as e:
            raise MediaError(f"cannot convert {info.format} for encoding: {e}") from e
        return png

    def _downscale(self, src: Path, work: Path, max_edge: int) -> Path:
        img = pyvips.Image.new_from_file(str(src))
        scale = max_edge / max(img.width, img.height)
        png = work / "downscaled.png"
        img.resize(scale).write_to_file(str(png), compression=1, keep="all")
        return png

    def copy_metadata(self, src: Path, dest: Path) -> None:
        self.exiftool.execute(
            "-tagsFromFile", str(src), "-all:all", "-overwrite_original", str(dest)
        )

    def metadata_diff(self, a: Path, b: Path) -> list[str]:
        ta, tb = self.exiftool.read([a, b])
        ma, mb = to_metadata(ta).comparable(), to_metadata(tb).comparable()
        for d in (ma, mb):
            d["icc_profile"] = _icc_family(d["icc_profile"])
        return sorted(k for k in ma if ma[k] != mb[k])


def _icc_family(name: object) -> str | None:
    """sRGB may be stored as an ICC profile or as JXL's built-in enum; treat them the same."""
    if name is None or "srgb" in str(name).lower():
        return None
    return str(name)
