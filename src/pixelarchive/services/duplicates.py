"""Near-duplicate groups from perceptual hashes (exact duplicates are refused at ingest)."""

import hashlib
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pixelarchive.db.models import Asset, AssetStatus, DuplicateReview
from pixelarchive.i18n import N_
from pixelarchive.services import audit, quality, webhooks
from pixelarchive.services.assets import trash_assets
from pixelarchive.services.search import vectors

DEFAULT_MAX_DISTANCE = 10
# pHash finds candidates; embeddings confirm them (docs/ARCHITECTURE.md: near-duplicate).
EMBED_CONFIRM = 0.95


def near_duplicate_groups(
    session: Session,
    *,
    max_distance: int = DEFAULT_MAX_DISTANCE,
    model: str | None = None,
) -> list[list[uuid.UUID]]:
    """Groups (size ≥ 2) of assets whose pHash differ by at most `max_distance` bits.

    With `model`, a pair whose embeddings both exist must also have cosine ≥ EMBED_CONFIRM:
    this drops look-alike hashes of different pictures (plain skies, documents). Pairs not
    analysed yet still group by hash alone.

    Brute force with numpy: fine for tens of thousands of assets.
    """
    rows = session.execute(
        select(Asset.id, Asset.phash)
        .where(Asset.phash.is_not(None), Asset.status == AssetStatus.READY)
        .order_by(Asset.id)
    ).all()
    if len(rows) < 2:
        return []
    ids = [r[0] for r in rows]
    hashes = np.array([r[1] for r in rows], dtype=np.int64).view(np.uint64)
    parent = list(range(len(ids)))
    vecs: dict[uuid.UUID, np.ndarray] = {}
    if model is not None:
        m = vectors.matrix(session, model)
        vecs = {aid: m.vectors[i] for i, aid in enumerate(m.ids)}

    def same_picture(a: uuid.UUID, b: uuid.UUID) -> bool:
        va, vb = vecs.get(a), vecs.get(b)
        if va is None or vb is None:
            return True
        return float(va @ vb) >= EMBED_CONFIRM

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(ids) - 1):
        dist = np.bitwise_count(hashes[i + 1 :] ^ hashes[i])
        for j in np.nonzero(dist <= max_distance)[0]:
            if not same_picture(ids[i], ids[i + 1 + int(j)]):
                continue
            a, b = find(i), find(i + 1 + int(j))
            if a != b:
                parent[b] = a
    groups: dict[int, list[uuid.UUID]] = {}
    for i, asset_id in enumerate(ids):
        groups.setdefault(find(i), []).append(asset_id)
    return sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)


# ---------- review: best pick, keep / trash decisions ----------

REASON_RESOLUTION = N_("Highest resolution")
REASON_SIZE = N_("Largest file")
REASON_EARLIEST = N_("Earliest date")
REASON_METADATA = N_("Has camera details")
REASON_QUALITY = N_("Sharpest and best exposed")
QUALITY_MARGIN = 0.05  # smaller differences are noise, not a reason to prefer a photo


@dataclass
class Group:
    key: str
    assets: list[Asset]  # best first
    best_reasons: list[str]  # msgids, translated in the template
    confirmed: bool = False  # every photo has an embedding, so the match was checked visually

    @property
    def ids(self) -> list[uuid.UUID]:
        return [a.id for a in self.assets]


def group_key(ids: Iterable[uuid.UUID]) -> str:
    return hashlib.sha256(",".join(sorted(str(i) for i in ids)).encode()).hexdigest()


def _pixels(a: Asset) -> int:
    return (a.width or 0) * (a.height or 0)


def _has_camera(a: Asset) -> bool:
    return bool(a.meta and (a.meta.camera_model or a.meta.camera_make))


def rank(
    assets: list[Asset], quality: Mapping[uuid.UUID, float] | None = None
) -> tuple[list[Asset], list[str]]:
    """Best first: resolution, then quality score (when known), then camera details, then file
    size, then earliest date."""
    scores = quality or {}

    def q(a: Asset) -> float:
        return scores.get(a.id, 0.0)

    def score(a: Asset) -> tuple[int, int, int, int, float]:
        taken = a.taken_at or a.created_at
        bucket = int(q(a) / QUALITY_MARGIN)  # equal within the margin
        return (_pixels(a), bucket, int(_has_camera(a)), a.bytes_original, -taken.timestamp())

    ordered = sorted(assets, key=score, reverse=True)
    best, rest = ordered[0], ordered[1:]
    reasons = []
    if all(_pixels(best) > _pixels(o) for o in rest):
        reasons.append(REASON_RESOLUTION)
    known = all(a.id in scores for a in assets)
    if known and all(q(best) >= q(o) + QUALITY_MARGIN for o in rest):
        reasons.append(REASON_QUALITY)
    if _has_camera(best) and not any(_has_camera(o) for o in rest):
        reasons.append(REASON_METADATA)
    if all(best.bytes_original > o.bytes_original for o in rest):
        reasons.append(REASON_SIZE)
    if all((best.taken_at or best.created_at) < (o.taken_at or o.created_at) for o in rest):
        reasons.append(REASON_EARLIEST)
    return ordered, reasons


def review_groups(
    session: Session, *, max_distance: int = DEFAULT_MAX_DISTANCE, model: str | None = None
) -> list[Group]:
    """Near-duplicate groups nobody has decided on yet, best photo first in each."""
    reviewed = set(session.scalars(select(DuplicateReview.group_key)))
    embedded = set(vectors.matrix(session, model).ids) if model else set()
    out = []
    for ids in near_duplicate_groups(session, max_distance=max_distance, model=model):
        key = group_key(ids)
        if key in reviewed:
            continue
        assets = list(
            session.scalars(
                select(Asset)
                .where(Asset.id.in_(ids))
                .options(selectinload(Asset.files), selectinload(Asset.meta))
            )
        )
        ordered, reasons = rank(
            assets, {k: v.score for k, v in quality.current(session, ids).items()}
        )
        out.append(Group(key, ordered, reasons, confirmed=bool(model) and set(ids) <= embedded))
    return out


def decide(
    session: Session,
    ids: list[uuid.UUID],
    *,
    keep: list[uuid.UUID],
    actor: str,
    max_distance: int = DEFAULT_MAX_DISTANCE,
    model: str | None = None,
) -> int:
    """Record a decision on the current group `ids`: photos not in `keep` go to the trash.

    Refuses when `ids` is no longer a current group (someone else decided, or new photos joined),
    or when nothing would be kept. Returns how many photos were trashed.
    """
    groups = near_duplicate_groups(session, max_distance=max_distance, model=model)
    current = {group_key(g): g for g in groups}
    key = group_key(ids)
    if key not in current:
        raise ValueError(N_("This group has changed. Reload the page and try again."))
    keep_set = set(keep) & set(ids)
    if not keep_set:
        raise ValueError(N_("Keep at least one photo."))
    to_trash = [i for i in ids if i not in keep_set]
    trashed = trash_assets(session, to_trash, actor=actor, reason="duplicate")
    session.add(
        DuplicateReview(
            group_key=key,
            asset_ids=[str(i) for i in sorted(ids, key=str)],
            decision="keep_all" if not to_trash else "resolved",
            decided_by=actor,
        )
    )
    audit.record(
        session,
        actor=actor,
        action="duplicates.decide",
        entity="duplicate_group",
        entity_id=key,
        after={"kept": [str(i) for i in keep_set], "trashed": [str(i) for i in to_trash]},
    )
    webhooks.emit(
        session,
        "duplicate.resolved",
        {"kept": sorted(map(str, keep_set)), "trashed": sorted(map(str, to_trash))},
    )
    return trashed
