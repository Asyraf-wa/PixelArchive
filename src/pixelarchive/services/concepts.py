"""Custom concepts: a curator marks example photos and a small classifier finds the rest.

The classifier is logistic regression on the stored image embeddings (ADR 0009), fitted with
numpy in a second or two, so no model is downloaded and nothing leaves the machine.

- Examples: photos marked as positive or negative on the concept page, plus photos people
  tagged with the concept's tag (positive) and photos where people removed it (negative).
- Training never changes the library: it stores new weights and a preview.
- Applying copies the weights to `applied_*` and queues `concept.apply`, which writes an
  append-only analysis per photo whose result changed (module `concept:<id>`), with a tag of
  `source = concept`. Photos embedded later are scored by the same job.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt
import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Analysis,
    AnalysisStatus,
    Asset,
    AssetStatus,
    Concept,
    Source,
    Tag,
    User,
)
from pixelarchive.i18n import N_
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import audit, webhooks
from pixelarchive.services.search import docs as search_docs
from pixelarchive.services.search import vectors
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

MODULE_PREFIX = "concept:"
PROVIDER = "concept"
MIN_POSITIVES = 3
MAX_EXAMPLES = 500
BACKGROUND = 1000  # random library photos used as extra negatives
PREVIEW = 50
DEFAULT_THRESHOLD = 0.6
L2 = 1e-4  # unit-length embeddings need large weights; sklearn users pick C of 10 to 100 too
MAX_NAME = 100

Vectors = npt.NDArray[np.float32]


class NotReady(ValueError):
    """The concept cannot be trained or applied yet; the message says why."""


def module_for(concept: Concept) -> str:
    return MODULE_PREFIX + concept.id.hex[-24:]  # analyses.module is 32 characters


def _clean_tag(text: str) -> str:
    tag = " ".join(text.split()).lower()
    if not tag:
        raise ValueError(N_("Give the concept a name."))
    if len(tag) > MAX_NAME:
        raise ValueError(N_("Concept names can be at most 100 characters."))
    return tag


# ---------- create, examples, delete ----------


def create(
    s: Session,
    name: str,
    *,
    description: str | None = None,
    positives: Iterable[uuid.UUID] = (),
    negatives: Iterable[uuid.UUID] = (),
    actor: str,
    user: User | None = None,
) -> Concept:
    clean = " ".join(name.split())
    tag = _clean_tag(clean)
    if s.scalar(select(Concept.id).where(Concept.tag == tag)) is not None:
        raise ValueError(N_("A concept with that name already exists."))
    c = Concept(
        name=clean,
        tag=tag,
        description=(description or "").strip() or None,
        positives=[],
        negatives=[],
        threshold=DEFAULT_THRESHOLD,
        stats={},
        created_by=user.id if user else None,
    )
    s.add(c)
    s.flush()
    set_examples(s, c, positives, "positive", actor=None)
    set_examples(s, c, negatives, "negative", actor=None)
    audit.record(
        s,
        actor=actor,
        action="concept.create",
        entity="concept",
        entity_id=c.id,
        after={"name": c.name, "positives": len(c.positives), "negatives": len(c.negatives)},
    )
    return c


def set_examples(
    s: Session,
    c: Concept,
    asset_ids: Iterable[uuid.UUID],
    kind: str,
    *,
    actor: str | None,
) -> int:
    """Mark photos as positive, negative or "none" (not an example). Returns photos changed."""
    if kind not in ("positive", "negative", "none"):
        raise ValueError(N_("Choose positive or negative."))
    ids = [str(i) for i in dict.fromkeys(asset_ids)]
    known = {
        str(i)
        for i in s.scalars(
            select(Asset.id).where(
                Asset.id.in_([uuid.UUID(i) for i in ids]), Asset.status == AssetStatus.READY
            )
        )
    }
    ids = [i for i in ids if i in known]
    pos = [i for i in c.positives if i not in ids]
    neg = [i for i in c.negatives if i not in ids]
    if kind == "positive":
        pos += ids
    elif kind == "negative":
        neg += ids
    if len(pos) + len(neg) > MAX_EXAMPLES:
        raise ValueError(N_("A concept can have at most 500 example photos."))
    changed = len(set(pos) ^ set(c.positives)) + len(set(neg) ^ set(c.negatives))
    if not changed:
        return 0
    c.positives, c.negatives, c.updated_at = pos, neg, utcnow()
    if actor is not None:
        audit.record(
            s,
            actor=actor,
            action="concept.examples",
            entity="concept",
            entity_id=c.id,
            after={"kind": kind, "assets": ids},
        )
    return len(ids)


def delete(s: Session, c: Concept, *, actor: str) -> int:
    """Remove a concept. Its tags stop showing; the analyses stay, as all AI output does."""
    module = module_for(c)
    hidden = list(
        s.scalars(select(Analysis.asset_id).where(Analysis.module == module, Analysis.is_current))
    )
    s.execute(update(Analysis).where(Analysis.module == module).values(is_current=False))
    audit.record(
        s,
        actor=actor,
        action="concept.delete",
        entity="concept",
        entity_id=c.id,
        before={"name": c.name, "version": c.version, "matched": c.matched},
    )
    s.delete(c)
    search_docs.enqueue_refresh(s, hidden)
    return len(hidden)


def assets(s: Session, ids: Sequence[uuid.UUID]) -> list[Asset]:
    if not ids:
        return []
    return list(s.scalars(select(Asset).where(Asset.id.in_(list(ids)))))


def list_all(s: Session) -> list[Concept]:
    return list(s.scalars(select(Concept).order_by(Concept.name)))


def get(s: Session, concept_id: uuid.UUID) -> Concept | None:
    return s.get(Concept, concept_id)


# ---------- training ----------


@dataclass(frozen=True)
class Examples:
    positives: list[uuid.UUID]
    negatives: list[uuid.UUID]
    tagged: int  # positives that come from people's tags
    removed: int  # negatives that come from people removing the tag


def examples(s: Session, c: Concept) -> Examples:
    """Marked examples plus what people did with the same tag elsewhere."""
    marked_pos = [uuid.UUID(i) for i in c.positives]
    marked_neg = [uuid.UUID(i) for i in c.negatives]
    tagged = set(
        s.scalars(
            select(Tag.asset_id).where(
                Tag.name == c.tag, Tag.source == Source.HUMAN, Tag.rejected.is_(False)
            )
        )
    )
    removed = set(
        s.scalars(
            select(Tag.asset_id).where(
                Tag.name == c.tag, Tag.source == Source.HUMAN, Tag.rejected.is_(True)
            )
        )
    )
    neg = set(marked_neg) | (removed - set(marked_pos))
    pos = (set(marked_pos) | tagged) - neg
    return Examples(
        positives=sorted(pos),
        negatives=sorted(neg),
        tagged=len(tagged - set(marked_pos) - neg),
        removed=len(removed - set(marked_neg) - set(marked_pos)),
    )


def sigmoid(z: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    out: npt.NDArray[np.float64] = 0.5 * (1.0 + np.tanh(0.5 * z))  # stable for large |z|
    return out


def fit(
    pos: Vectors, neg: Vectors, background: Vectors, *, l2: float = L2, iterations: int = 30
) -> tuple[npt.NDArray[np.float64], float]:
    """Weighted L2 logistic regression by Newton's method (IRLS).

    Positives together weigh 1 and negatives 2, so a rare concept is not found everywhere;
    marked negatives get half the negative weight when there are any, since they are the
    look-alikes that matter most."""
    neg_all = (
        np.vstack([m for m in (neg, background) if len(m)]) if len(neg) + len(background) else None
    )
    if neg_all is None:
        raise NotReady(N_("There are no other photos to compare with yet."))
    x = np.vstack([pos, neg_all]).astype(np.float64)
    y = np.concatenate([np.ones(len(pos)), np.zeros(len(neg_all))])
    sw = np.empty(len(y))
    sw[: len(pos)] = 1.0 / len(pos)
    if len(neg) and len(background):
        sw[len(pos) : len(pos) + len(neg)] = 1.0 / len(neg)
        sw[len(pos) + len(neg) :] = 1.0 / len(background)
    else:
        sw[len(pos) :] = 2.0 / len(neg_all)
    xa = np.hstack([x, np.ones((len(x), 1))])
    reg = np.full(xa.shape[1], l2)
    reg[-1] = 0.0  # the bias is not shrunk
    beta = np.zeros(xa.shape[1])
    for _ in range(iterations):
        p = sigmoid(xa @ beta)
        grad = xa.T @ (sw * (p - y)) + reg * beta
        hess = (xa * (sw * p * (1 - p))[:, None]).T @ xa + np.diag(reg + 1e-9)
        step = np.linalg.solve(hess, grad)
        beta -= step
        if float(np.abs(step).max()) < 1e-6:
            break
    return beta[:-1], float(beta[-1])


def _vectors(s: Session, model: str, ids: Sequence[uuid.UUID]) -> tuple[list[uuid.UUID], Vectors]:
    m = vectors.matrix(s, model)
    where = {a: i for i, a in enumerate(m.ids)}
    found = [a for a in ids if a in where]
    if not found:
        return [], np.zeros((0, m.vectors.shape[1] if m.vectors.size else 0), np.float32)
    return found, m.vectors[[where[a] for a in found]]


def _reliable_negatives(
    ids: list[uuid.UUID], matrix: Vectors, pos: Vectors, used: set[uuid.UUID]
) -> list[int]:
    """Rows of the library to use as background negatives.

    Unmarked photos are mostly not the concept, but some are, and treating those as negatives
    teaches the model to reject its own examples. A photo is left out when it is as close to
    some example as the examples are to each other (a simple positive-unlabelled guard)."""
    sims = pos @ pos.T
    np.fill_diagonal(sims, -np.inf)
    floor = float(sims.max(axis=1).min()) if len(pos) > 1 else 1.0
    close = (matrix @ pos.T).max(axis=1) >= floor
    return [i for i, a in enumerate(ids) if a not in used and not close[i]]


def train(s: Session, settings: Settings, c: Concept, *, actor: str, seed: int = 0) -> Concept:
    """Fit on the current examples and store the weights. The library is not changed."""
    from pixelarchive.services import analysis  # analysis queues concept jobs

    model = analysis.embed_model(settings)
    if model is None:
        raise NotReady(N_("Concepts need the embed module. Install the ai extra."))
    ex = examples(s, c)
    pos_ids, pos = _vectors(s, model, ex.positives)
    neg_ids, neg = _vectors(s, model, ex.negatives)
    if len(pos_ids) < MIN_POSITIVES:
        raise NotReady(N_("Mark at least 3 analysed photos as examples first."))
    m = vectors.matrix(s, model)
    used = set(pos_ids) | set(neg_ids)
    rest = _reliable_negatives(m.ids, m.vectors, pos, used)
    rng = np.random.default_rng(seed)
    pick: npt.NDArray[np.int64] = (
        rng.choice(np.asarray(rest, dtype=np.int64), size=min(BACKGROUND, len(rest)), replace=False)
        if rest
        else np.zeros(0, dtype=np.int64)
    )
    background = m.vectors[pick] if len(pick) else np.zeros((0, pos.shape[1]), np.float32)
    w, b = fit(pos, neg, background)
    p_pos = sigmoid(pos.astype(np.float64) @ w + b)
    p_neg = sigmoid(neg.astype(np.float64) @ w + b) if len(neg) else np.zeros(0)
    c.model, c.weights, c.bias = model, [float(v) for v in w], b
    c.version += 1
    c.trained_at = c.updated_at = utcnow()
    c.stats = {
        "positives": len(pos_ids),
        "negatives": len(neg_ids),
        "tagged": ex.tagged,
        "removed": ex.removed,
        "background": len(pick),
        "positives_found": int((p_pos >= c.threshold).sum()),
        "negatives_found": int((p_neg >= c.threshold).sum()),
    }
    audit.record(
        s,
        actor=actor,
        action="concept.train",
        entity="concept",
        entity_id=c.id,
        after={"version": c.version, **c.stats},
    )
    return c


# ---------- scoring, preview, apply ----------


def scores(
    s: Session, model: str, weights: Sequence[float], bias: float
) -> tuple[list[uuid.UUID], npt.NDArray[np.float64]]:
    """Probability of the concept for every photo with a current embedding of `model`."""
    m = vectors.matrix(s, model)
    w = np.asarray(weights, dtype=np.float64)
    if not m.ids or m.vectors.shape[1] != len(w):
        return [], np.zeros(0)
    return m.ids, sigmoid(m.vectors.astype(np.float64) @ w + bias)


@dataclass(frozen=True)
class Preview:
    matches: int  # photos at or above the threshold
    scored: int
    top: list[tuple[Asset, float]]  # best matches, most likely first
    unsure: list[tuple[Asset, float]]  # just either side of the threshold: good next examples


def preview(s: Session, c: Concept, threshold: float | None = None, *, k: int = PREVIEW) -> Preview:
    if c.weights is None or c.bias is None or c.model is None:
        raise NotReady(N_("Train the concept first."))
    thr = c.threshold if threshold is None else threshold
    ids, p = scores(s, c.model, c.weights, c.bias)
    ex = examples(s, c)
    examples_ = {str(a) for a in (*ex.positives, *ex.negatives)}
    order = np.argsort(-p)
    top_ids = [(ids[i], float(p[i])) for i in order if p[i] >= thr and str(ids[i]) not in examples_]
    near = np.argsort(np.abs(p - thr))
    unsure_ids = [(ids[i], float(p[i])) for i in near[: k * 4] if str(ids[i]) not in examples_][
        : k // 2
    ]
    want = {a for a, _ in top_ids[:k]} | {a for a, _ in unsure_ids}
    assets = {a.id: a for a in s.scalars(select(Asset).where(Asset.id.in_(want)))}
    return Preview(
        matches=int((p >= thr).sum()),
        scored=len(ids),
        top=[(assets[a], v) for a, v in top_ids[:k] if a in assets],
        unsure=[(assets[a], v) for a, v in unsure_ids if a in assets],
    )


def set_threshold(s: Session, c: Concept, threshold: float, *, actor: str) -> None:
    if not 0.05 <= threshold <= 0.99:
        raise ValueError(N_("The threshold must be between 0.05 and 0.99."))
    before = c.threshold
    c.threshold, c.updated_at = round(threshold, 3), utcnow()
    audit.record(
        s,
        actor=actor,
        action="concept.threshold",
        entity="concept",
        entity_id=c.id,
        before={"threshold": before},
        after={"threshold": c.threshold},
    )


def apply(s: Session, c: Concept, *, actor: str) -> uuid.UUID:
    """Use the trained weights for the library. The tagging runs as a job; returns its id."""
    if c.weights is None or c.bias is None or c.model is None:
        raise NotReady(N_("Train the concept first."))
    c.applied_version, c.applied_model = c.version, c.model
    c.applied_weights, c.applied_bias = list(c.weights), c.bias
    c.applied_threshold, c.applied_at = c.threshold, utcnow()
    audit.record(
        s,
        actor=actor,
        action="concept.apply",
        entity="concept",
        entity_id=c.id,
        after={"version": c.version, "threshold": c.threshold},
    )
    return enqueue_apply(s, c.id)


def enqueue_apply(s: Session, concept_id: uuid.UUID) -> uuid.UUID:
    # Not deduplicated: the job is idempotent and cheap when nothing changed.
    return enqueue(s, "concept.apply", {"concept_id": str(concept_id)}, queue="cpu").id


def enqueue_all_applied(s: Session) -> int:
    """After new embeddings: score them against every applied concept."""
    ids = list(s.scalars(select(Concept.id).where(Concept.applied_version.is_not(None))))
    for cid in ids:
        enqueue_apply(s, cid)
    return len(ids)


@dataclass
class ApplyReport:
    tagged: int = 0
    untagged: int = 0
    updated: int = 0
    unchanged: int = 0


def run_apply(s: Session, c: Concept) -> ApplyReport:
    """Bring every photo's concept result in line with the applied weights.

    A photo gets a new analysis only when its result changes: it newly matches, it no longer
    matches (an empty run hides the old tag), or it matched an older version. Running twice
    writes nothing the second time."""
    report = ApplyReport()
    if c.applied_weights is None or c.applied_bias is None or c.applied_model is None:
        return report
    module = module_for(c)
    version = str(c.applied_version)
    thr = c.applied_threshold if c.applied_threshold is not None else c.threshold
    ids, p = scores(s, c.applied_model, c.applied_weights, c.applied_bias)
    current: dict[uuid.UUID, tuple[str, bool]] = {}
    rows = s.execute(
        select(Analysis.asset_id, Analysis.model_version, Analysis.id).where(
            Analysis.module == module, Analysis.is_current
        )
    ).all()
    tagged_runs = (
        set(
            s.scalars(
                select(Tag.analysis_id).where(Tag.analysis_id.in_([r.id for r in rows]))
            ).all()
        )
        if rows
        else set()
    )
    for r in rows:
        current[r.asset_id] = (r.model_version, r.id in tagged_runs)
    changed: list[uuid.UUID] = []
    for asset_id, prob in zip(ids, p, strict=True):
        match = bool(prob >= thr)
        had_version, had_tag = current.get(asset_id, ("", False))
        if not match and not had_tag:
            continue
        if match and had_tag and had_version == version:
            report.unchanged += 1
            continue
        _write_run(s, c, module, version, asset_id, float(prob) if match else None, thr)
        changed.append(asset_id)
        if match and had_tag:
            report.updated += 1
        elif match:
            report.tagged += 1
        else:
            report.untagged += 1
    # Photos whose embedding disappeared (trashed, re-embedded with another model) lose the tag.
    gone = [a for a, (_, had) in current.items() if had and a not in set(ids)]
    for asset_id in gone:
        _write_run(s, c, module, version, asset_id, None, thr)
        changed.append(asset_id)
        report.untagged += 1
    c.matched = report.tagged + report.updated + report.unchanged
    if changed:
        search_docs.enqueue_refresh(s, changed)
    return report


def _write_run(
    s: Session,
    c: Concept,
    module: str,
    version: str,
    asset_id: uuid.UUID,
    confidence: float | None,
    threshold: float,
) -> None:
    s.execute(
        update(Analysis)
        .where(Analysis.asset_id == asset_id, Analysis.module == module, Analysis.is_current)
        .values(is_current=False)
    )
    run = Analysis(
        asset_id=asset_id,
        module=module,
        provider=PROVIDER,
        model=f"concept: {c.name}",
        model_version=version,
        params={"concept_id": str(c.id), "threshold": threshold, "embedding": c.applied_model},
        status=AnalysisStatus.DONE,
        is_current=True,
        finished_at=utcnow(),
    )
    s.add(run)
    s.flush()
    if confidence is not None:
        s.add(
            Tag(
                asset_id=asset_id,
                analysis_id=run.id,
                name=c.tag,
                lang="",
                confidence=round(confidence, 4),
                source=Source.CONCEPT,
            )
        )


@handler("concept.apply", queue="cpu")
def apply_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with session_scope(ctx.session_factory) as s:
        c = s.get(Concept, uuid.UUID(payload["concept_id"]), with_for_update=True)
        if c is None or c.applied_version is None:
            return {"skipped": True}
        r = run_apply(s, c)
        if r.tagged or r.untagged or r.updated:
            audit.record(
                s,
                actor=audit.SYSTEM,
                action="concept.applied",
                entity="concept",
                entity_id=c.id,
                after={
                    "version": c.applied_version,
                    "tagged": r.tagged,
                    "untagged": r.untagged,
                    "updated": r.updated,
                    "matched": c.matched,
                },
            )
            webhooks.emit(
                s,
                "concept.applied",
                {"concept_id": c.id, "tag": c.tag, "matched": c.matched, "tagged": r.tagged},
            )
        log.info("concept.applied", concept=c.name, **r.__dict__)
        return {**r.__dict__, "matched": c.matched}
