"""People: faces grouped by who they are (ADR 0012).

Faces come from the opt-in `faces` analysis module and are append-only like all AI output.
Grouping them into people is a separate, changeable index:

1. A new face joins a known person when it is close enough to that person's faces
   (`analysis.faces_match`, cosine similarity).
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
    faces = current_faces(s)
    owned: dict[uuid.UUID, list[Face]] = defaultdict(list)
    loose: list[Face] = []
    for f in faces:
        if f.person_id is None:
            loose.append(f)
        else:
            owned[f.person_id].append(f)

    # 1. Known people first: the centre of each person's faces.
    if loose and owned:
        ids = list(owned)
        centres = _unit(np.stack([_vectors(owned[p]).mean(axis=0) for p in ids]))
        sims = _vectors(loose) @ centres.T
        still: list[Face] = []
        for f, row in zip(loose, sims, strict=True):
            best = int(np.argmax(row))
            if float(row[best]) >= settings.analysis.faces_match:
                f.person_id, f.assigned_by = ids[best], CLUSTER
                report.matched += 1
            else:
                still.append(f)
        loose = still

    # 2. The rest: new people from clusters of look-alike faces.
    if len(loose) >= MIN_CLUSTER:
        vectors = _vectors(loose)
        labels = _groups(vectors, settings.analysis.faces_cluster)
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
    unknown = sum(1 for f in current_faces(s) if f.person_id is None)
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
    return moved


def purge_all(s: Session, *, actor: str) -> dict[str, int]:
    """Delete every face, person and face analysis run, for when the module is turned off.
    Photos and every other analysis stay. Cannot be undone."""
    faces = int(s.scalar(select(func.count()).select_from(Face)) or 0)
    people = int(s.scalar(select(func.count()).select_from(Person)) or 0)
    runs = int(
        s.scalar(select(func.count()).select_from(Analysis).where(Analysis.module == "faces")) or 0
    )
    s.execute(delete(Face))
    s.execute(delete(Person))
    s.execute(delete(Analysis).where(Analysis.module == "faces"))
    # Pending face work would only bring the data back.
    s.execute(delete(Job).where(Job.kind == "people.cluster", Job.status == JobStatus.QUEUED))
    out = {"faces": faces, "people": people, "runs": runs}
    audit.record(s, actor=actor, action="faces.purged", entity="faces", after=out)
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
