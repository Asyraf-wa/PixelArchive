"""Sensitive data in text read from photos (ADR 0013): Malaysian IC numbers and payment cards.

Pure functions, no models: a pattern plus a check that rules out most look-alikes (a real
birth date and place-of-birth code for an IC, the Luhn digit for a card). Runs where OCR
text is stored, so every line carries the kind it holds ("" for none).

What it is used for: lines that hold one are blacked out in exports (by default), their
digits are masked over MCP, and the photo can be found with the "Sensitive data" filter.
The person who owns the archive still sees the text in the viewer.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from pixelarchive.i18n import N_

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from pixelarchive.media import redact

MY_IC = "my_ic"
CARD = "card"
LABELS = {MY_IC: N_("IC number"), CARD: N_("Card number")}
MASK = "•"

# YYMMDD-PB-###G, written with dashes, spaces or nothing between the parts.
_IC = re.compile(r"(?<![\d-])(\d{6})[ -]?(\d{2})[ -]?(\d{4})(?![\d-])")
# 13-19 digits, maybe in groups of 4 (4111 1111 1111 1111).
_CARD = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")

# Place-of-birth codes the National Registration Department gives out (states, then
# countries and regions); 00, 17-20, 69, 70, 73, 80, 81, 94-97 are not used.
_PLACES = {
    *range(1, 17),
    *range(21, 60),
    *range(60, 69),
    71,
    72,
    *range(74, 80),
    *range(82, 94),
    98,
    99,
}


@dataclass(frozen=True)
class Found:
    kind: str
    start: int
    end: int


def _born(yymmdd: str) -> bool:
    yy, mm, dd = int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:])
    for century in (1900, 2000):  # a valid day in either century is enough
        try:
            date(century + yy, mm, dd)
        except ValueError:
            continue
        return True
    return False


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def find(text: str) -> list[Found]:
    """Every IC or card number in `text`, in order."""
    out: list[Found] = []
    for m in _IC.finditer(text):
        if _born(m.group(1)) and int(m.group(2)) in _PLACES:
            out.append(Found(MY_IC, m.start(), m.end()))
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if len(set(digits)) == 1 or not _luhn(digits):
            continue
        if any(f.start < m.end() and m.start() < f.end for f in out):
            continue  # already an IC
        out.append(Found(CARD, m.start(), m.end()))
    return sorted(out, key=lambda f: f.start)


# Words printed on identity and payment cards. With an ID number on the same photo they mean
# the photo is of the card itself, so its name, address and portrait are personal too.
_CARD_WORDS = re.compile(
    r"KAD\s*PENGENALAN|MY\s*KAD|MY\s*KID|MY\s*PR|MY\s*TENTERA|IDENTITY\s*CARD|"
    r"WARGANEGARA|VALID\s*(?:THRU|FROM)|GOOD\s*THRU|MASTERCARD|\bVISA\b|\bDEBIT\b",
    re.IGNORECASE,
)


def is_card(lines: list[str]) -> bool:
    """Whether these lines, read from one photo, look like an identity or payment card: an
    ID number plus words printed on such cards."""
    return any(kind_of(t) for t in lines) and any(_CARD_WORDS.search(t) for t in lines)


def kind_of(text: str) -> str:
    """The first kind of sensitive data in `text`, or "" when there is none."""
    found = find(text)
    return found[0].kind if found else ""


def mask(text: str) -> str:
    """`text` with the digits of every IC or card number replaced, separators kept."""
    found = find(text)
    if not found:
        return text
    chars = list(text)
    for f in found:
        for i in range(f.start, f.end):
            if chars[i].isdigit():
                chars[i] = MASK
    return "".join(chars)


# ---------- what to hide in a photo ----------


def regions(s: "Session", asset_id: uuid.UUID, *, ids: bool, faces: bool) -> list["redact.Region"]:
    """Boxes to hide in this photo: lines holding an ID number, and with `faces` every face
    found. A photo of an ID or payment card is hidden whole: OCR misses some of the small
    print (names, addresses), so covering only the lines it read would leave them."""
    from sqlalchemy import select

    from pixelarchive.db.models import Analysis, Face, OcrBlock
    from pixelarchive.media import redact

    out: list[redact.Region] = []
    if ids:
        lines = s.scalars(
            select(OcrBlock)
            .join(Analysis, (Analysis.id == OcrBlock.analysis_id) & Analysis.is_current)
            .where(OcrBlock.asset_id == asset_id)
        ).all()
        if is_card([b.text for b in lines]):
            return [redact.Region("card", (0.0, 0.0, 1.0, 1.0))]
        out.extend(redact.Region("id", _box(b.bbox)) for b in lines if b.sensitive)
    if faces:
        boxes = s.scalars(
            select(Face.bbox)
            .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
            .where(Face.asset_id == asset_id)
        )
        out.extend(redact.Region("face", _box(b)) for b in boxes)
    return out


def _box(b: list[float]) -> tuple[float, float, float, float]:
    return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
