"""Read EXIF / XMP / IPTC with exiftool and map the useful parts to typed fields.

exiftool runs in `-stay_open` mode so a batch of files costs one Perl start-up, not one per file.
"""

import json
import os
import re
import select
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, Self, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pixelarchive.media.tools import MediaError, run

_READY = b"{ready}"
_DROP_GROUPS = ("System:", "ExifTool:", "SourceFile")


class ExifTool:
    """Long-running exiftool process. Thread-safe; use as a context manager or call close()."""

    def __init__(self, executable: str = "exiftool", *, timeout: float = 60) -> None:
        self.executable = executable
        self.timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _start(self) -> subprocess.Popen[bytes]:
        if self._proc is None or self._proc.poll() is not None:
            try:
                self._proc = subprocess.Popen(  # noqa: S603
                    [self.executable, "-stay_open", "True", "-@", "-"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except FileNotFoundError as e:
                raise MediaError(f"tool not installed: {self.executable}") from e
        return self._proc

    def execute(self, *args: str) -> bytes:
        """Run one command. Never pass -q/-quiet: exiftool then skips the {ready} marker."""
        if any("\n" in a for a in args):
            raise MediaError("argument contains a newline")
        if any(a in ("-q", "-quiet") for a in args):
            raise MediaError("-q is not allowed in stay_open mode")
        with self._lock:
            proc = self._start()
            stdin = cast(IO[bytes], proc.stdin)
            stdout = cast(IO[bytes], proc.stdout)
            stdin.write(("\n".join([*args, "-execute"]) + "\n").encode())
            stdin.flush()
            # Read the raw fd (not the buffered file object) so select() sees all pending data.
            fd = stdout.fileno()
            buf = bytearray()
            deadline = time.monotonic() + self.timeout
            while True:
                for marker in (_READY + b"\n", _READY + b"\r\n"):
                    if buf.endswith(marker) and (
                        len(buf) == len(marker) or buf[-len(marker) - 1] == 10
                    ):
                        return bytes(buf[: -len(marker)])
                remaining = deadline - time.monotonic()
                ready, _, _ = select.select([fd], [], [], max(remaining, 0))
                if not ready:
                    proc.kill()
                    self._proc = None
                    raise MediaError(f"exiftool timed out after {self.timeout}s")
                chunk = os.read(fd, 65536)
                if not chunk:
                    self._proc = None
                    raise MediaError("exiftool exited unexpectedly")
                buf += chunk

    def read(self, paths: list[Path]) -> list[dict[str, Any]]:
        """Raw tags per file, keys like 'ExifIFD:DateTimeOriginal', numeric values (-n)."""
        if not paths:
            return []
        names = [str(p) for p in paths]
        if any("\n" in n for n in names):  # can't go through the arg file protocol
            return [self._read_one_off(p) for p in paths]
        raw = self.execute("-json", "-n", "-G1", "-charset", "filename=utf8", *names)
        try:
            data = json.loads(raw or b"[]")
        except json.JSONDecodeError as e:
            raise MediaError(f"exiftool returned bad JSON: {e}") from e
        by_file = {d.get("SourceFile"): d for d in data}
        return [_clean(by_file.get(n, {})) for n in names]

    def _read_one_off(self, path: Path) -> dict[str, Any]:
        out = run([self.executable, "-json", "-n", "-G1", str(path)], timeout=self.timeout).stdout
        return _clean(json.loads(out)[0])

    def close(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    stdin = cast(IO[bytes], self._proc.stdin)
                    stdin.write(b"-stay_open\nFalse\n")
                    stdin.flush()
                    self._proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    self._proc.kill()
            self._proc = None


def _clean(tags: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in tags.items() if not k.startswith(_DROP_GROUPS)}


def extract_preview(exiftool: str, raw_file: Path, dest: Path) -> Path:
    """Write the largest embedded JPEG of a RAW file to `dest` (RAW decoding is not supported)."""
    for tag in ("-JpgFromRaw", "-PreviewImage", "-OtherImage", "-ThumbnailImage"):
        data = run([exiftool, "-b", tag, str(raw_file)], timeout=60).stdout
        if len(data) > 1024 and data[:2] == b"\xff\xd8":
            dest.write_bytes(data)
            return dest
    raise MediaError("RAW file has no embedded preview")


# ---- typed fields ----------------------------------------------------------------------------


@dataclass
class ImageMetadata:
    taken_at: datetime | None = None
    taken_at_source: str | None = None
    offset_known: bool = False
    camera_make: str | None = None
    camera_model: str | None = None
    lens: str | None = None
    software: str | None = None
    iso: int | None = None
    exposure_time: float | None = None
    f_number: float | None = None
    focal_length: float | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None
    gps_alt: float | None = None
    orientation: int | None = None
    artist: str | None = None
    copyright: str | None = None
    title: str | None = None
    description: str | None = None
    keywords: list[str] = field(default_factory=list)
    icc_profile: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def comparable(self) -> dict[str, Any]:
        """Fields that must survive compression unchanged (used by the metadata check)."""
        d = asdict(self)
        for k in ("raw", "taken_at_source", "software", "orientation"):
            d.pop(k)
        for k in ("gps_lat", "gps_lon", "gps_alt"):
            if d[k] is not None:
                d[k] = round(d[k], 6)
        return d


_DATE_KEYS = (
    "Composite:SubSecDateTimeOriginal",
    "ExifIFD:DateTimeOriginal",
    "XMP-exif:DateTimeOriginal",
    "XMP-photoshop:DateCreated",
    "Composite:SubSecCreateDate",
    "ExifIFD:CreateDate",
    "XMP-xmp:CreateDate",
    "IPTC:DateCreated",
    "Keys:CreationDate",
    "QuickTime:CreateDate",
    "IFD0:ModifyDate",
)
_OFFSET_FOR = {
    "ExifIFD:DateTimeOriginal": "ExifIFD:OffsetTimeOriginal",
    "ExifIFD:CreateDate": "ExifIFD:OffsetTimeDigitized",
    "IFD0:ModifyDate": "ExifIFD:OffsetTime",
}
_DATE_RE = re.compile(
    r"^(\d{4})[:-](\d{2})[:-](\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?(?:\.(\d+))?)?"
    r"\s*(Z|[+-]\d{2}:?\d{2})?$"
)


def parse_exif_datetime(value: Any, default_tz: str = "UTC") -> tuple[datetime, bool] | None:
    """'2024:03:12 14:05:33.25+08:00' → (aware UTC datetime, offset_known)."""
    if not isinstance(value, str):
        return None
    m = _DATE_RE.match(value.strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, off = m.groups()
    try:
        micro = int((frac or "0")[:6].ljust(6, "0"))
        naive = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0), micro)
    except ValueError:  # 0000:00:00 and friends
        return None
    if naive.year < 1826:  # before the first photograph: a broken clock
        return None
    if off:
        if off == "Z":
            tz: timezone | ZoneInfo = UTC
        else:
            sign = -1 if off[0] == "-" else 1
            digits = off[1:].replace(":", "")
            tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
        return naive.replace(tzinfo=tz).astimezone(UTC), True
    try:
        local = ZoneInfo(default_tz)
    except ZoneInfoNotFoundError:
        local = ZoneInfo("UTC")
    return naive.replace(tzinfo=local).astimezone(UTC), False


def _first(tags: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = tags.get(k)
        if v not in (None, "", [], "Unknown"):
            return v
    return None


def _str(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, list):
        v = ", ".join(str(x) for x in v)
    s = str(v).strip().strip("\x00")
    return s or None


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN


def to_metadata(tags: dict[str, Any], *, default_tz: str = "UTC") -> ImageMetadata:
    md = ImageMetadata(raw=tags)

    for key in _DATE_KEYS:
        value = tags.get(key)
        if value is None:
            continue
        offset = tags.get(_OFFSET_FOR.get(key, ""))
        if (
            isinstance(value, str)
            and isinstance(offset, str)
            and not re.search(r"[+-]\d\d:?\d\d$|Z$", value)
        ):
            value = value + offset
        tz = "UTC" if key == "QuickTime:CreateDate" else default_tz  # QuickTime dates are UTC
        parsed = parse_exif_datetime(value, tz)
        if parsed:
            md.taken_at, md.offset_known = parsed
            md.offset_known = md.offset_known or key == "QuickTime:CreateDate"
            md.taken_at_source = key
            break

    md.camera_make = _str(_first(tags, "IFD0:Make", "XMP-tiff:Make"))
    md.camera_model = _str(_first(tags, "IFD0:Model", "XMP-tiff:Model"))
    md.lens = _str(_first(tags, "ExifIFD:LensModel", "Composite:LensID", "XMP-aux:Lens"))
    md.software = _str(_first(tags, "IFD0:Software", "XMP-xmp:CreatorTool"))
    iso = _num(_first(tags, "ExifIFD:ISO", "Composite:ISO", "XMP-exif:ISOSpeedRatings"))
    md.iso = int(iso) if iso is not None else None
    md.exposure_time = _num(_first(tags, "ExifIFD:ExposureTime", "XMP-exif:ExposureTime"))
    md.f_number = _num(_first(tags, "ExifIFD:FNumber", "XMP-exif:FNumber"))
    md.focal_length = _num(_first(tags, "ExifIFD:FocalLength", "XMP-exif:FocalLength"))

    lat = _num(_first(tags, "Composite:GPSLatitude", "XMP-exif:GPSLatitude"))
    lon = _num(_first(tags, "Composite:GPSLongitude", "XMP-exif:GPSLongitude"))
    valid = lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180
    # 0,0 means "no GPS fix" far more often than a photo from the Gulf of Guinea.
    if valid and not (lat == 0 and lon == 0):
        md.gps_lat, md.gps_lon = lat, lon
        md.gps_alt = _num(_first(tags, "Composite:GPSAltitude", "XMP-exif:GPSAltitude"))

    orientation = _num(_first(tags, "IFD0:Orientation", "XMP-tiff:Orientation"))
    md.orientation = int(orientation) if orientation and 1 <= orientation <= 8 else None
    md.artist = _str(_first(tags, "IFD0:Artist", "XMP-dc:Creator", "IPTC:By-line"))
    md.copyright = _str(_first(tags, "IFD0:Copyright", "XMP-dc:Rights", "IPTC:CopyrightNotice"))
    md.title = _str(_first(tags, "XMP-dc:Title", "IPTC:ObjectName"))
    md.description = _str(
        _first(tags, "XMP-dc:Description", "IPTC:Caption-Abstract", "IFD0:ImageDescription")
    )
    kw = _first(tags, "XMP-dc:Subject", "IPTC:Keywords")
    if kw is not None:
        md.keywords = sorted(
            {str(k).strip() for k in (kw if isinstance(kw, list) else [kw]) if str(k).strip()}
        )
    md.icc_profile = _str(_first(tags, "ICC_Profile:ProfileDescription"))
    return md


def write_xmp_sidecar(
    tool: "ExifTool", src: Path, out: Path, extra: dict[str, str | None] | None = None
) -> Path:
    """XMP sidecar with `src`'s metadata (EXIF, IPTC, XMP mapped to XMP) plus `extra` tags,
    e.g. {"XMP-photoshop:City": "Shah Alam"}. Empty values are left out."""
    out.unlink(missing_ok=True)
    args = ["-o", str(out), "-tagsFromFile", str(src), "-xmp:all<all"]
    for tag, value in (extra or {}).items():
        if value:
            args.append(f"-{tag}={value}")
    tool.execute(*args, str(src))
    if not out.exists():
        raise MediaError("exiftool wrote no XMP sidecar")
    return out
