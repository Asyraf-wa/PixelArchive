"""Place names (city, state, country) for photos with GPS, from media/geocode.py."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.db.models import AssetMetadata
from pixelarchive.media import geocode
from pixelarchive.services.search.docs import enqueue_refresh

PLACE_FIELDS = ("city", "state", "country", "country_code")


def place_fields(lat: float | None, lon: float | None) -> dict[str, str | None]:
    """Values for the place columns; all None when there is no GPS or no nearby place."""
    place = geocode.reverse(lat, lon) if lat is not None and lon is not None else None
    if place is None:
        return dict.fromkeys(PLACE_FIELDS)
    return {
        "city": place.city,
        "state": place.state,
        "country": place.country,
        "country_code": place.country_code,
    }


def backfill(s: Session, *, everything: bool = False) -> int:
    """Fill place names for photos with GPS (only the missing ones unless `everything`)."""
    q = select(AssetMetadata).where(AssetMetadata.gps_lat.is_not(None))
    if not everything:
        q = q.where(AssetMetadata.country.is_(None))
    changed = []
    for meta in s.scalars(q):
        for k, v in place_fields(meta.gps_lat, meta.gps_lon).items():
            setattr(meta, k, v)
        changed.append(meta.asset_id)
    enqueue_refresh(s, changed)
    return len(changed)
