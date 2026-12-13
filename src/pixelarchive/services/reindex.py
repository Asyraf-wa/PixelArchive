"""Re-index control: re-run an AI module on a chosen set of photos, with a dry run first.

A plan says how many photos are in scope, how many already have a current result from the
configured model and version, how many would run, and roughly how long that takes on this
machine (from recent jobs of the same module). Starting it queues ordinary `analysis.run`
jobs, so results stay append-only (ADR 0006) and people's tags and captions are untouched.
"""

import statistics
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.analysis.base import AnalyzerUnavailable
from pixelarchive.config import Settings
from pixelarchive.db.models import Analysis, Asset, AssetStatus, Job, JobStatus
from pixelarchive.i18n import N_
from pixelarchive.services import analysis, audit
from pixelarchive.services.filters import Filters

Which = Literal["outdated", "all"]
# Seconds per photo on a CPU when there is no history yet (measured on a 4-core laptop).
DEFAULT_SECONDS = {
    "embed": 0.5,
    "detect": 0.8,
    "caption": 4.0,
    "quality": 0.2,
    "ocr": 1.5,
    "faces": 0.8,
}
HISTORY = 50  # recent jobs used for the estimate
# A search scope takes the best this many results: a search ranks the whole library, and
# re-running AI on its long tail would be no different from re-running it on everything.
SEARCH_SCOPE = 1000


@dataclass(frozen=True)
class Plan:
    module: str
    provider: str
    model: str
    version: str
    which: Which
    in_scope: int
    current: int  # already analysed by this model and version
    to_run: int
    seconds_per_photo: float
    measured: bool  # estimate from this machine's jobs (else a default)
    asset_ids: tuple[uuid.UUID, ...]
    scope: tuple[tuple[str, str], ...] = ()  # the filters and search that chose the photos
    capped: bool = False  # the search found more than SEARCH_SCOPE photos

    @property
    def estimated_seconds(self) -> int:
        return round(self.to_run * self.seconds_per_photo)


def _scope_ids(s: Session, filters: Filters, ids: Iterable[uuid.UUID] | None) -> list[uuid.UUID]:
    q = filters.apply(select(Asset.id))
    if ids is not None:
        wanted = list(ids)
        if not wanted:
            return []
        q = q.where(Asset.id.in_(wanted))
    q = q.where(Asset.status == AssetStatus.READY)
    return list(s.scalars(q.order_by(Asset.id)))


def seconds_per_photo(s: Session, module: str) -> tuple[float, bool]:
    """Median seconds per photo over recent finished jobs of this module, or a default."""
    jobs = s.scalars(
        select(Job)
        .where(
            Job.kind == "analysis.run",
            Job.status == JobStatus.DONE,
            Job.started_at.is_not(None),
            Job.finished_at.is_not(None),
        )
        .order_by(Job.finished_at.desc())
        .limit(HISTORY * 4)
    ).all()
    per: list[float] = []
    for j in jobs:
        if j.payload.get("module", "embed") != module or not j.started_at or not j.finished_at:
            continue
        n = len(j.payload.get("asset_ids") or []) or 1
        per.append((j.finished_at - j.started_at).total_seconds() / n)
        if len(per) >= HISTORY:
            break
    if not per:
        return DEFAULT_SECONDS.get(module, 1.0), False
    return max(statistics.median(per), 0.01), True


def plan(
    s: Session,
    settings: Settings,
    module: str,
    *,
    filters: Filters | None = None,
    asset_ids: Iterable[uuid.UUID] | None = None,
    which: Which = "outdated",
    query: str = "",
) -> Plan:
    """Dry run. Raises ValueError for an unknown module or one whose extra is missing.
    `query` limits the scope to the best SEARCH_SCOPE photos a search finds."""
    if module not in analysis.MODULES:
        raise ValueError(N_("Unknown AI module."))
    try:
        a = analysis.make_analyzer(settings, module)
    except AnalyzerUnavailable as e:
        raise ValueError(N_("That AI module is not installed on this server.")) from e
    ver = analysis.version(settings, a)
    filters = filters or Filters()
    query = " ".join(query.split())[:500]
    capped = False
    if query:
        found = search_scope(s, settings, query, filters)
        capped = len(found) >= SEARCH_SCOPE
        asset_ids = [i for i in found if asset_ids is None or i in set(asset_ids)]
    ids = _scope_ids(s, filters, asset_ids)
    done: set[uuid.UUID] = set()
    for i in range(0, len(ids), 5000):
        chunk = ids[i : i + 5000]
        done.update(
            s.scalars(
                select(Analysis.asset_id).where(
                    Analysis.asset_id.in_(chunk),
                    Analysis.module == module,
                    Analysis.is_current,
                    Analysis.provider == a.provider,
                    Analysis.model == a.model,
                    Analysis.model_version == ver,
                )
            )
        )
    run = ids if which == "all" else [i for i in ids if i not in done]
    secs, measured = seconds_per_photo(s, module)
    return Plan(
        module=module,
        provider=a.provider,
        model=a.model,
        version=ver,
        which=which,
        in_scope=len(ids),
        current=len(done),
        to_run=len(run),
        seconds_per_photo=secs,
        measured=measured,
        asset_ids=tuple(run),
        scope=tuple(sorted({**filters.to_query(), **({"q": query} if query else {})}.items())),
        capped=capped,
    )


def search_scope(s: Session, settings: Settings, query: str, filters: Filters) -> list[uuid.UUID]:
    """The best SEARCH_SCOPE photos a search finds, within the filters."""
    from pixelarchive.services.search import hybrid

    res = hybrid.search(s, settings, query, filters, limit=SEARCH_SCOPE)
    return [h.asset.id for h in res.hits]


def start(s: Session, settings: Settings, p: Plan, *, actor: str) -> int:
    """Queue the plan's jobs in the caller's transaction. Returns the number of jobs."""
    if not p.asset_ids:
        return 0
    jobs = analysis.enqueue_analysis(
        s, settings, p.asset_ids, module=p.module, force=p.which == "all"
    )
    audit.record(
        s,
        actor=actor,
        action="reindex.start",
        entity="analysis",
        entity_id=p.module,
        after={
            "module": p.module,
            "model": p.model,
            "version": p.version,
            "which": p.which,
            "photos": p.to_run,
            "jobs": jobs,
            "estimated_seconds": p.estimated_seconds,
            "scope": dict(p.scope),
        },
    )
    return jobs
