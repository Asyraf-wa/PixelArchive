"""OCR with the Tesseract command line tool (Apache-2.0), English and Malay by default.

Runs `tesseract` as a subprocess with TSV output, so there is no Python dependency and nothing
leaves the machine (AGENTS.md rule 8). Words are grouped into lines; lines that Tesseract is
unsure of, or that are mostly punctuation (the noise it finds in textures), are dropped.
"""

import csv
import io
import shutil
import subprocess
from collections import defaultdict
from functools import cache

import pyvips

from pixelarchive.analysis.base import AnalysisResult, AnalyzerUnavailable, ImageInput, TextOut

TIMEOUT = 120  # seconds per image
MIN_CHARS = 2


@cache
def _languages(binary: str) -> frozenset[str]:
    out = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [binary, "--list-langs"], capture_output=True, text=True, timeout=30, check=False
    )
    lines = (out.stdout or out.stderr).splitlines()
    return frozenset(x.strip() for x in lines[1:] if x.strip())


class TesseractOCR:
    module = "ocr"
    provider = "tesseract"
    model_version = "1"
    requires: tuple[str, ...] = ()
    sources = ("access", "thumb_m")  # text needs pixels: the access copy (2048 px) first

    def __init__(self, model: str = "msa+eng", min_confidence: float = 0.6, **_: object) -> None:
        binary = shutil.which("tesseract")
        if binary is None:
            raise AnalyzerUnavailable("tesseract is not installed (apt install tesseract-ocr)")
        wanted = [x for x in model.split("+") if x]
        missing = [x for x in wanted if x not in _languages(binary)]
        if missing:
            raise AnalyzerUnavailable(
                f"tesseract has no data for {', '.join(missing)} "
                f"(apt install {' '.join('tesseract-ocr-' + m for m in missing)})"
            )
        self.binary = binary
        self.languages = "+".join(wanted)
        self.model = f"tesseract/{self.languages}"
        self.min_confidence = min_confidence

    def load(self, device: str) -> None:
        pass  # a process per image; nothing to keep in memory

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        return [AnalysisResult(texts=self._read(item)) for item in batch]

    def _read(self, item: ImageInput) -> list[TextOut]:
        h, w = item.pixels.shape[:2]
        png = pyvips.Image.new_from_array(item.pixels, interpretation="srgb").write_to_buffer(
            ".png"
        )
        out = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
            [self.binary, "stdin", "stdout", "-l", self.languages, "--psm", "3", "tsv"],
            input=png,
            capture_output=True,
            timeout=TIMEOUT,
            check=False,
        )
        if out.returncode != 0:
            raise RuntimeError(f"tesseract failed: {out.stderr.decode(errors='replace')[:500]}")
        return lines_from_tsv(
            out.stdout.decode("utf-8", errors="replace"), w, h, self.min_confidence
        )


def lines_from_tsv(tsv: str, width: int, height: int, min_confidence: float) -> list[TextOut]:
    """Group Tesseract's words into lines with a box and a mean confidence."""
    words: dict[tuple[int, int, int, int], list[dict[str, str]]] = defaultdict(list)
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        if float(row.get("conf") or -1) < 0:
            continue
        key = (
            int(row["page_num"]),
            int(row["block_num"]),
            int(row["par_num"]),
            int(row["line_num"]),
        )
        words[key].append(row)
    out: list[TextOut] = []
    for key in sorted(words):
        ws = words[key]
        text = " ".join(w["text"].strip() for w in ws)
        alnum = sum(ch.isalnum() for ch in text)
        if alnum < MIN_CHARS or alnum < 0.5 * len(text.replace(" ", "")):
            continue
        conf = sum(float(w["conf"]) for w in ws) / len(ws) / 100.0
        if conf < min_confidence:
            continue
        left = min(int(w["left"]) for w in ws)
        top = min(int(w["top"]) for w in ws)
        right = max(int(w["left"]) + int(w["width"]) for w in ws)
        bottom = max(int(w["top"]) + int(w["height"]) for w in ws)
        bbox = (left / width, top / height, (right - left) / width, (bottom - top) / height)
        out.append(TextOut(text, tuple(round(x, 5) for x in bbox), round(conf, 4)))  # type: ignore[arg-type]
    return out
