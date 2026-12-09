"""Near-duplicate groups from perceptual hashes (exact duplicates are refused at ingest)."""

import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.db.models import Asset, AssetStatus

DEFAULT_MAX_DISTANCE = 10


def near_duplicate_groups(
    session: Session, *, max_distance: int = DEFAULT_MAX_DISTANCE
) -> list[list[uuid.UUID]]:
    """Groups (size ≥ 2) of assets whose pHash differ by at most `max_distance` bits.

    Brute force with numpy: fine for tens of thousands of assets. A BK-tree or a vector index
    replaces this when collections grow (Phase 2 adds embedding-based grouping).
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

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(ids) - 1):
        dist = np.bitwise_count(hashes[i + 1 :] ^ hashes[i])
        for j in np.nonzero(dist <= max_distance)[0]:
            a, b = find(i), find(i + 1 + int(j))
            if a != b:
                parent[b] = a
    groups: dict[int, list[uuid.UUID]] = {}
    for i, asset_id in enumerate(ids):
        groups.setdefault(find(i), []).append(asset_id)
    return sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)
