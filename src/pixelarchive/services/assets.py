"""Moving whole assets to the trash and back.

Trashing an asset hides it from the library; no file is touched (AGENTS.md rule 1). Restoring
puts it back exactly as it was.
"""

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.db.models import Asset, AssetStatus
from pixelarchive.services import audit


def trash_assets(s: Session, ids: Iterable[uuid.UUID], *, actor: str, reason: str) -> int:
    assets = s.scalars(
        select(Asset).where(Asset.id.in_(list(ids)), Asset.status == AssetStatus.READY)
    ).all()
    for a in assets:
        a.status = AssetStatus.TRASHED
        audit.record(
            s,
            actor=actor,
            action="asset.trash",
            entity="asset",
            entity_id=a.id,
            before={"status": AssetStatus.READY},
            after={"status": AssetStatus.TRASHED, "reason": reason},
        )
    return len(assets)


def restore_asset(s: Session, asset_id: uuid.UUID, *, actor: str) -> bool:
    a = s.get(Asset, asset_id)
    if a is None or a.status != AssetStatus.TRASHED:
        return False
    a.status = AssetStatus.READY
    audit.record(
        s,
        actor=actor,
        action="asset.restore",
        entity="asset",
        entity_id=a.id,
        before={"status": AssetStatus.TRASHED},
        after={"status": AssetStatus.READY},
    )
    return True
