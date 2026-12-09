"""Browsing the library: pages of assets for the grid, neighbours for the viewer, months for the
timeline and points for the map. Every query takes the same `Filters`."""

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session, selectinload

from pixelarchive.db.models import Asset, AssetMetadata, AuditLog, FileRole
from pixelarchive.db.sql import year_month
from pixelarchive.services.filters import SORT_AT, Filters

PAGE_SIZE = 120
MONTH_SAMPLES = 8
MAP_POINTS_MAX = 20_000

NO_FILTERS = Filters()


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


def sort_key(a: Asset) -> datetime:
    return a.taken_at or a.created_at


def page(
    s: Session, cursor: str | None = None, filters: Filters = NO_FILTERS, *, size: int | None = None
) -> Page:
    size = size or PAGE_SIZE
    q = filters.apply(select(Asset)).options(selectinload(Asset.files), selectinload(Asset.meta))
    if cursor and (pos := _decode(cursor)):
        at, aid = pos
        q = q.where(tuple_(SORT_AT, Asset.id) < tuple_(at, aid))
    rows = list(s.scalars(q.order_by(SORT_AT.desc(), Asset.id.desc()).limit(size + 1)))
    more = len(rows) > size
    rows = rows[:size]
    nxt = _encode(sort_key(rows[-1]), rows[-1].id) if more and rows else None
    return Page(rows, nxt)


def count(s: Session, filters: Filters = NO_FILTERS) -> int:
    q = filters.apply(select(func.count(Asset.id)).select_from(Asset))
    return int(s.scalar(q) or 0)


def neighbours(
    s: Session, asset: Asset, filters: Filters = NO_FILTERS
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """(newer, older) asset ids around `asset` in grid order, within the same filters."""
    at = sort_key(asset)
    base = filters.apply(select(Asset.id).select_from(Asset))
    newer = s.scalar(
        base.where(tuple_(SORT_AT, Asset.id) > tuple_(at, asset.id))
        .order_by(SORT_AT.asc(), Asset.id.asc())
        .limit(1)
    )
    older = s.scalar(
        base.where(tuple_(SORT_AT, Asset.id) < tuple_(at, asset.id))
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


# ---------- timeline ----------


@dataclass
class Month:
    key: str  # YYYY-MM
    count: int
    samples: list[uuid.UUID]  # newest first, with a small thumbnail


def months(s: Session, filters: Filters = NO_FILTERS) -> list[Month]:
    """Months with photos, newest first, each with a few sample photos.

    One query for the counts, one for the samples (a window function ranks photos inside each
    month; both PostgreSQL and SQLite ≥ 3.25 support it).
    """
    ym = year_month(SORT_AT)
    counts = s.execute(
        filters.apply(select(ym.label("ym"), func.count(Asset.id)).select_from(Asset))
        .group_by(ym)
        .order_by(ym.desc())
    ).all()
    rank = (
        func.row_number().over(partition_by=ym, order_by=(SORT_AT.desc(), Asset.id.desc()))
    ).label("rank")
    ranked = (
        filters.apply(select(Asset.id.label("id"), ym.label("ym"), rank).select_from(Asset))
        .where(Asset.files.any(role=FileRole.THUMB_S))
        .subquery()
    )
    samples: dict[str, list[uuid.UUID]] = {}
    for row in s.execute(
        select(ranked.c.id, ranked.c.ym)
        .where(ranked.c.rank <= MONTH_SAMPLES)
        .order_by(ranked.c.ym.desc(), ranked.c.rank)
    ):
        samples.setdefault(str(row[1]), []).append(row[0])
    return [Month(str(k), int(n), samples.get(str(k), [])) for k, n in counts]


# ---------- map ----------


def map_points(s: Session, filters: Filters = NO_FILTERS) -> list[tuple[str, float, float]]:
    """(asset id, lat, lon) for photos with GPS, newest first, capped at MAP_POINTS_MAX."""
    q = (
        filters.apply(select(Asset.id, AssetMetadata.gps_lat, AssetMetadata.gps_lon))
        .join(AssetMetadata, AssetMetadata.asset_id == Asset.id)
        .where(AssetMetadata.gps_lat.is_not(None), AssetMetadata.gps_lon.is_not(None))
        .order_by(SORT_AT.desc())
        .limit(MAP_POINTS_MAX)
    )
    return [
        (str(a), lat, lon) for a, lat, lon in s.execute(q) if lat is not None and lon is not None
    ]
