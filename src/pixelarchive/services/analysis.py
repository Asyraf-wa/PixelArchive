"""Run analyzers on assets and store the results append-only (ADR 0006, AGENTS.md rules 3, 6).

One `analysis.run` job handles a batch of assets for one module. The analyzer is loaded once
per worker and kept (`ctx.resources`). Each asset gets a new `analyses` row; it becomes
`is_current` only after its results are stored, and older rows stay until pruned.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

import numpy as np
import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from pixelarchive.analysis import memory, registry
from pixelarchive.analysis.base import (
    AnalysisResult,
    Analyzer,
    AnalyzerUnavailable,
    CaptionOut,
    ImageInput,
    TextEmbedder,
    Translator,
    Vector,
)
from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Analysis,
    AnalysisStatus,
    Asset,
    AssetStatus,
    Caption,
    Detection,
    Embedding,
    Face,
    FileRole,
    OcrBlock,
    QualityScore,
    Source,
    Tag,
)
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.media.pixels import rgb_pixels
from pixelarchive.services import audit, quality, resources, sensitive, webhooks
from pixelarchive.services.search import docs as search_docs
from pixelarchive.services.search import vectors
from pixelarchive.timeutil import utcnow

log = structlog.get_logger()
MODULES = ("embed", "detect", "caption", "quality", "ocr", "faces")
# Modules whose results feed the search text, so a finished run refreshes it.
SEARCHABLE = ("detect", "caption", "ocr")
# Renditions to analyse, best first: 1024 px is plenty for 224-512 px models.
SOURCE_ROLES = (FileRole.THUMB_M, FileRole.ACCESS)


def provider_name(settings: Settings, module: str) -> str:
    if module not in MODULES:
        raise KeyError(f"unknown analysis module {module!r}")
    provider: str = getattr(settings.analysis, f"{module}_provider")
    return f"{module}.{provider}"


def make_analyzer(settings: Settings, module: str) -> Analyzer:
    """A new analyzer for `module` from settings (not loaded). Raises AnalyzerUnavailable."""
    cfg = settings.analysis
    options: dict[str, object] = {
        "model": getattr(cfg, f"{module}_model"),
        "cache_dir": settings.resolved_model_dir,
    }
    if module == "detect":
        options["min_confidence"] = cfg.detect_min_confidence
    if module == "ocr":
        options["min_confidence"] = cfg.ocr_min_confidence
    if module == "faces":
        options["min_confidence"] = cfg.faces_min_confidence
        options["min_size"] = cfg.faces_min_size
    if module == "quality":
        options.pop("model")
    return registry.create(provider_name(settings, module), **options)


def embed_model(settings: Settings) -> str | None:
    """Model id of the configured embedder, or None when the provider is not installed."""
    try:
        return make_analyzer(settings, "embed").model
    except AnalyzerUnavailable:
        return None


def analyzer(ctx: JobContext, module: str) -> Analyzer:
    """The worker's loaded analyzer for `module`, kept for later jobs."""

    def make() -> Analyzer:
        a = make_analyzer(ctx.settings, module)
        a.load(ctx.settings.analysis.device)
        return a

    return cast(Analyzer, ctx.resource(f"analyzer:{module}", make))


def _current(s: Session, asset_id: uuid.UUID, module: str) -> Analysis | None:
    return s.scalar(
        select(Analysis).where(
            Analysis.asset_id == asset_id, Analysis.module == module, Analysis.is_current
        )
    )


def translator(ctx: JobContext) -> Translator | None:
    """The worker's loaded caption translator, or None when it is off or not installed."""
    if not ctx.settings.analysis.caption_languages:
        return None

    def make() -> Translator:
        t = make_translator(ctx.settings)
        t.load(ctx.settings.analysis.device)
        return t

    try:
        return cast(Translator, ctx.resource("translator", make))
    except AnalyzerUnavailable as e:
        log.warning("translator.unavailable", error=str(e))
        return None


def make_translator(settings: Settings) -> Translator:
    cfg = settings.analysis
    return registry.create_translator(
        f"translate.{cfg.translate_provider}",
        model=cfg.translate_model,
        cache_dir=settings.resolved_model_dir,
    )


def version(settings: Settings, a: Analyzer) -> str:
    """The analyzer's version as stored on its runs. Captions add the languages they are
    translated into ("2+ms"), so changing those languages makes the captions due again."""
    if a.module != "caption" or not settings.analysis.caption_languages:
        return a.model_version
    try:
        make_translator(settings)
    except AnalyzerUnavailable:
        return a.model_version
    return "+".join([a.model_version, *sorted(settings.analysis.caption_languages)])


def is_done(s: Session, asset_id: uuid.UUID, a: Analyzer, settings: Settings) -> bool:
    cur = _current(s, asset_id, a.module)
    return bool(
        cur
        and cur.provider == a.provider
        and cur.model == a.model
        and cur.model_version == version(settings, a)
    )


def analyze_in_parts(
    ctx: JobContext, a: Analyzer, inputs: list[ImageInput]
) -> list[AnalysisResult]:
    """`a.analyze`, with as many photos at once as fit in memory (ADR 0025)."""
    name = f"{a.module}.{a.provider}"
    key = f"batch:{name}"  # the most that worked, kept for this worker's later jobs
    most: int = ctx.resources.get(key, ctx.settings.analysis.batch_size)
    # A worker killed for its memory leaves no error, only a job on its second attempt.
    most = max(1, most // 4 ** (ctx.attempt - 1))
    on_gpu = str(getattr(a, "_device", "cpu")).startswith("cuda")  # has its own memory
    results: list[AnalysisResult] = []
    while len(results) < len(inputs):
        size = most if on_gpu else memory.batch_size(name, most, free=memory.available())
        part = inputs[len(results) : len(results) + size]
        failed: Exception | None = None
        try:
            results += a.analyze(part)
        except Exception as e:
            if len(part) == 1 or not memory.is_out_of_memory(e):
                raise
            failed = e
        if failed is not None:  # outside `except`: the traceback holds on to the memory
            most = ctx.resources[key] = max(1, len(part) // 2)
            log.warning("analysis.out_of_memory", analyzer=name, photos=len(part), retry=most)
            failed = None
            memory.release()
    return results


@dataclass
class BatchReport:
    done: int = 0
    skipped: int = 0
    failed: int = 0
    runs: dict[uuid.UUID, uuid.UUID] = field(default_factory=dict)  # asset -> run stored


def run_batch(
    ctx: JobContext,
    asset_ids: Sequence[uuid.UUID],
    module: str,
    *,
    force: bool = False,
    trial: bool = False,
) -> BatchReport:
    """Run `module` on the assets and make each result current. A `trial` run (ADR 0021)
    stores its results but leaves them not current, so nothing anyone sees changes: they
    exist only to be compared with the current results before a re-index."""
    a = analyzer(ctx, module)
    store = resources.storage(ctx)
    report = BatchReport()

    run_version = version(ctx.settings, a)
    # Most models want ~1024 px; an analyzer may ask for others (OCR reads the access copy).
    roles = [FileRole(r) for r in getattr(a, "sources", ())] or list(SOURCE_ROLES)
    run_params: dict[str, object] = {}
    if a.module == "caption" and (t := translator(ctx)) is not None:
        run_params = {"translator": t.model, "languages": ctx.settings.analysis.caption_languages}
    # 1. Pick the assets that still need this analyzer and start a run for each.
    inputs: list[ImageInput] = []
    runs: dict[uuid.UUID, uuid.UUID] = {}
    with session_scope(ctx.session_factory) as s:
        for aid in asset_ids:
            asset = s.get(Asset, aid)
            if asset is None or asset.status != AssetStatus.READY:
                report.skipped += 1
                continue
            if not (force or trial) and is_done(s, aid, a, ctx.settings):
                report.skipped += 1
                continue
            source = next((f for r in roles if (f := asset.file(r))), None)
            if source is None:
                report.skipped += 1
                continue
            with store.open(source.storage_key) as fh:
                pixels = rgb_pixels(fh.read())
            run = Analysis(
                asset_id=aid,
                module=a.module,
                provider=a.provider,
                model=a.model,
                model_version=run_version,
                params={"source": source.role, **run_params, **({"trial": True} if trial else {})},
                status=AnalysisStatus.RUNNING,
            )
            s.add(run)
            s.flush()
            runs[aid] = run.id
            inputs.append(ImageInput(aid, pixels))
    if not inputs:
        return report

    # 2. Run the model outside any transaction.
    try:
        results = analyze_in_parts(ctx, a, inputs)
        if a.module == "caption":
            _translate_captions(ctx, results)
    except Exception as e:
        with session_scope(ctx.session_factory) as s:
            s.execute(
                update(Analysis)
                .where(Analysis.id.in_(list(runs.values())))
                .values(status=AnalysisStatus.FAILED, error=str(e)[:2000], finished_at=utcnow())
            )
        raise

    # 3. Store results and move `is_current`, one transaction for the batch.
    with session_scope(ctx.session_factory) as s:
        toward = _aesthetic_direction(ctx) if a.module == "quality" else None
        for item, result in zip(inputs, results, strict=True):
            run_id = runs[item.asset_id]
            _store(s, item.asset_id, run_id, result, getattr(a, "languages", ""))
            report.runs[item.asset_id] = run_id
            if trial:
                s.execute(
                    update(Analysis)
                    .where(Analysis.id == run_id)
                    .values(status=AnalysisStatus.DONE, finished_at=utcnow())
                )
                report.done += 1
                continue
            if result.faces:
                from pixelarchive.services import people

                people.carry_over(s, item.asset_id, run_id)
            if result.quality is not None:
                _store_quality(ctx, s, item.asset_id, run_id, result, toward)
            if result.embedding is not None:
                s.add(
                    Embedding(
                        asset_id=item.asset_id,
                        analysis_id=run_id,
                        model=a.model,
                        dim=int(result.embedding.shape[0]),
                        vector=result.embedding.tolist(),
                    )
                )
                vectors.ensure_index(s, a.model, int(result.embedding.shape[0]))
            s.execute(
                update(Analysis)
                .where(
                    Analysis.asset_id == item.asset_id,
                    Analysis.module == a.module,
                    Analysis.id != run_id,
                )
                .values(is_current=False)
            )
            s.execute(
                update(Analysis)
                .where(Analysis.id == run_id)
                .values(status=AnalysisStatus.DONE, is_current=True, finished_at=utcnow())
            )
            audit.record(
                s,
                actor=audit.SYSTEM,
                action=f"analysis.{a.module}",
                entity="asset",
                entity_id=item.asset_id,
                after={"analysis": str(run_id), "provider": a.provider, "model": a.model},
            )
            webhooks.emit(
                s,
                "analysis.completed",
                {"asset_id": item.asset_id, "module": a.module, "model": a.model},
            )
            report.done += 1
        if trial:
            audit.record(
                s,
                actor=audit.SYSTEM,
                action="analysis.trial.done",
                entity="analysis",
                entity_id=a.module,
                after={"model": a.model, "version": run_version, "photos": report.done},
            )
            return report
        done = [i.asset_id for i in inputs]
        if a.module in SEARCHABLE and report.done:
            search_docs.enqueue_refresh(s, done)
        if a.module == "faces" and report.done:
            from pixelarchive.services import people

            people.enqueue_cluster(s)
        if a.module == "embed" and report.done:
            from pixelarchive.services import concepts  # concepts reads embed settings from here

            concepts.enqueue_all_applied(s)
        for module in dependents(ctx.settings, a.module):
            # Inputs changed, so re-run what was built on them even if its version did not.
            enqueue_analysis(s, ctx.settings, done, module=module, force=True)
    return report


def requires(settings: Settings, module: str) -> tuple[str, ...]:
    try:
        return tuple(make_analyzer(settings, module).requires)
    except AnalyzerUnavailable:
        return ()


def installed(settings: Settings, module: str) -> bool:
    try:
        make_analyzer(settings, module)
    except AnalyzerUnavailable:
        return False
    return True


def roots(settings: Settings) -> list[str]:
    """Configured modules to start on a new photo: those not waiting for another module that
    will run. Without the `ai` extra there is no embedding, so quality starts at once."""
    on = [m for m in settings.analysis.modules if installed(settings, m)]
    return [m for m in on if not any(r in on for r in requires(settings, m))]


def dependents(settings: Settings, module: str) -> list[str]:
    """Configured modules to run once `module` has finished on a photo."""
    return [m for m in settings.analysis.modules if module in requires(settings, m)]


def _aesthetic_direction(ctx: JobContext) -> Vector | None:
    """The embedder's "good photo" direction, or None when there is no text embedder."""
    try:
        embedder = analyzer(ctx, "embed")
    except AnalyzerUnavailable:
        return None
    if not isinstance(embedder, TextEmbedder):
        return None
    return quality.direction(embedder)


def _store_quality(
    ctx: JobContext,
    s: Session,
    asset_id: uuid.UUID,
    run_id: uuid.UUID,
    result: AnalysisResult,
    toward: Vector | None,
) -> None:
    q = result.quality
    assert q is not None
    aesthetic = None
    if toward is not None:
        model = make_analyzer(ctx.settings, "embed").model
        vec = vectors.current_vector(s, asset_id, model)
        if vec is not None:
            aesthetic = quality.aesthetic(vec, toward)
    s.add(
        QualityScore(
            asset_id=asset_id,
            analysis_id=run_id,
            sharpness=q.sharpness,
            exposure=q.exposure,
            aesthetic=aesthetic,
            score=quality.combine(q.sharpness, q.exposure, aesthetic),
            details=q.details,
        )
    )


def _translate_captions(ctx: JobContext, results: list[AnalysisResult]) -> None:
    """Add translations of the English captions to each result (same run, `lang` set)."""
    t = translator(ctx)
    if t is None:
        return
    english = [(r, c) for r in results for c in r.captions if c.lang == "en"]
    if not english:
        return
    for lang in ctx.settings.analysis.caption_languages:
        if lang == "en":
            continue
        texts = t.translate([c.text for _, c in english], lang)
        for (result, c), text in zip(english, texts, strict=True):
            if text.strip():
                result.captions.append(CaptionOut(lang, c.kind, text.strip()))


def _store(
    s: Session, asset_id: uuid.UUID, run_id: uuid.UUID, result: AnalysisResult, lang: str = ""
) -> None:
    """The run's children: new rows only (AGENTS.md rule 3). Human rows are never touched."""
    for c in result.captions:
        s.add(
            Caption(
                asset_id=asset_id,
                analysis_id=run_id,
                lang=c.lang,
                kind=c.kind,
                text=c.text.strip(),
                source=Source.AI,
            )
        )
    for d in result.detections:
        s.add(
            Detection(
                asset_id=asset_id,
                analysis_id=run_id,
                label=d.label,
                bbox=[round(float(x), 5) for x in d.bbox],
                confidence=float(d.confidence),
            )
        )
    for line in result.texts:
        s.add(
            OcrBlock(
                asset_id=asset_id,
                analysis_id=run_id,
                text=line.text.strip(),
                bbox=[round(float(x), 5) for x in line.bbox],
                lang=lang,
                confidence=float(line.confidence),
                sensitive=sensitive.kind_of(line.text),
            )
        )
    for face in result.faces:
        s.add(
            Face(
                asset_id=asset_id,
                analysis_id=run_id,
                bbox=[round(float(x), 5) for x in face.bbox],
                landmarks=[round(float(x), 5) for x in face.landmarks],
                confidence=float(face.confidence),
                embedding=np.asarray(face.embedding, dtype=np.float32).tobytes(),
            )
        )
    for tag in result.tags:
        s.add(
            Tag(
                asset_id=asset_id,
                analysis_id=run_id,
                name=tag.name.strip().lower()[:100],
                lang=tag.lang,
                confidence=float(tag.confidence),
                source=Source.AI,
            )
        )


@handler("analysis.run", queue="gpu")
def run_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    ids = [uuid.UUID(x) for x in payload["asset_ids"]]
    try:
        analyzer(ctx, payload.get("module", "embed"))
    except AnalyzerUnavailable as e:  # retrying will not install the extra
        raise PermanentError(str(e)) from e
    r = run_batch(ctx, ids, payload.get("module", "embed"), force=bool(payload.get("force")))
    return {"done": r.done, "skipped": r.skipped}


def enqueue_analysis(
    s: Session,
    settings: Settings,
    asset_ids: Iterable[uuid.UUID],
    *,
    module: str = "embed",
    force: bool = False,
) -> int:
    """Queue `module` for these assets in batches. Returns the number of jobs (0 when the
    provider is not installed: analysis is optional)."""
    try:
        a = make_analyzer(settings, module)
    except AnalyzerUnavailable as e:
        log.warning("analysis.unavailable", module=module, error=str(e))
        return 0
    ids = list(asset_ids)
    size = settings.analysis.batch_size
    jobs = 0
    for i in range(0, len(ids), size):
        chunk = ids[i : i + size]
        key = None
        if len(chunk) == 1 and not force:
            # One job per (asset, step, version): repeats of the same work are dropped.
            key = f"{chunk[0]}:{module}:{a.provider}:{a.model}:v{version(settings, a)}"
        enqueue(
            s,
            "analysis.run",
            {"asset_ids": [str(x) for x in chunk], "module": module, "force": force},
            queue=settings.analysis.queue,
            dedupe_key=key,
        )
        jobs += 1
    return jobs


def missing(s: Session, settings: Settings, module: str = "embed") -> list[uuid.UUID]:
    """Ready assets without a current run of the configured analyzer for `module`."""
    a = make_analyzer(settings, module)
    done = select(Analysis.asset_id).where(
        Analysis.module == module,
        Analysis.is_current,
        Analysis.provider == a.provider,
        Analysis.model == a.model,
        Analysis.model_version == version(settings, a),
    )
    q = select(Asset.id).where(Asset.status == AssetStatus.READY, Asset.id.not_in(done))
    return list(s.scalars(q.order_by(Asset.id)))
