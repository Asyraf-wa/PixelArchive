"""Share links: show an album, or chosen photos, to people without an account (ADR 0019).

A link is a random token in the URL. It shows access-size copies only (never originals, no
metadata, so no GPS or camera serials), with ID numbers read by OCR always hidden, faces
pixelated when asked, and an optional watermark. A link can carry a password and always
has an expiry unless its maker chose "never"; revoking turns it off at once.

Pictures that need changing (hidden parts, watermark, download as JPEG) are drawn on first
request and kept under <library>/tmp/shares/<link>/ until the link is revoked or expires.
"""

import hashlib
import secrets
import shutil
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pyvips
import structlog
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from pixelarchive.config import Settings
from pixelarchive.db.models import Album, Asset, AssetStatus, File, FileRole, Role, ShareLink, User
from pixelarchive.i18n import N_
from pixelarchive.media import redact, watermark
from pixelarchive.services import albums, audit, sensitive
from pixelarchive.services.throttle import Limit, Throttle
from pixelarchive.storage.base import Storage, materialize
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

EXPIRY_DAYS = (1, 7, 30, 90)  # or None: never
DEFAULT_EXPIRY = 30
MAX_PHOTOS = 1000  # shown on one page; a bigger album shows its newest 1000
MIN_PASSWORD = 6  # shared by message with the people it is for, not an account password
MAX_TITLE = 200
MAX_MESSAGE = 2000
MAX_WATERMARK = 100
KINDS = {"grid": FileRole.THUMB_M, "view": FileRole.ACCESS, "download": FileRole.ACCESS}
JPEG_QUALITY = 85

# Wrong passwords: at most this many per link and address in the window, then wait.
TRIES = 5
TRY_WINDOW = 600.0
_tries = Throttle(TRY_WINDOW)
_draw_locks: dict[str, threading.Lock] = {}
_draw_lock = threading.Lock()
_hasher = PasswordHasher()
_RANK = {Role.VIEWER: 0, Role.CONTRIBUTOR: 1, Role.CURATOR: 2, Role.ADMIN: 3}


# ---- who may share -------------------------------------------------------------------------


def _curator(user: User) -> bool:
    return _RANK[Role(user.role)] >= _RANK[Role.CURATOR]


def can_share_album(user: User, album: Album) -> bool:
    """Curators and admins, and the album's own owner."""
    return _curator(user) or albums.can_manage(user, album)


def can_share_photos(user: User) -> bool:
    return _curator(user)


def can_manage(user: User, link: ShareLink) -> bool:
    return _curator(user) or link.created_by == user.id


# ---- making and ending links ---------------------------------------------------------------


def _clean(text: str | None, limit: int) -> str | None:
    text = " ".join((text or "").split())[:limit]
    return text or None


def create_link(
    s: Session,
    *,
    user: User,
    actor: str,
    title: str,
    album: Album | None = None,
    asset_ids: Iterable[uuid.UUID] = (),
    message: str | None = None,
    expires_days: int | None = DEFAULT_EXPIRY,
    password: str | None = None,
    watermark_text: str | None = None,
    allow_download: bool = False,
    blur_faces: bool = False,
) -> ShareLink:
    if expires_days is not None and expires_days not in EXPIRY_DAYS:
        raise ValueError(N_("Choose one of the expiry times offered."))
    if password and len(password) < MIN_PASSWORD:
        raise ValueError(N_("A link password needs at least 6 characters."))
    ids: list[str] | None = None
    if album is not None:
        if not can_share_album(user, album):
            raise PermissionError(N_("You cannot share this album."))
    else:
        if not can_share_photos(user):
            raise PermissionError(N_("Only curators and admins can share chosen photos."))
        wanted = list(dict.fromkeys(asset_ids))
        if len(wanted) > MAX_PHOTOS:
            raise ValueError(N_("A link can hold at most 1,000 photos."))
        ready = set(
            s.scalars(
                select(Asset.id).where(Asset.id.in_(wanted), Asset.status == AssetStatus.READY)
            )
        )
        ids = [str(i) for i in wanted if i in ready]
        if not ids:
            raise ValueError(N_("Choose at least one photo."))
    name = _clean(title, MAX_TITLE) or (album.name if album else None)
    if not name:
        raise ValueError(N_("Give the link a title."))
    link = ShareLink(
        token=secrets.token_urlsafe(24),
        title=name,
        message=(message or "").strip()[:MAX_MESSAGE] or None,
        album_id=album.id if album else None,
        asset_ids=ids,
        password_hash=_hasher.hash(password) if password else None,
        watermark=_clean(watermark_text, MAX_WATERMARK),
        allow_download=allow_download,
        blur_faces=blur_faces,
        expires_at=utcnow() + timedelta(days=expires_days) if expires_days else None,
        created_by=user.id,
        actor=actor,
    )
    s.add(link)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="share.create",
        entity="share_link",
        entity_id=link.id,
        after=describe(link),
    )
    return link


def describe(link: ShareLink) -> dict[str, object]:
    """What the audit log keeps about a link: never its token or password."""
    return {
        "title": link.title,
        "album_id": str(link.album_id) if link.album_id else None,
        "photos": len(link.asset_ids) if link.asset_ids is not None else None,
        "password": link.password_hash is not None,
        "watermark": link.watermark,
        "allow_download": link.allow_download,
        "blur_faces": link.blur_faces,
        "expires_at": link.expires_at.isoformat() if link.expires_at else None,
    }


def revoke(s: Session, settings: Settings, link: ShareLink, *, actor: str) -> bool:
    if link.revoked_at is not None:
        return False
    link.revoked_at = utcnow()
    audit.record(
        s,
        actor=actor,
        action="share.revoke",
        entity="share_link",
        entity_id=link.id,
        after={"title": link.title},
    )
    shutil.rmtree(_cache_root(settings) / str(link.id), ignore_errors=True)
    return True


def list_links(
    s: Session, *, user: User | None = None, album_id: uuid.UUID | None = None
) -> list[ShareLink]:
    """Newest first. `user`: only the links they made (None: everyone's)."""
    q = select(ShareLink).order_by(ShareLink.created_at.desc()).limit(500)
    if user is not None:
        q = q.where(ShareLink.created_by == user.id)
    if album_id is not None:
        q = q.where(ShareLink.album_id == album_id)
    return list(s.scalars(q))


# ---- visiting ------------------------------------------------------------------------------


def state(link: ShareLink, now: datetime | None = None) -> str:
    """ "active", "expired" or "revoked"."""
    if link.revoked_at is not None:
        return "revoked"
    if link.expires_at is not None and link.expires_at <= (now or utcnow()):
        return "expired"
    return "active"


def by_token(s: Session, token: str) -> ShareLink | None:
    if not token or len(token) > 64:
        return None
    return s.scalar(select(ShareLink).where(ShareLink.token == token))


def _limit(link: ShareLink, client: str) -> Limit:
    return Limit(f"{link.id}:{client}", TRIES)


def locked_out(link: ShareLink, client: str) -> bool:
    return _tries.full(_limit(link, client))


def check_password(link: ShareLink, password: str, client: str) -> bool:
    """True when `password` opens the link. Wrong tries are counted per address."""
    if link.password_hash is None:
        return True
    ticket = _tries.take([_limit(link, client)])
    if ticket is None:
        return False
    try:
        _hasher.verify(link.password_hash, password)
    except (VerificationError, InvalidHashError):
        return False
    _tries.give_back(ticket)
    return True


def record_view(link: ShareLink) -> None:
    """Counted per page view; no audit row (like an API key's last use)."""
    link.views = (link.views or 0) + 1
    link.last_viewed_at = utcnow()


def photo_ids(s: Session, settings: Settings, link: ShareLink) -> list[uuid.UUID]:
    """The photos the link shows now: library photos only (trashed ones drop out)."""
    if link.album_id is not None:
        album = s.get(Album, link.album_id)
        if album is None:
            return []
        return albums.photo_ids(s, settings, album, limit=MAX_PHOTOS)
    wanted = [uuid.UUID(i) for i in link.asset_ids or []]
    ready = set(
        s.scalars(select(Asset.id).where(Asset.id.in_(wanted), Asset.status == AssetStatus.READY))
    )
    return [i for i in wanted if i in ready]


@dataclass(frozen=True)
class Shown:
    asset: Asset
    width: int | None
    height: int | None


def photos(s: Session, settings: Settings, link: ShareLink) -> list[Shown]:
    ids = photo_ids(s, settings, link)
    found = {
        a.id: a
        for a in s.scalars(
            select(Asset).where(Asset.id.in_(ids)).options(selectinload(Asset.files))
        )
    }
    out = []
    for i in ids:
        a = found.get(i)
        if a is None or a.file(FileRole.ACCESS) is None:
            continue
        f = a.file(FileRole.ACCESS)
        out.append(Shown(a, f.width if f else None, f.height if f else None))
    return out


def shows(s: Session, settings: Settings, link: ShareLink, asset_id: uuid.UUID) -> bool:
    return asset_id in set(photo_ids(s, settings, link))


# ---- pictures ------------------------------------------------------------------------------


def _cache_root(settings: Settings) -> Path:
    return settings.work_dir / "shares"


def _lock_for(key: str) -> threading.Lock:
    with _draw_lock:
        return _draw_locks.setdefault(key, threading.Lock())


def _hidden(s: Session, link: ShareLink, asset: Asset) -> list[redact.Region]:
    return sensitive.regions(s, asset.id, ids=True, faces=link.blur_faces)


def _cached(
    settings: Settings, link: ShareLink, asset: Asset, kind: str, hide: list[redact.Region]
) -> Path:
    f = _rendition(asset, kind)
    recipe = repr((f.sha256, link.watermark, sorted((r.kind, r.bbox) for r in hide)))
    digest = hashlib.sha256(recipe.encode()).hexdigest()[:16]
    return _cache_root(settings) / str(link.id) / f"{asset.id}-{kind}-{digest}.jpg"


def _rendition(asset: Asset, kind: str) -> File:
    f = asset.file(KINDS[kind])
    if f is None:
        raise LookupError(f"no {KINDS[kind]} for {asset.id}")
    return f


def _draw(
    storage: Storage, f: File, hide: list[redact.Region], text: str | None, work: Path, out: Path
) -> None:
    src = materialize(storage, f.storage_key, work, f"source.{f.format or 'avif'}")
    img = pyvips.Image.new_from_file(str(src))
    if img.hasalpha():
        img = img.flatten(background=[255, 255, 255])
    if img.interpretation != "srgb":
        img = img.colourspace("srgb")
    img = redact.apply(img, hide)
    if text:
        img = watermark.apply(img, text)
    img.write_to_file(str(out), Q=JPEG_QUALITY, keep="none")


def picture(
    s: Session, storage: Storage, settings: Settings, link: ShareLink, asset: Asset, kind: str
) -> Path | None:
    """A JPEG of `asset` as this link shows it, or None when the stored rendition can be
    sent unchanged (nothing to hide, no watermark, not a download)."""
    f = _rendition(asset, kind)
    hide = _hidden(s, link, asset)
    if not hide and not link.watermark and kind != "download":
        return None
    out = _cached(settings, link, asset, kind, hide)
    if out.is_file():
        return out
    with _lock_for(str(out)):
        if out.is_file():
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".part.jpg")
        work = out.parent / f".{asset.id}-{kind}"
        work.mkdir(exist_ok=True)
        try:
            _draw(storage, f, hide, link.watermark, work, tmp)
            tmp.replace(out)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            tmp.unlink(missing_ok=True)
    return out


def draw_download(
    s: Session, storage: Storage, settings: Settings, link: ShareLink, asset: Asset, out: Path
) -> None:
    """The same JPEG as `picture(..., "download")`, written to `out` and not kept in the cache:
    a whole album of them would fill the disk."""
    f = _rendition(asset, "download")
    hide = _hidden(s, link, asset)
    cached = _cached(settings, link, asset, "download", hide)
    if cached.is_file():
        shutil.copyfile(cached, out)
        return
    _draw(storage, f, hide, link.watermark, out.parent, out)


def download_name(asset: Asset) -> str:
    return (asset.original_filename.rsplit(".", 1)[0] or "photo") + ".jpg"


def sweep(s: Session, settings: Settings) -> int:
    """Drop drawn pictures of links that are no longer active (or no longer exist)."""
    root = _cache_root(settings)
    if not root.is_dir():
        return 0
    active = {str(link.id) for link in s.scalars(select(ShareLink)) if state(link) == "active"}
    removed = 0
    for d in root.iterdir():
        if d.is_dir() and d.name not in active:
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return removed
