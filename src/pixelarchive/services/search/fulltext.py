"""Full-text search on `search_docs`: Postgres tsvector ('simple') or SQLite FTS5.

Every query word must match, and the last one also matches as a prefix so results appear
while typing ("kuala lump" finds Kuala Lumpur). Short last words match whole only: as a prefix,
"cat" would find "eye-catching".
"""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

MAX_WORDS = 12
PREFIX_MIN = 4  # shortest last word that also matches as a prefix


@dataclass(frozen=True)
class TextHit:
    asset_id: uuid.UUID
    rank: float  # higher is better


def words(query: str) -> list[str]:
    return re.findall(r"\w+", query.lower())[:MAX_WORDS]


def search(s: Session, query: str, *, k: int = 500) -> list[TextHit]:
    ws = words(query)
    if not ws:
        return []
    if s.get_bind().dialect.name == "postgresql":
        return _pg(s, ws, k)
    return _sqlite(s, ws, k)


def _pg(s: Session, ws: list[str], k: int) -> list[TextHit]:
    # Words are \w+ only, so they are safe inside a tsquery; still passed as a parameter.
    last = ws[-1] + ":*" if len(ws[-1]) >= PREFIX_MIN else ws[-1]
    tsq = " & ".join([*ws[:-1], last])
    rows = s.execute(
        text(
            "SELECT asset_id, ts_rank(to_tsvector('simple', text), q) AS rank "
            "FROM search_docs, to_tsquery('simple', :q) q "
            "WHERE to_tsvector('simple', text) @@ q ORDER BY rank DESC LIMIT :k"
        ),
        {"q": tsq, "k": k},
    ).all()
    return [TextHit(r[0], float(r[1])) for r in rows]


def _sqlite(s: Session, ws: list[str], k: int) -> list[TextHit]:
    # Each word quoted so FTS5 syntax (AND, NEAR, -, :) in user input is taken literally.
    star = "*" if len(ws[-1]) >= PREFIX_MIN else ""
    match = " ".join([f'"{w}"' for w in ws[:-1]] + [f'"{ws[-1]}"{star}'])
    rows = s.execute(
        text(
            "SELECT asset_id, bm25(search_fts) AS r FROM search_fts "
            "WHERE search_fts MATCH :m ORDER BY r LIMIT :k"
        ),
        {"m": match, "k": k},
    ).all()
    return [TextHit(uuid.UUID(hex=r[0]), -float(r[1])) for r in rows]
