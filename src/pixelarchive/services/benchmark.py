"""Search benchmark: how well do queries find the photos people expect, in each language?

A benchmark file lists items, each with the photos it should find (file names or asset ids)
and the same query in several languages. Items that expect nothing ("kucing" in a library
without cats) measure false hits. Besides recall@5 and MRR per language, the report suggests a
text-to-image confidence floor from the raw similarity scores of expected and other photos.

Benchmark files describe people's own photos, so they live with the library, not in the repo
(docs/benchmark.example.json shows the format).
"""

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, AssetStatus
from pixelarchive.services.search import hybrid, vectors

TOP = 5


@dataclass(frozen=True)
class Item:
    name: str
    expect: frozenset[uuid.UUID]
    queries: dict[str, str]  # lang -> query


@dataclass
class QueryResult:
    item: str
    lang: str
    query: str
    expected: int
    found_top: int  # expected photos in the top TOP
    first_rank: int | None  # 1-based rank of the first expected photo
    false_hits: int  # results that were not expected (items expecting nothing)

    @property
    def recall(self) -> float:
        return self.found_top / min(self.expected, TOP) if self.expected else 1.0

    @property
    def reciprocal_rank(self) -> float:
        return 1.0 / self.first_rank if self.first_rank else 0.0


@dataclass
class LangSummary:
    lang: str
    queries: int
    recall_at_5: float
    mrr: float
    false_hits: int


@dataclass
class Report:
    results: list[QueryResult] = field(default_factory=list)
    languages: list[LangSummary] = field(default_factory=list)
    floor_now: float | None = None
    floor_suggested: float | None = None
    positives: list[float] = field(default_factory=list)  # visual scores of expected photos
    negatives: list[float] = field(default_factory=list)  # visual scores of the others


def load(s: Session, path: Path) -> list[Item]:
    """Read a benchmark file; photos are matched by asset id or original file name."""
    data = json.loads(path.read_text(encoding="utf-8"))
    by_name: dict[str, set[uuid.UUID]] = {}
    for aid, name in s.execute(
        select(Asset.id, Asset.original_filename).where(Asset.status == AssetStatus.READY)
    ):
        by_name.setdefault(name, set()).add(aid)
    items = []
    for raw in data["items"]:
        expect: set[uuid.UUID] = set()
        for ref in raw.get("expect", []):
            try:
                expect.add(uuid.UUID(ref))
            except ValueError:
                found = by_name.get(ref)
                if not found:
                    raise ValueError(f"{raw['name']}: no photo named {ref!r}") from None
                expect |= found
        items.append(Item(raw["name"], frozenset(expect), dict(raw["queries"])))
    return items


def run(s: Session, settings: Settings, items: list[Item]) -> Report:
    report = Report()
    emb = hybrid.embedder(settings)
    for item in items:
        for lang, query in item.queries.items():
            res = hybrid.search(s, settings, query, limit=50, emb=emb)
            ids = [h.asset.id for h in res.hits]
            ranks = [i + 1 for i, aid in enumerate(ids) if aid in item.expect]
            report.results.append(
                QueryResult(
                    item=item.name,
                    lang=lang,
                    query=query,
                    expected=len(item.expect),
                    found_top=sum(1 for aid in ids[:TOP] if aid in item.expect),
                    first_rank=ranks[0] if ranks else None,
                    false_hits=0 if item.expect else len(ids),
                )
            )
            if emb is not None:
                _collect_scores(s, emb, query, item, report)
    if emb is not None:
        report.floor_now = hybrid.text_floor(emb, settings)
        report.floor_suggested = suggest_floor(report.positives, report.negatives)
    report.languages = _summaries(report.results)
    return report


def _collect_scores(s: Session, emb: Any, query: str, item: Item, report: Report) -> None:
    [qv] = emb.embed_text([query])
    for n in vectors.nearest(s, emb.model, qv, k=100_000, min_score=-1.0):
        (report.positives if n.asset_id in item.expect else report.negatives).append(n.score)


def suggest_floor(positives: list[float], negatives: list[float]) -> float | None:
    """The cut that best separates expected photos from the rest (highest F1)."""
    if not positives:
        return None
    best, best_f1 = None, -1.0
    for cut in sorted(set(positives)):
        tp = sum(1 for p in positives if p >= cut)
        fp = sum(1 for n in negatives if n >= cut)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / len(positives)
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        if f1 > best_f1:
            best, best_f1 = cut, f1
    return None if best is None else round(best - 0.001, 3)  # keep the cut photo itself


def _summaries(results: list[QueryResult]) -> list[LangSummary]:
    out = []
    for lang in sorted({r.lang for r in results}):
        rows = [r for r in results if r.lang == lang]
        scored = [r for r in rows if r.expected]
        out.append(
            LangSummary(
                lang=lang,
                queries=len(rows),
                recall_at_5=round(sum(r.recall for r in scored) / len(scored), 3)
                if scored
                else 0.0,
                mrr=round(sum(r.reciprocal_rank for r in scored) / len(scored), 3)
                if scored
                else 0.0,
                false_hits=sum(r.false_hits for r in rows),
            )
        )
    return out
