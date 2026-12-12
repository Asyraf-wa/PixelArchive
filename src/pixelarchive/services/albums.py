"""Albums: hand-picked sets of photos, and smart albums that hold a saved search instead.

A photo can be in many albums; removing a photo from an album or deleting an album never
touches the photo. Smart albums have no members: they show whatever their search finds now.

Access (ADR 0010): a library album is seen by everyone signed in and edited by contributors.
A restricted album is seen only by its owner, admins and the people it is shared with; its
photos stay in the library, but the album, its name and its membership are hidden from others.
`user=None` means the system (CLI, jobs): it sees everything.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlencode

from sqlalchemy import ColumnElement, delete, func, or_, select, true
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import (
    Album,
    AlbumAccess,
    AlbumAsset,
    Asset,
    AssetStatus,
    FileRole,
    Role,
    User,
)
from pixelarchive.i18n import N_
from pixelarchive.services import audit, library, webhooks
from pixelarchive.services.filters import SORT_AT, Filters
from pixelarchive.services.search.docs import enqueue_refresh

MAX_QUERY = 500
LIBRARY = "library"
RESTRICTED = "restricted"
VISIBILITIES = (LIBRARY, RESTRICTED)
LEVELS = ("view", "edit")
_RANK = {Role.VIEWER: 0, Role.CONTRIBUTOR: 1, Role.CURATOR: 2, Role.ADMIN: 3}


def _at_least(user: User, role: Role) -> bool:
    return _RANK.get(Role(user.role), 0) >= _RANK[role]


# ---------- access ----------


def visible_clause(user: User | None) -> ColumnElement[bool]:
    """SQL condition on `Album` for the albums `user` may see."""
    if user is None or _at_least(user, Role.ADMIN):
        return true()
    shared = select(AlbumAccess.album_id).where(AlbumAccess.user_id == user.id)
    return or_(
        Album.visibility != RESTRICTED,
        Album.created_by == user.id,
        Album.id.in_(shared),
    )


def _level(s: Session, user: User, album: Album) -> str | None:
    return s.scalar(
        select(AlbumAccess.level).where(
            AlbumAccess.album_id == album.id, AlbumAccess.user_id == user.id
        )
    )


def _sees(s: Session, user: User, album: Album) -> bool:
    if not album.restricted or _at_least(user, Role.ADMIN):
        return True
    return album.created_by == user.id or _level(s, user, album) is not None


def can_view(s: Session, user: User | None, album: Album) -> bool:
    if user is None:
        return True
    if not _sees(s, user, album):
        return False
    # A smart album filtered on an album would reveal that album's photos and size.
    inner_id = (album.rules or {}).get("album")
    if inner_id and inner_id != str(album.id):
        try:
            inner = s.get(Album, uuid.UUID(inner_id))
        except ValueError:
            return True
        return inner is None or _sees(s, user, inner)
    return True


def can_edit(s: Session, user: User | None, album: Album) -> bool:
    """Rename, add and remove photos. Contributors and up only, whatever was shared."""
    if user is None:
        return True
    if not _at_least(user, Role.CONTRIBUTOR):
        return False
    if not album.restricted or _at_least(user, Role.ADMIN) or album.created_by == user.id:
        return True
    return _level(s, user, album) == "edit"


def can_manage(user: User | None, album: Album) -> bool:
    """Change who can see the album, and delete it."""
    if user is None or _at_least(user, Role.ADMIN):
        return True
    if album.created_by == user.id and _at_least(user, Role.CONTRIBUTOR):
        return True
    return not album.restricted and _at_least(user, Role.CURATOR)


def get_visible(s: Session, user: User | None, album_id: uuid.UUID) -> Album | None:
    """The album, or None when it does not exist or `user` may not see it (never tell which)."""
    album = s.get(Album, album_id)
    return album if album is not None and can_view(s, user, album) else None


def check_filters(s: Session, user: User | None, f: Filters) -> bool:
    """False when the filters name an album `user` may not see."""
    return f.album is None or get_visible(s, user, f.album) is not None


def set_visibility(s: Session, album: Album, visibility: str, *, actor: str) -> bool:
    if visibility not in VISIBILITIES:
        raise ValueError(N_("Choose who can see the album."))
    if visibility == album.visibility:
        return False
    before = album.visibility
    album.visibility = visibility
    audit.record(
        s,
        actor=actor,
        action="album.visibility",
        entity="album",
        entity_id=album.id,
        before={"visibility": before},
        after={"visibility": visibility},
    )
    enqueue_refresh(s, _members(s, album))  # restricted album names leave the search text
    return True


def share(s: Session, album: Album, user: User, level: str, *, actor: str) -> bool:
    if level not in LEVELS:
        raise ValueError(N_("Choose view or edit."))
    if user.id == album.created_by:
        raise ValueError(N_("The owner can always see and edit the album."))
    row = s.get(AlbumAccess, (album.id, user.id))
    before = row.level if row else None
    if before == level:
        return False
    if row is None:
        s.add(AlbumAccess(album_id=album.id, user_id=user.id, level=level, granted_by=actor))
    else:
        row.level = level
    audit.record(
        s,
        actor=actor,
        action="album.share",
        entity="album",
        entity_id=album.id,
        before={"user": str(user.id), "level": before} if before else None,
        after={"user": str(user.id), "email": user.email, "level": level},
    )
    return True


def share_by_email(s: Session, album: Album, email: str, level: str, *, actor: str) -> User:
    user = s.scalar(
        select(User).where(User.email == email.strip().lower(), User.is_active.is_(True))
    )
    if user is None:
        raise ValueError(N_("No active account has that email address."))
    share(s, album, user, level, actor=actor)
    return user


def unshare(s: Session, album: Album, user_id: uuid.UUID, *, actor: str) -> bool:
    row = s.get(AlbumAccess, (album.id, user_id))
    if row is None:
        return False
    audit.record(
        s,
        actor=actor,
        action="album.unshare",
        entity="album",
        entity_id=album.id,
        before={"user": str(user_id), "level": row.level},
    )
    s.delete(row)
    return True


@dataclass(frozen=True)
class Share:
    user: User
    level: str


def shares(s: Session, album: Album) -> list[Share]:
    rows = s.execute(
        select(User, AlbumAccess.level)
        .join(AlbumAccess, AlbumAccess.user_id == User.id)
        .where(AlbumAccess.album_id == album.id)
        .order_by(User.email)
    ).all()
    return [Share(u, level) for u, level in rows]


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
    visibility: str = LIBRARY,
) -> Album:
    """Save a search and its filters as an album that fills itself."""
    if visibility not in VISIBILITIES:
        raise ValueError(N_("Choose who can see the album."))
    words = " ".join(query.split())[:MAX_QUERY]
    rules = filters.to_query()
    rules.pop("trash", None)  # a smart album shows library photos, never the trash
    if not words and not rules:
        raise ValueError(N_("Search for something or pick filters first."))
    album = Album(
        name=_clean_name(name),
        created_by=user_id,
        rules=rules,
        query=words or None,
        visibility=visibility,
    )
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
    s: Session,
    name: str,
    *,
    description: str = "",
    actor: str,
    user_id: uuid.UUID | None = None,
    visibility: str = LIBRARY,
) -> Album:
    if visibility not in VISIBILITIES:
        raise ValueError(N_("Choose who can see the album."))
    album = Album(
        name=_clean_name(name),
        description=description.strip() or None,
        created_by=user_id,
        visibility=visibility,
    )
    s.add(album)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="album.create",
        entity="album",
        entity_id=album.id,
        after={"name": album.name, "visibility": album.visibility},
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


NEW_ALBUM = "new"  # album choice that means "create one with this name"


@dataclass(frozen=True)
class UploadAlbum:
    """Where an upload's photos go: an existing album, or a new one made once a photo is in."""

    album_id: uuid.UUID | None = None
    new_name: str | None = None


def upload_album(s: Session, user: User, choice: str, new_name: str = "") -> UploadAlbum | None:
    """Check the album picked on the upload page before any file is stored. None: no album.
    Raises ValueError (msgid) when the choice is not an album this person can add to."""
    if not choice:
        return None
    if choice == NEW_ALBUM:
        return UploadAlbum(new_name=_clean_name(new_name))
    try:
        album = s.get(Album, uuid.UUID(choice))
    except ValueError:
        album = None
    if album is None or album.smart or not can_view(s, user, album) or not can_edit(s, user, album):
        raise ValueError(N_("Choose an album you can add photos to."))
    return UploadAlbum(album_id=album.id)


def add_uploaded(
    s: Session, user: User, target: UploadAlbum, ids: Iterable[uuid.UUID], *, actor: str
) -> tuple[Album, int] | None:
    """Put uploaded photos (new and already archived) in the chosen album. A new album is only
    created when at least one photo made it in, so a failed upload leaves no empty album."""
    wanted = list(ids)
    if not wanted:
        return None
    if target.album_id is not None:
        album = s.get(Album, target.album_id)
        if album is None:  # deleted while the files were uploading
            return None
    else:
        album = create_album(s, target.new_name or "", actor=actor, user_id=user.id)
    return album, add_assets(s, album, wanted, actor=actor)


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


def list_albums(
    s: Session,
    *,
    user: User | None = None,
    manual_only: bool = False,
    editable: bool = False,
) -> list[AlbumSummary]:
    """Albums `user` may see, by name. `manual_only` leaves out smart albums and `editable`
    keeps those `user` may add photos to (for "Add to album")."""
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
    query = select(Album).where(visible_clause(user)).order_by(Album.name)
    if manual_only:
        query = query.where(Album.rules.is_(None))
    out = []
    for a in s.scalars(query):
        if editable and not can_edit(s, user, a):
            continue
        if a.smart and not can_view(s, user, a):
            continue
        if not a.smart:
            out.append(AlbumSummary(a, int(counts.get(a.id, 0)), covers.get(a.id)))
        elif a.query:
            out.append(AlbumSummary(a, None, None))
        else:
            f = smart_filters(a)
            first = library.page(s, None, f, size=1).assets
            out.append(AlbumSummary(a, library.count(s, f), first[0].id if first else None))
    return out


def albums_of(s: Session, asset_id: uuid.UUID, user: User | None = None) -> list[Album]:
    return list(
        s.scalars(
            select(Album)
            .join(AlbumAsset, AlbumAsset.album_id == Album.id)
            .where(AlbumAsset.asset_id == asset_id, visible_clause(user))
            .order_by(Album.name)
        )
    )
