"""Albums: hand-picked sets of photos, and smart albums that hold a saved search instead.

A photo can be in many albums; removing a photo from an album or deleting an album never
touches the photo. Smart albums have no members: they show whatever their search finds now.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlencode

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Album, AlbumAsset, Asset, AssetStatus, FileRole
from pixelarchive.i18n import N_
from pixelarchive.services import audit, library, webhooks
from pixelarchive.services.filters import SORT_AT, Filters
from pixelarchive.services.search.docs import enqueue_refresh

MAX_QUERY = 500


@dataclass
class AlbumSummary:
    album: Album
    count: int | None  # None for smart albums with search words (counted when opened)
    cover: uuid.UUID | None  # most recently added photo that has a thumbnail

    @property
    def url(self) -> str:
        return smart_url(self.album) if self.album.smart else f"/photos?album={self.album.id}"


def smart_filters(album: Album) -> Filters:
    return Filters.from_query(album.rules or {})


def smart_url(album: Album) -> str:
    """Where a smart album's photos are shown: the search page, or the grid for filters only."""
    params = smart_filters(album).to_query()
    params["smart"] = str(album.id)
    if album.query:
        return "/search?" + urlencode({"q": album.query, **params})
    return "/photos?" + urlencode(params)


def create_smart_album(
    s: Session,
    name: str,
    *,
    query: str,
    filters: Filters,
    actor: str,
    user_id: uuid.UUID | None = None,
) -> Album:
    """Save a search and its filters as an album that fills itself."""
    words = " ".join(query.split())[:MAX_QUERY]
    rules = filters.to_query()
    rules.pop("trash", None)  # a smart album shows library photos, never the trash
    if not words and not rules:
        raise ValueError(N_("Search for something or pick filters first."))
    album = Album(name=_clean_name(name), created_by=user_id, rules=rules, query=words or None)
    s.add(album)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="album.create",
        entity="album",
        entity_id=album.id,
        after={"name": album.name, "smart": True, "query": album.query, "rules": rules},
    )
    webhooks.emit(s, "album.created", {"album_id": album.id, "name": album.name})
    return album


def photo_ids(s: Session, settings: Settings, album: Album, *, limit: int) -> list[uuid.UUID]:
    """The library photos an album shows, newest first: members of a manual album, or what a
    smart album's search words and filters find."""
    if album.smart and album.query:
        from pixelarchive.services.search import hybrid  # search imports albums

        res = hybrid.search(s, settings, album.query, smart_filters(album), limit=limit)
        return [h.asset.id for h in res.hits]
    f = smart_filters(album) if album.smart else Filters(album=album.id)
    return list(s.scalars(f.apply(select(Asset.id)).order_by(SORT_AT.desc()).limit(limit)))


def _members(s: Session, album: Album) -> list[uuid.UUID]:
    return list(s.scalars(select(AlbumAsset.asset_id).where(AlbumAsset.album_id == album.id)))


def _clean_name(name: str) -> str:
    name = " ".join(name.split())[:200]
    if not name:
        raise ValueError(N_("Give the album a name."))
    return name


def create_album(
    s: Session, name: str, *, description: str = "", actor: str, user_id: uuid.UUID | None = None
) -> Album:
    album = Album(
        name=_clean_name(name), description=description.strip() or None, created_by=user_id
    )
    s.add(album)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="album.create",
        entity="album",
        entity_id=album.id,
        after={"name": album.name},
    )
    webhooks.emit(s, "album.created", {"album_id": album.id, "name": album.name})
    return album


def update_album(s: Session, album: Album, *, name: str, description: str, actor: str) -> None:
    before = {"name": album.name, "description": album.description}
    album.name, album.description = _clean_name(name), description.strip() or None
    if album.name != before["name"]:
        enqueue_refresh(s, _members(s, album))  # album names are searchable
    audit.record(
        s,
        actor=actor,
        action="album.update",
        entity="album",
        entity_id=album.id,
        before=before,
        after={"name": album.name, "description": album.description},
    )


def delete_album(s: Session, album: Album, *, actor: str) -> None:
    audit.record(
        s,
        actor=actor,
        action="album.delete",
        entity="album",
        entity_id=album.id,
        before={"name": album.name},
    )
    members = _members(s, album)
    s.delete(album)
    s.flush()
    enqueue_refresh(s, members)


def add_assets(s: Session, album: Album, ids: Iterable[uuid.UUID], *, actor: str) -> int:
    if album.smart:
        raise ValueError(N_("Smart albums fill themselves; photos cannot be added by hand."))
    wanted = set(ids)
    present = set(s.scalars(select(AlbumAsset.asset_id).where(AlbumAsset.album_id == album.id)))
    valid = set(s.scalars(select(Asset.id).where(Asset.id.in_(wanted - present))))
    last = s.scalar(select(func.max(AlbumAsset.position)).where(AlbumAsset.album_id == album.id))
    pos = (last or 0) + 1
    for aid in sorted(valid, key=str):
        s.add(AlbumAsset(album_id=album.id, asset_id=aid, position=pos))
        pos += 1
    if valid:
        enqueue_refresh(s, valid)
        audit.record(
            s,
            actor=actor,
            action="album.add",
            entity="album",
            entity_id=album.id,
            after={"assets": [str(a) for a in sorted(valid, key=str)]},
        )
    return len(valid)


def remove_assets(s: Session, album: Album, ids: Iterable[uuid.UUID], *, actor: str) -> int:
    ids = list(ids)
    present = list(
        s.scalars(
            select(AlbumAsset.asset_id).where(
                AlbumAsset.album_id == album.id, AlbumAsset.asset_id.in_(ids)
            )
        )
    )
    s.execute(
        delete(AlbumAsset).where(AlbumAsset.album_id == album.id, AlbumAsset.asset_id.in_(present))
    )
    n = len(present)
    ids = present
    if n:
        enqueue_refresh(s, present)
        audit.record(
            s,
            actor=actor,
            action="album.remove",
            entity="album",
            entity_id=album.id,
            after={"assets": [str(a) for a in ids]},
        )
    return int(n or 0)


def get_album(s: Session, album_id: uuid.UUID) -> Album | None:
    return s.get(Album, album_id)


def find_album(s: Session, name: str) -> Album | None:
    return s.scalar(select(Album).where(Album.name == " ".join(name.split())))


def list_albums(s: Session, *, manual_only: bool = False) -> list[AlbumSummary]:
    """All albums by name. `manual_only` leaves out smart albums (for "Add to album")."""
    visible = (AlbumAsset.asset_id == Asset.id) & (Asset.status == AssetStatus.READY)
    counts = dict(
        s.execute(
            select(AlbumAsset.album_id, func.count())
            .join(Asset, visible)
            .group_by(AlbumAsset.album_id)
        ).all()
    )
    covers: dict[uuid.UUID, uuid.UUID] = {}
    for album_id, asset_id in s.execute(
        select(AlbumAsset.album_id, AlbumAsset.asset_id)
        .join(Asset, visible)
        .where(Asset.files.any(role=FileRole.THUMB_S))
        .order_by(AlbumAsset.album_id, AlbumAsset.added_at.desc())
    ).all():
        covers.setdefault(album_id, asset_id)
    query = select(Album).order_by(Album.name)
    if manual_only:
        query = query.where(Album.rules.is_(None))
    out = []
    for a in s.scalars(query):
        if not a.smart:
            out.append(AlbumSummary(a, int(counts.get(a.id, 0)), covers.get(a.id)))
        elif a.query:
            out.append(AlbumSummary(a, None, None))
        else:
            f = smart_filters(a)
            first = library.page(s, None, f, size=1).assets
            out.append(AlbumSummary(a, library.count(s, f), first[0].id if first else None))
    return out


def albums_of(s: Session, asset_id: uuid.UUID) -> list[Album]:
    return list(
        s.scalars(
            select(Album)
            .join(AlbumAsset, AlbumAsset.album_id == Album.id)
            .where(AlbumAsset.asset_id == asset_id)
            .order_by(Album.name)
        )
    )
