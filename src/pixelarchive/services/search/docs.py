"""Build `search_docs`: the words that describe each asset, for full-text search.

Rebuilt by the `search.refresh` job whenever its sources change (processing, place names,
albums, collections, event names), captions, tags, OCR text and the names of people in the photo.
"""

import re
import uuid
from collections.abc import Iterable
from typing import Any

from babel.dates import format_date
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session, selectinload

from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Album,
    AlbumAsset,
    Asset,
    Collection,
    Event,
    EventAsset,
    SearchDoc,
)
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.timeutil import utcnow

LOCALES = ("en", "ms")  # month names in both, so "march 2024" and "mac 2024" both match


def _words(name: str) -> str:
    # "IMG_2034-final.jpg" → "IMG 2034 final jpg": separators break words for the tokenizer.
    return re.sub(r"[_\-.]+", " ", name).strip()


def build_fields(s: Session, asset: Asset) -> dict[str, str]:
    fields: dict[str, str] = {"filename": _words(asset.original_filename)}
    meta = asset.meta
    if meta is not None:
        for key in ("title", "description", "artist"):
            value = getattr(meta, key, None)
            if value:
                fields[key] = str(value)
        if meta.keywords:
            fields["keywords"] = " ".join(str(k) for k in meta.keywords)
        camera = " ".join(x for x in (meta.camera_make, meta.camera_model, meta.lens) if x)
        if camera:
            fields["camera"] = camera
        place = " ".join(x for x in (meta.city, meta.state, meta.country) if x)
        if place:
            fields["place"] = place
    if asset.collection_id:
        collection = s.get(Collection, asset.collection_id)
        if collection is not None:
            fields["collection"] = collection.name
    albums = s.scalars(
        select(Album.name)
        .join(AlbumAsset, AlbumAsset.album_id == Album.id)
        # A restricted album's name would tell everyone what it holds (ADR 0010).
        .where(AlbumAsset.asset_id == asset.id, Album.visibility != "restricted")
        .order_by(Album.name)
    ).all()
    if albums:
        fields["albums"] = " · ".join(albums)
    from pixelarchive.services import annotations  # annotations queues refreshes from here

    fields.update(annotations.search_fields(s, asset))
    from pixelarchive.services import people

    names = people.names_in(s, asset.id)
    if names:
        fields["people"] = " · ".join(names)
    event = s.scalar(
        select(Event.name)
        .join(EventAsset, EventAsset.event_id == Event.id)
        .where(EventAsset.asset_id == asset.id, Event.hidden.is_(False))
    )
    if event:
        fields["event"] = event
    if asset.taken_at:
        months = {format_date(asset.taken_at, "LLLL", locale=loc) for loc in LOCALES}
        fields["date"] = " ".join([*sorted(months), str(asset.taken_at.year)])
    return fields


def refresh(s: Session, asset_ids: Iterable[uuid.UUID]) -> int:
    """Rebuild the docs for these assets (deleted assets drop out). Returns docs written."""
    ids = list(asset_ids)
    if not ids:
        return 0
    sqlite = s.get_bind().dialect.name == "sqlite"
    assets = s.scalars(
        select(Asset).where(Asset.id.in_(ids)).options(selectinload(Asset.meta))
    ).all()
    found = {a.id for a in assets}
    gone = [i for i in ids if i not in found]
    if gone:
        s.execute(delete(SearchDoc).where(SearchDoc.asset_id.in_(gone)))
    bodies: dict[uuid.UUID, str] = {}
    for asset in assets:
        fields = build_fields(s, asset)
        body = bodies[asset.id] = "\n".join(fields.values())
        doc = s.get(SearchDoc, asset.id)
        if doc is None:
            s.add(SearchDoc(asset_id=asset.id, text=body, fields=fields))
        else:
            doc.text, doc.fields, doc.updated_at = body, fields, utcnow()
    if sqlite:
        _sync_fts(s, ids, bodies)
    return len(assets)


def _sync_fts(s: Session, ids: list[uuid.UUID], bodies: dict[uuid.UUID, str]) -> None:
    for aid in ids:
        key = aid.hex  # how SQLAlchemy stores Uuid on SQLite
        s.execute(text("DELETE FROM search_fts WHERE asset_id = :id"), {"id": key})
        if aid in bodies:
            s.execute(
                text("INSERT INTO search_fts (asset_id, text) VALUES (:id, :t)"),
                {"id": key, "t": bodies[aid]},
            )


def enqueue_refresh(s: Session, asset_ids: Iterable[uuid.UUID]) -> None:
    """Queue a rebuild in the caller's transaction. Not deduplicated: sources change often and
    the job is idempotent."""
    ids = [str(i) for i in asset_ids]
    for i in range(0, len(ids), 500):
        enqueue(s, "search.refresh", {"asset_ids": ids[i : i + 500]}, queue="io")


@handler("search.refresh", queue="io")
def refresh_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with session_scope(ctx.session_factory) as s:
        n = refresh(s, [uuid.UUID(x) for x in payload["asset_ids"]])
    return {"refreshed": n}


def rebuild_all(s: Session) -> int:
    ids = list(s.scalars(select(Asset.id)))
    total = 0
    for i in range(0, len(ids), 500):
        total += refresh(s, ids[i : i + 500])
    return total
