"""People: faces grouped by who they are (ADR 0012).

Faces come from the opt-in `faces` analysis module and are append-only like all AI output.
Grouping them into people is a separate, changeable index:

1. A new face joins a known person when it is close enough to that person's faces
   (`analysis.faces_match`, cosine similarity; per provider by default, see LIMITS).
2. Faces left over are grouped by average-linkage clustering (`analysis.faces_cluster`);
   each group of two or more becomes a new, unnamed person.
3. A person's decisions win: faces moved or merged by someone (`assigned_by = "human"`) are
   never regrouped (AGENTS.md rule 4), and names are only set by people.

Face data never leaves the machine (rule 8). Turning the module off offers `purge_all`.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt
import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Analysis,
    AnalysisStatus,
    Asset,
    AssetStatus,
    Face,
    FileRole,
    Job,
    JobStatus,
    Person,
)
from pixelarchive.i18n import N_
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import audit
from pixelarchive.storage import Storage

log = structlog.get_logger(__name__)
MIN_CLUSTER = 2  # a face seen once is not a person yet


@dataclass(frozen=True)
class Limits:
    match: float  # a new face joins a known person at this cosine similarity
    cluster: float  # average similarity for loose faces to form a new person
    suggest: float  # "Who is this?" offers people at least this alike


# Each model scores the same pair of faces differently. SFace: family members 0.45-0.55, the
# same person usually 0.6 and up (a wrong merge is harder to notice than a split, which
# "Merge" fixes). ArcFace (InsightFace): the same person usually 0.4 and up, others below 0.3.
LIMITS = {
    "sface": Limits(match=0.65, cluster=0.6, suggest=0.3),
    "insightface": Limits(match=0.45, cluster=0.4, suggest=0.25),
}


def limits(settings: Settings) -> Limits:
    cfg = settings.analysis
    base = LIMITS.get(cfg.faces_provider, LIMITS["sface"])
    return Limits(
        match=base.match if cfg.faces_match is None else cfg.faces_match,
        cluster=base.cluster if cfg.faces_cluster is None else cfg.faces_cluster,
        suggest=base.suggest,
    )


def _one_model(faces: list[Face]) -> list[Face]:
    """Only faces whose vectors come from the same model as the newest face. After switching
    provider, faces not yet re-analysed have vectors of another size and meaning: they keep
    their person but take no part in matching until AI re-index reaches them."""
    if not faces:
        return faces
    size = len(max(faces, key=lambda f: f.id).embedding)  # UUIDv7: newest last
    return [f for f in faces if len(f.embedding) == size]


CLUSTER = "cluster"
HUMAN = "human"
MAX_NAME = 200

Matrix = npt.NDArray[np.float32]


def module_on(settings: Settings) -> bool:
    return "faces" in settings.analysis.modules


def _vectors(faces: list[Face]) -> Matrix:
    if not faces:
        return np.zeros((0, 0), dtype=np.float32)
    return np.stack([np.frombuffer(f.embedding, dtype=np.float32) for f in faces])


def _unit(v: Matrix) -> Matrix:
    norm = np.linalg.norm(v, axis=-1, keepdims=True)
    out: Matrix = (v / np.where(norm > 0, norm, 1)).astype(np.float32)
    return out


def current_faces(s: Session) -> list[Face]:
    """Faces from current runs on photos that are not in the trash, oldest first."""
    q = (
        select(Face)
        .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
        .join(Asset, (Asset.id == Face.asset_id) & (Asset.status == AssetStatus.READY))
        .order_by(Face.id)
    )
    return list(s.scalars(q))


# ---------- clustering ----------


@dataclass
class ClusterReport:
    matched: int = 0  # new faces that joined a known person
    clustered: int = 0  # faces in new people
    people_created: int = 0
    people_removed: int = 0  # unnamed people left without faces
    unknown: int = 0  # faces that belong to nobody yet


def _groups(vectors: Matrix, similarity: float) -> npt.NDArray[np.int64]:
    """Average-linkage clustering: two groups join while their faces are, on average, at
    least `similarity` alike (cosine). Predictable on 3 faces or 30,000, unlike density
    clustering, which needs many faces before it finds any group."""
    from sklearn.cluster import AgglomerativeClustering  # the `faces` extra

    model = AgglomerativeClustering(
        n_clusters=None,
        metric="cosine",
        linkage="average",
        distance_threshold=1.0 - similarity,
    )
    labels: npt.NDArray[np.int64] = model.fit_predict(vectors).astype(np.int64)
    return labels


def cluster(s: Session, settings: Settings) -> ClusterReport:
    """Group faces that belong to nobody yet. Idempotent: a second run changes nothing."""
    report = ClusterReport()
    bars = limits(settings)
    faces = _one_model(current_faces(s))
    owned: dict[uuid.UUID, list[Face]] = defaultdict(list)
    loose: list[Face] = []
    for f in faces:
        if f.person_id is not None:
            owned[f.person_id].append(f)
        elif f.assigned_by != HUMAN:  # someone said "not this person": leave it alone
            loose.append(f)

    # 1. Known people first: the centre of each person's faces.
    if loose and owned:
        ids = list(owned)
        centres = _unit(np.stack([_vectors(owned[p]).mean(axis=0) for p in ids]))
        sims = _vectors(loose) @ centres.T
        still: list[Face] = []
        for f, row in zip(loose, sims, strict=True):
            best = int(np.argmax(row))
            if float(row[best]) >= bars.match:
                f.person_id, f.assigned_by = ids[best], CLUSTER
                report.matched += 1
            else:
                still.append(f)
        loose = still

    # 2. The rest: new people from clusters of look-alike faces.
    if len(loose) >= MIN_CLUSTER:
        vectors = _vectors(loose)
        labels = _groups(vectors, bars.cluster)
        for label in sorted(set(labels.tolist())):
            members = [int(i) for i in np.flatnonzero(labels == label)]
            if len(members) < MIN_CLUSTER:
                continue
            person = Person(created_by=audit.SYSTEM)
            s.add(person)
            s.flush()
            best = max(members, key=lambda i: loose[i].confidence)
            person.cover_face_id = loose[best].id
            for i in members:
                loose[i].person_id, loose[i].assigned_by = person.id, CLUSTER
            report.people_created += 1
            report.clustered += len(members)
        report.unknown = sum(1 for f in loose if f.person_id is None)

    report.people_removed = _tidy(s)
    changed = {f.asset_id for f in faces if f.person_id is not None and f.assigned_by == CLUSTER}
    if report.matched or report.clustered:
        _refresh(s, changed)
    if report.matched or report.people_created or report.people_removed:
        audit.record(
            s,
            actor=audit.SYSTEM,
            action="people.clustered",
            entity="people",
            after={
                "matched": report.matched,
                "clustered": report.clustered,
                "people_created": report.people_created,
                "people_removed": report.people_removed,
            },
        )
    return report


def _tidy(s: Session) -> int:
    """Re-pick covers that went away; drop unnamed people with no current faces left."""
    s.flush()
    counts = dict(
        s.execute(
            select(Face.person_id, func.count())
            .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
            .where(Face.person_id.is_not(None))
            .group_by(Face.person_id)
        ).all()
    )
    removed = 0
    for p in s.scalars(select(Person)):
        if not counts.get(p.id):
            if p.name is None:
                s.delete(p)
                removed += 1
            continue
        cover = s.get(Face, p.cover_face_id) if p.cover_face_id else None
        if cover is None or cover.person_id != p.id or not _is_current(s, cover):
            p.cover_face_id = s.scalar(
                select(Face.id)
                .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
                .where(Face.person_id == p.id)
                .order_by(Face.confidence.desc())
                .limit(1)
            )
    return removed


def _is_current(s: Session, face: Face) -> bool:
    return bool(s.scalar(select(Analysis.is_current).where(Analysis.id == face.analysis_id)))


SAME_FACE = 0.5  # boxes overlapping this much (IoU) in two runs on one photo are one face


def carry_over(s: Session, asset_id: uuid.UUID, run_id: uuid.UUID) -> int:
    """After a re-run on a photo: give each new face the person (and the "not this person"
    decision) of the face at the same place in the newest earlier run. Names and people's
    corrections survive model upgrades; only new faces are grouped again."""
    from pixelarchive.analysis.base import iou  # light: no model imports

    s.flush()
    new = list(s.scalars(select(Face).where(Face.analysis_id == run_id)))
    # Only the run people last saw: an older run can hold the same face with a stale person
    # (fixed by hand since), and its box may overlap the new one a little better.
    before = s.scalar(
        select(Analysis.id)
        .where(
            Analysis.asset_id == asset_id,
            Analysis.module == "faces",
            Analysis.id != run_id,
            Analysis.status == AnalysisStatus.DONE,
        )
        .order_by(Analysis.id.desc())  # UUIDv7: newest first
        .limit(1)
    )
    if before is None:
        return 0
    old = list(
        s.scalars(
            select(Face).where(
                Face.analysis_id == before,
                Face.person_id.is_not(None) | (Face.assigned_by == HUMAN),
            )
        )
    )
    carried = 0
    for f in new:
        best = max(old, key=lambda o: iou(f.bbox, o.bbox), default=None)
        if best is None or iou(f.bbox, best.bbox) < SAME_FACE:
            continue
        f.person_id, f.assigned_by = best.person_id, best.assigned_by
        old.remove(best)
        carried += 1
    return carried


def enqueue_cluster(s: Session) -> uuid.UUID:
    # Not deduplicated: a finished job with the same key would swallow later requests, and
    # clustering is idempotent and quick when nothing is new.
    return enqueue(s, "people.cluster", {}, queue="cpu").id


@handler("people.cluster", queue="cpu")
def cluster_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with session_scope(ctx.session_factory) as s:
        r = cluster(s, ctx.settings)
    log.info("people.clustered", **r.__dict__)
    return dict(r.__dict__)


# ---------- what people see ----------


@dataclass
class PersonRow:
    person: Person
    faces: int
    photos: int


def list_people(s: Session, *, hidden: bool = False) -> list[PersonRow]:
    """Named people first (by name), then the unnamed by how often they appear."""
    stats = s.execute(
        select(Face.person_id, func.count(), func.count(func.distinct(Face.asset_id)))
        .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
        .join(Asset, (Asset.id == Face.asset_id) & (Asset.status == AssetStatus.READY))
        .where(Face.person_id.is_not(None))
        .group_by(Face.person_id)
    ).all()
    counts = {pid: (int(n), int(photos)) for pid, n, photos in stats}
    rows = []
    for p in s.scalars(select(Person).where(Person.hidden == hidden)):
        n, photos = counts.get(p.id, (0, 0))
        if n or p.name:
            rows.append(PersonRow(p, n, photos))
    rows.sort(key=lambda r: (r.person.name is None, (r.person.name or "").lower(), -r.faces))
    return rows


def get(s: Session, person_id: uuid.UUID) -> Person | None:
    return s.get(Person, person_id)


def label(person: Person) -> str:
    return person.name or ""


@dataclass
class Stats:
    faces: int
    people: int
    unknown: int


def stats(s: Session) -> Stats:
    faces = int(s.scalar(select(func.count()).select_from(Face)) or 0)
    people = int(s.scalar(select(func.count()).select_from(Person)) or 0)
    unknown = sum(1 for f in current_faces(s) if f.person_id is None and f.assigned_by != HUMAN)
    return Stats(faces, people, unknown)


def face_for_crop(s: Session, face_id: uuid.UUID) -> Face | None:
    return s.get(Face, face_id)


# ---------- changes people make ----------


def rename(s: Session, person: Person, name: str, *, actor: str) -> Person:
    clean = " ".join(name.split())[:MAX_NAME] or None
    if clean == person.name:
        return person
    before = {"name": person.name}
    person.name = clean
    _refresh(s, _assets_of(s, person.id))
    audit.record(
        s,
        actor=actor,
        action="person.renamed",
        entity="person",
        entity_id=person.id,
        before=before,
        after={"name": clean},
    )
    return person


def set_hidden(s: Session, person: Person, hidden: bool, *, actor: str) -> Person:
    if person.hidden == hidden:
        return person
    person.hidden = hidden
    _refresh(s, _assets_of(s, person.id))
    audit.record(
        s,
        actor=actor,
        action="person.hidden" if hidden else "person.shown",
        entity="person",
        entity_id=person.id,
    )
    return person


def merge(s: Session, target: Person, others: list[Person], *, actor: str) -> int:
    """Move every face of `others` to `target` and remove them. People's own decision, so the
    faces are locked to `target` against later regrouping. Returns faces moved."""
    others = [p for p in others if p.id != target.id]
    if not others:
        raise ValueError(N_("Choose at least one other person to merge."))
    ids = [p.id for p in others]
    moved = int(
        s.scalar(select(func.count()).select_from(Face).where(Face.person_id.in_(ids))) or 0
    )
    s.execute(
        update(Face)
        .where(Face.person_id.in_(ids))
        .values(person_id=target.id, assigned_by=HUMAN)
        .execution_options(synchronize_session=False)
    )
    s.execute(
        update(Face)
        .where(Face.person_id == target.id)
        .values(assigned_by=HUMAN)
        .execution_options(synchronize_session=False)
    )
    if target.name is None:
        target.name = next((p.name for p in others if p.name), None)
    hidden_ok = target.hidden and all(p.hidden for p in others)
    target.hidden = hidden_ok
    audit.record(
        s,
        actor=actor,
        action="person.merged",
        entity="person",
        entity_id=target.id,
        before={"people": [str(p.id) for p in others], "names": [p.name for p in others]},
        after={"faces_moved": moved, "name": target.name},
    )
    for p in others:
        s.delete(p)
    s.flush()
    s.expire_all()
    _refresh(s, _assets_of(s, target.id))
    return moved


def _refresh(s: Session, asset_ids: set[uuid.UUID]) -> None:
    """People's names are in the search text; rebuild it for photos whose people changed."""
    from pixelarchive.services.search import docs as search_docs  # docs reads people from here

    if asset_ids:
        s.flush()
        search_docs.enqueue_refresh(s, sorted(asset_ids))


def _assets_of(s: Session, person_id: uuid.UUID) -> set[uuid.UUID]:
    return set(s.scalars(select(Face.asset_id).where(Face.person_id == person_id)))


def by_name(s: Session, name: str) -> Person | None:
    clean = " ".join(name.split()).lower()
    if not clean:
        return None
    return s.scalar(select(Person).where(func.lower(Person.name) == clean).limit(1))


def move_faces(s: Session, faces: list[Face], target: Person | None, *, actor: str) -> int:
    """Put faces with `target`, or with nobody ("not this person"). A person's decision:
    clustering leaves these faces alone afterwards (AGENTS.md rule 4)."""
    before = {f.id: f.person_id for f in faces}
    for f in faces:
        f.person_id = target.id if target else None
        f.assigned_by = HUMAN
    if target is not None and target.cover_face_id is None and faces:
        target.cover_face_id = max(faces, key=lambda f: f.confidence).id
    audit.record(
        s,
        actor=actor,
        action="faces.moved",
        entity="person" if target else "faces",
        entity_id=target.id if target else None,
        before={str(k): str(v) if v else None for k, v in before.items()},
        after={"person": str(target.id) if target else None, "faces": len(faces)},
    )
    _tidy(s)
    _refresh(s, {f.asset_id for f in faces})
    return len(faces)


def split(s: Session, person: Person, faces: list[Face], *, actor: str, name: str = "") -> Person:
    """Move some of a person's faces to a new person (named or not)."""
    own = [f for f in faces if f.person_id == person.id]
    if not own:
        raise ValueError(N_("Choose the faces to move to a new person."))
    new = Person(name=" ".join(name.split())[:MAX_NAME] or None, created_by=actor)
    s.add(new)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="person.split",
        entity="person",
        entity_id=person.id,
        after={"new_person": str(new.id), "faces": len(own), "name": new.name},
    )
    move_faces(s, own, new, actor=actor)
    return new


def name_face(s: Session, face: Face, name: str, *, actor: str) -> Person:
    """ "Who is this?": give an unknown face a name. Joins the person with that name, or
    starts one."""
    clean = " ".join(name.split())[:MAX_NAME]
    if not clean:
        raise ValueError(N_("Type a name."))
    person = by_name(s, clean)
    if person is None:
        person = Person(name=clean, created_by=actor)
        s.add(person)
        s.flush()
        audit.record(
            s,
            actor=actor,
            action="person.created",
            entity="person",
            entity_id=person.id,
            after={"name": clean},
        )
    move_faces(s, [face], person, actor=actor)
    return person


@dataclass
class UnknownFace:
    face: Face
    asset: Asset
    suggestions: list[Person]


def unknown_faces(s: Session, settings: Settings, *, limit: int = 60) -> list[UnknownFace]:
    """Faces in nobody's group that no one has dismissed, biggest first, each with up to three
    people it looks like."""
    suggest = limits(settings).suggest
    faces = _one_model(current_faces(s))
    owned: dict[uuid.UUID, list[Face]] = defaultdict(list)
    loose = []
    for f in faces:
        if f.person_id is not None:
            owned[f.person_id].append(f)
        elif f.assigned_by != HUMAN:
            loose.append(f)
    loose.sort(key=lambda f: -(f.bbox[2] * f.bbox[3]))
    loose = loose[:limit]
    people_by_id = {p.id: p for p in s.scalars(select(Person).where(Person.hidden.is_(False)))}
    ids = [p for p in owned if p in people_by_id]
    centres = _unit(np.stack([_vectors(owned[p]).mean(axis=0) for p in ids])) if ids else None
    out = []
    for f in loose:
        picks: list[Person] = []
        if centres is not None:
            sims = centres @ np.frombuffer(f.embedding, dtype=np.float32)
            for i in np.argsort(-sims)[:3]:
                if float(sims[i]) >= suggest:
                    picks.append(people_by_id[ids[int(i)]])
        asset = s.get(Asset, f.asset_id)
        if asset is not None:
            out.append(UnknownFace(f, asset, picks))
    return out


def faces_in(s: Session, asset_id: uuid.UUID) -> list[tuple[Face, Person | None]]:
    """Current faces in one photo, left to right, with their person."""
    rows = s.execute(
        select(Face, Person)
        .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
        .outerjoin(Person, Person.id == Face.person_id)
        .where(Face.asset_id == asset_id)
    ).all()
    return sorted(((f, p) for f, p in rows), key=lambda r: r[0].bbox[0])


def person_faces(s: Session, person_id: uuid.UUID, *, limit: int = 200) -> list[Face]:
    q = (
        select(Face)
        .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
        .where(Face.person_id == person_id)
        .order_by(Face.confidence.desc())
        .limit(limit)
    )
    return list(s.scalars(q))


def names_in(s: Session, asset_id: uuid.UUID) -> list[str]:
    """Names of the people shown in a photo, for the search text. Hidden people are left
    out: hiding someone should also keep them out of search."""
    return sorted(
        {p.name for _, p in faces_in(s, asset_id) if p is not None and p.name and not p.hidden}
    )


def purge_all(s: Session, *, actor: str) -> dict[str, int]:
    """Delete every face, person and face analysis run, for when the module is turned off.
    Photos and every other analysis stay. Cannot be undone."""
    faces = int(s.scalar(select(func.count()).select_from(Face)) or 0)
    people = int(s.scalar(select(func.count()).select_from(Person)) or 0)
    runs = int(
        s.scalar(select(func.count()).select_from(Analysis).where(Analysis.module == "faces")) or 0
    )
    named = set(s.scalars(select(Face.asset_id).where(Face.person_id.is_not(None))))
    s.execute(delete(Face))
    s.execute(delete(Person))
    s.execute(delete(Analysis).where(Analysis.module == "faces"))
    # Pending face work would only bring the data back.
    s.execute(delete(Job).where(Job.kind == "people.cluster", Job.status == JobStatus.QUEUED))
    out = {"faces": faces, "people": people, "runs": runs}
    audit.record(s, actor=actor, action="faces.purged", entity="faces", after=out)
    _refresh(s, named)  # names leave the search text too
    return out


# ---------- face thumbnails ----------

CROP_SIZE = 192
CROP_MARGIN = 0.3  # around the box, so hair and chin show


def crop_jpeg(store: Storage, face: Face, asset: Asset) -> bytes | None:
    """A square JPEG of the face from the largest rendition, or None if there is none."""
    import pyvips

    source = asset.file(FileRole.ACCESS) or asset.file(FileRole.THUMB_M)
    if source is None:
        return None
    with store.open(source.storage_key) as fh:
        # Renditions are already upright (rotated when they were made), as analysis saw them.
        img = pyvips.Image.new_from_buffer(fh.read(), "")
    x, y, w, h = face.bbox
    side = max(w * img.width, h * img.height) * (1 + 2 * CROP_MARGIN)
    cx, cy = (x + w / 2) * img.width, (y + h / 2) * img.height
    left = int(max(0, min(cx - side / 2, img.width - 1)))
    top = int(max(0, min(cy - side / 2, img.height - 1)))
    width = int(max(1, min(side, img.width - left)))
    height = int(max(1, min(side, img.height - top)))
    crop = img.crop(left, top, width, height)
    crop = crop.thumbnail_image(CROP_SIZE, height=CROP_SIZE, crop="centre")
    if crop.bands == 4:
        crop = crop.flatten()
    data: bytes = crop.jpegsave_buffer(Q=85, strip=True)
    return data
