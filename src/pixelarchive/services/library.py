"""Browsing the library: pages of assets for the grid, neighbours for the viewer."""

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Select, func, select, tuple_
from sqlalchemy.orm import Session, selectinload

from pixelarchive.db.models import Asset, AssetStatus, AuditLog

PAGE_SIZE = 120

# Sort by capture time, newest first; assets without a date fall back to ingest time.
SORT_AT: ColumnElement[datetime] = func.coalesce(Asset.taken_at, Asset.created_at)


@dataclass
class Page:
    assets: list[Asset]
    next_cursor: str | None


def _encode(at: datetime, asset_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{at.isoformat()}|{asset_id}".encode()).decode()


def _decode(cursor: str) -> tuple[datetime, uuid.UUID] | None:
    try:
        at, aid = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        return datetime.fromisoformat(at), uuid.UUID(aid)
    except (ValueError, UnicodeDecodeError):
        return None


def _visible() -> Select[Asset]:
    return select(Asset).where(Asset.status == AssetStatus.READY)


def sort_key(a: Asset) -> datetime:
    return a.taken_at or a.created_at


def page(s: Session, cursor: str | None = None, *, size: int | None = None) -> Page:
    size = size or PAGE_SIZE
    q = _visible().options(selectinload(Asset.files))
    if cursor and (pos := _decode(cursor)):
        at, aid = pos
        q = q.where(tuple_(SORT_AT, Asset.id) < tuple_(at, aid))
    rows = list(s.scalars(q.order_by(SORT_AT.desc(), Asset.id.desc()).limit(size + 1)))
    more = len(rows) > size
    rows = rows[:size]
    nxt = _encode(sort_key(rows[-1]), rows[-1].id) if more and rows else None
    return Page(rows, nxt)


def neighbours(s: Session, asset: Asset) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """(newer, older) asset ids around `asset` in grid order."""
    at = sort_key(asset)
    newer = s.scalar(
        select(Asset.id)
        .where(
            Asset.status == AssetStatus.READY,
            tuple_(SORT_AT, Asset.id) > tuple_(at, asset.id),
        )
        .order_by(SORT_AT.asc(), Asset.id.asc())
        .limit(1)
    )
    older = s.scalar(
        select(Asset.id)
        .where(
            Asset.status == AssetStatus.READY,
            tuple_(SORT_AT, Asset.id) < tuple_(at, asset.id),
        )
        .order_by(SORT_AT.desc(), Asset.id.desc())
        .limit(1)
    )
    return newer, older


def get_asset(s: Session, asset_id: uuid.UUID) -> Asset | None:
    return s.get(Asset, asset_id, options=[selectinload(Asset.files), selectinload(Asset.meta)])


def history(s: Session, asset_id: uuid.UUID, limit: int = 50) -> list[AuditLog]:
    return list(
        s.scalars(
            select(AuditLog)
            .where(AuditLog.entity == "asset", AuditLog.entity_id == str(asset_id))
            .order_by(AuditLog.at.desc())
            .limit(limit)
        )
    )
