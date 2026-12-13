"""Compare a changed AI model with the current results before re-indexing (ADR 0021).

After the configured model or version changes, the AI re-index page can first run it on a
few photos from the chosen scope. Those runs are stored like any other (append-only) but
never made current, so tags, captions, search and exports stay as they are. The compare
page shows each photo's current result next to the trial one; re-indexing for real is the
ordinary re-index.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.analysis.base import AnalyzerUnavailable
from pixelarchive.config import Settings
from pixelarchive.db.models import (
    Analysis,
    Asset,
    Caption,
    Detection,
    Job,
    JobStatus,
    OcrBlock,
    Tag,
)
from pixelarchive.i18n import N_
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.services import analysis, audit
from pixelarchive.services.reindex import Plan

KIND = "analysis.trial"
# Modules whose results a person can read and judge; embeddings and scores are numbers.
MODULES = ("caption", "detect", "ocr")
SAMPLES = 8


def samples(ids: Sequence[uuid.UUID], n: int = SAMPLES) -> list[uuid.UUID]:
    """`n` photos spread evenly over the scope, so one busy day does not fill the trial."""
    if len(ids) <= n:
        return list(ids)
    step = len(ids) / n
    return [ids[int(i * step)] for i in range(n)]


def start(s: Session, settings: Settings, p: Plan, *, actor: str) -> uuid.UUID:
    """Queue a trial of the configured model on a few photos the plan would run. Returns the
    job id, which is also the trial's id."""
    if p.module not in MODULES:
        raise ValueError(N_("Only captions, objects and text can be compared before a re-index."))
    pick = samples(p.asset_ids)
    if not pick:
        raise ValueError(N_("No photo in scope would change: nothing to compare."))
    current = s.execute(
        select(Analysis.asset_id, Analysis.id).where(
            Analysis.asset_id.in_(pick), Analysis.module == p.module, Analysis.is_current
        )
    ).all()
    job = enqueue(
        s,
        KIND,
        {
            "asset_ids": [str(i) for i in pick],
            "module": p.module,
            "before": {str(a): str(r) for a, r in current},
            "model": p.model,
            "version": p.version,
            "which": p.which,
            "scope": dict(p.scope),
            "to_run": p.to_run,
        },
        queue=settings.analysis.queue,
        max_attempts=2,
    )
    audit.record(
        s,
        actor=actor,
        action="analysis.trial",
        entity="analysis",
        entity_id=p.module,
        after={"model": p.model, "version": p.version, "photos": len(pick), "job": str(job.id)},
    )
    return job.id


@handler(KIND, queue="gpu")
def trial_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    module = str(payload["module"])
    try:
        analysis.analyzer(ctx, module)
    except AnalyzerUnavailable as e:
        raise PermanentError(str(e)) from e
    ids = [uuid.UUID(x) for x in payload["asset_ids"]]
    r = analysis.run_batch(ctx, ids, module, trial=True)
    return {"runs": {str(a): str(run) for a, run in r.runs.items()}, "done": r.done}


@dataclass
class Result:
    model: str
    version: str
    captions: list[tuple[str, str, str]] = field(default_factory=list)  # kind, lang, text
    labels: list[tuple[str, float]] = field(default_factory=list)  # tags and objects
    texts: list[str] = field(default_factory=list)

    def same_as(self, other: "Result | None") -> bool:
        if other is None:
            return False
        return (
            sorted(self.captions) == sorted(other.captions)
            and sorted(n for n, _ in self.labels) == sorted(n for n, _ in other.labels)
            and self.texts == other.texts
        )


@dataclass
class Row:
    asset: Asset
    before: Result | None
    after: Result | None

    @property
    def changed(self) -> bool:
        return self.after is not None and not self.after.same_as(self.before)


@dataclass
class TrialView:
    job: Job
    module: str
    model: str
    version: str
    rows: list[Row]
    scope: dict[str, str]
    which: str
    to_run: int

    @property
    def finished(self) -> bool:
        return self.job.status in (JobStatus.DONE, JobStatus.DEAD)

    @property
    def gave_up(self) -> bool:
        return self.job.status == JobStatus.DEAD

    @property
    def changed(self) -> int:
        return sum(r.changed for r in self.rows)


def _result(s: Session, run_id: uuid.UUID | None) -> Result | None:
    run = s.get(Analysis, run_id) if run_id else None
    if run is None:
        return None
    out = Result(run.model, run.model_version)
    out.captions = [
        (c.kind, c.lang, c.text)
        for c in s.scalars(
            select(Caption)
            .where(Caption.analysis_id == run.id)
            .order_by(Caption.kind, Caption.lang)
        )
    ]
    labels: dict[str, float] = {}
    for t in s.scalars(select(Tag).where(Tag.analysis_id == run.id)):
        labels[t.name] = max(labels.get(t.name, 0.0), t.confidence or 0.0)
    for d in s.scalars(select(Detection).where(Detection.analysis_id == run.id)):
        name = d.label.lower()
        labels[name] = max(labels.get(name, 0.0), d.confidence)
    out.labels = sorted(labels.items(), key=lambda kv: -kv[1])
    out.texts = [
        b.text for b in s.scalars(select(OcrBlock).where(OcrBlock.analysis_id == run.id)) if b.text
    ]
    return out


def view(s: Session, job_id: uuid.UUID) -> TrialView | None:
    job = s.get(Job, job_id)
    if job is None or job.kind != KIND:
        return None
    p = job.payload
    runs = (job.result or {}).get("runs", {})
    rows = []
    for raw in p["asset_ids"]:
        asset = s.get(Asset, uuid.UUID(raw))
        if asset is None:
            continue
        before = p.get("before", {}).get(raw)
        after = runs.get(raw)
        rows.append(
            Row(
                asset,
                _result(s, uuid.UUID(before) if before else None),
                _result(s, uuid.UUID(after) if after else None),
            )
        )
    return TrialView(
        job=job,
        module=str(p["module"]),
        model=str(p.get("model", "")),
        version=str(p.get("version", "")),
        rows=rows,
        scope=dict(p.get("scope", {})),
        which=str(p.get("which", "outdated")),
        to_run=int(p.get("to_run", 0)),
    )
