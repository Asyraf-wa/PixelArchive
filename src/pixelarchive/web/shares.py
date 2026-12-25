"""Share links in the web UI (ADR 0019): making and ending them, and the public pages people
without an account see at /s/<token>."""

import uuid
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Album, Asset, Role, ShareLink, User
from pixelarchive.i18n import gettext as _
from pixelarchive.services import albums, exports, share_zip, shares
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.media import serve_file
from pixelarchive.web.render import render
from pixelarchive.web.routes import _ids, _redirect

router = APIRouter(include_in_schema=False)

Csrf = Depends(verify_csrf)
Contributor = Annotated[User, Depends(auth.require(Role.CONTRIBUTOR))]
UNLOCKED = "share_links"  # session key: ids of links whose password was given
KEEP_UNLOCKED = 20
PUBLIC_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
}


def _url(request: Request, link: ShareLink) -> str:
    return f"{request.base_url}s/{link.token}"


def _expiry_choices() -> list[tuple[str, str]]:
    labels = {1: _("1 day"), 7: _("7 days"), 30: _("30 days"), 90: _("90 days")}
    return [(str(d), labels[d]) for d in shares.EXPIRY_DAYS] + [("never", _("Never"))]


def _link(s: SessionDep, user: User, link_id: uuid.UUID) -> ShareLink:
    link = s.get(ShareLink, link_id)
    if link is None or not shares.can_manage(user, link):
        raise HTTPException(404, "Link not found")
    return link


def _shareable_album(s: SessionDep, user: User, album_id: uuid.UUID) -> Album:
    album = albums.get_visible(s, user, album_id)
    if album is None:
        raise HTTPException(404, "Album not found")
    if not shares.can_share_album(user, album):
        raise HTTPException(403, "You cannot share this album.")
    return album


def _target(link: ShareLink, album: Album | None) -> str:
    if album is not None:
        return _("Album: %(name)s", name=album.name)
    count = len(link.asset_ids or [])
    return _("1 photo") if count == 1 else _("%(num)s photos", num=count)


# ---- managing links ------------------------------------------------------------------------


@router.get("/shares", response_class=HTMLResponse)
def shares_page(request: Request, s: SessionDep, user: Contributor) -> Response:
    mine_only = not shares.can_share_photos(user)  # curators and admins see every link
    found = shares.list_links(s, user=user if mine_only else None)
    album_names = {
        a.id: a for a in [s.get(Album, i) for i in {x.album_id for x in found if x.album_id}] if a
    }
    rows = [
        {
            "link": x,
            "state": shares.state(x),
            "target": _target(x, album_names.get(x.album_id) if x.album_id else None),
            "url": _url(request, x),
        }
        for x in found
    ]
    return render(
        request, "shares/index.html", {"rows": rows, "mine_only": mine_only}, s=s, user=user
    )


def _form(
    request: Request,
    s: SessionDep,
    user: User,
    *,
    album: Album | None = None,
    ids: list[uuid.UUID] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    ctx: dict[str, Any] = {
        "album": album,
        "ids": ids or [],
        "expiries": _expiry_choices(),
        "default_expiry": str(shares.DEFAULT_EXPIRY),
        "error": error,
    }
    return render(request, "shares/new.html", ctx, s=s, user=user, status_code=status_code)


@router.get("/shares/new", response_class=HTMLResponse)
def new_for_album(request: Request, s: SessionDep, user: Contributor, album: uuid.UUID) -> Response:
    return _form(request, s, user, album=_shareable_album(s, user, album))


@router.post("/shares/new", dependencies=[Csrf], response_class=HTMLResponse)
async def new_for_photos(request: Request, s: SessionDep, user: Contributor) -> Response:
    """From the photo grid's bulk bar: the form for the photos ticked there."""
    ids, form = await _ids(request)
    if not shares.can_share_photos(user):
        raise HTTPException(403, "Only curators and admins can share chosen photos.")
    if not ids:
        auth.flash(request, _("Choose at least one photo."), "warning")
        return _redirect(str(form.get("next") or "/photos"), request)
    return _form(request, s, user, ids=ids[: shares.MAX_PHOTOS])


@router.post("/shares", dependencies=[Csrf])
async def create(request: Request, s: SessionDep, user: Contributor) -> Response:
    ids, form = await _ids(request)
    album: Album | None = None
    if form.get("album_id"):
        try:
            album = _shareable_album(s, user, uuid.UUID(str(form.get("album_id"))))
        except ValueError as e:
            raise HTTPException(422, "Bad album id") from e
    expiry = str(form.get("expires") or shares.DEFAULT_EXPIRY)
    days: int | None = None
    if expiry != "never":
        days = int(expiry) if expiry.isdigit() else -1  # -1: refused by the service
    try:
        link = shares.create_link(
            s,
            user=user,
            actor=auth.actor(user),
            title=str(form.get("title") or ""),
            album=album,
            asset_ids=ids,
            message=str(form.get("message") or ""),
            expires_days=days,
            password=str(form.get("password") or "") or None,
            watermark_text=str(form.get("watermark") or ""),
            allow_download=form.get("allow_download") == "1",
            blur_faces=form.get("blur_faces") == "1",
        )
    except PermissionError as e:
        raise HTTPException(403, _(str(e))) from e
    except ValueError as e:
        s.rollback()
        return _form(request, s, user, album=album, ids=ids, error=_(str(e)), status_code=422)
    s.commit()
    auth.flash(request, _("Link created: copy it and send it to the people it is for."))
    return _redirect(f"/shares/{link.id}", request)


@router.get("/shares/{link_id}", response_class=HTMLResponse)
def link_page(
    request: Request, s: SessionDep, state: StateDep, user: Contributor, link_id: uuid.UUID
) -> Response:
    link = _link(s, user, link_id)
    album = s.get(Album, link.album_id) if link.album_id else None
    ctx = {
        "link": link,
        "state": shares.state(link),
        "url": _url(request, link),
        "target": _target(link, album),
        "album": album,
        "count": len(shares.photo_ids(s, state.settings, link)),
    }
    return render(request, "shares/link.html", ctx, s=s, user=user)


@router.post("/shares/{link_id}/revoke", dependencies=[Csrf])
def revoke(
    request: Request, s: SessionDep, state: StateDep, user: Contributor, link_id: uuid.UUID
) -> Response:
    link = _link(s, user, link_id)
    if shares.revoke(s, state.settings, link, actor=auth.actor(user)):
        s.commit()
        auth.flash(request, _("Link turned off. Anyone who opens it now sees that it has ended."))
    return _redirect(f"/shares/{link.id}", request)


# ---- the public side -----------------------------------------------------------------------


def _unlocked(request: Request, link: ShareLink) -> bool:
    return link.password_hash is None or str(link.id) in request.session.get(UNLOCKED, [])


def _public(request: Request, name: str, ctx: dict[str, Any], status_code: int = 200) -> Response:
    resp = render(request, name, ctx, status_code=status_code)
    resp.headers.update(PUBLIC_HEADERS)
    return resp


def _open(s: SessionDep, token: str) -> ShareLink:
    link = shares.by_token(s, token)
    if link is None:
        raise HTTPException(404, "Link not found")
    return link


@router.get("/s/{token}", response_class=HTMLResponse)
def visit(request: Request, s: SessionDep, state: StateDep, token: str) -> Response:
    link = _open(s, token)
    status = shares.state(link)
    if status != "active":
        return _public(request, "share/ended.html", {"link": link, "status": status}, 410)
    if not _unlocked(request, link):
        return _public(request, "share/password.html", {"link": link, "error": None})
    shown = shares.photos(s, state.settings, link)
    shares.record_view(link)
    s.commit()
    ctx = {"link": link, "photos": shown, "base": f"/s/{link.token}"}
    return _public(request, "share/gallery.html", ctx)


@router.post("/s/{token}", dependencies=[Csrf], response_class=HTMLResponse)
async def unlock(request: Request, s: SessionDep, token: str) -> Response:
    link = _open(s, token)
    if shares.state(link) != "active":
        return _redirect(f"/s/{token}")
    form = await request.form()
    client = auth.client_address(request)
    if shares.locked_out(link, client):
        ctx = {
            "link": link,
            "error": _("Too many wrong passwords. Wait ten minutes and try again."),
        }
        return _public(request, "share/password.html", ctx, 429)
    if not shares.check_password(link, str(form.get("password") or ""), client):
        ctx = {"link": link, "error": _("That password is not right.")}
        return _public(request, "share/password.html", ctx, 401)
    opened = [i for i in request.session.get(UNLOCKED, []) if i != str(link.id)]
    request.session[UNLOCKED] = [*opened, str(link.id)][-KEEP_UNLOCKED:]
    return _redirect(f"/s/{token}")


class ZipResponse(StreamingResponse):
    """Gives up the zip's place when the visitor leaves halfway, too."""

    def __init__(self, source: share_zip.ShareZip, filename: str) -> None:
        plain = "".join(c if c.isascii() and (c.isalnum() or c in " -_") else "_" for c in filename)
        disposition = (
            f"attachment; filename=\"{plain}.zip\"; filename*=UTF-8''{quote(filename)}.zip"
        )
        super().__init__(
            source,
            media_type="application/zip",
            headers={**PUBLIC_HEADERS, "Content-Disposition": disposition},
        )
        self.source = source

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.source.close()


@router.get("/s/{token}/zip")
def everything(request: Request, s: SessionDep, state: StateDep, token: str) -> Response:
    link = _open(s, token)
    if shares.state(link) != "active" or not _unlocked(request, link):
        return _redirect(f"/s/{token}")
    if not link.allow_download:
        raise HTTPException(404)
    shown = shares.photos(s, state.settings, link)
    if not shown:
        return _redirect(f"/s/{token}")
    try:
        source = share_zip.ShareZip(
            state.session_factory,
            state.storage,
            state.settings,
            link,
            shown,
            missing_note=_("These photos could not be included, by number:"),
        )
    except share_zip.Busy:
        busy = _("Others are downloading right now. Try again in a few minutes.")
        auth.flash(request, busy, "warning")
        return _redirect(f"/s/{token}")
    name = exports.safe_name(link.title)
    s.commit()  # gives the connection back: sending can take long
    return ZipResponse(source, name)


@router.get("/s/{token}/{asset_id}/{kind}")
def picture(
    request: Request, s: SessionDep, state: StateDep, token: str, asset_id: uuid.UUID, kind: str
) -> Response:
    link = _open(s, token)
    if kind not in shares.KINDS or shares.state(link) != "active" or not _unlocked(request, link):
        raise HTTPException(404)
    if kind == "download" and not link.allow_download:
        raise HTTPException(404)
    if not shares.shows(s, state.settings, link, asset_id):
        raise HTTPException(404)
    asset = s.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404)
    try:
        drawn = shares.picture(s, state.storage, state.settings, link, asset, kind)
    except LookupError as e:
        raise HTTPException(404) from e
    headers = {"Cache-Control": "private, max-age=300", "X-Robots-Tag": "noindex"}
    if drawn is None:
        resp = serve_file(request, state, asset, str(shares.KINDS[kind]))
        resp.headers.update(headers)
        return resp
    name = None
    if kind == "download":
        name = shares.download_name(asset)
    return FileResponse(
        drawn,
        media_type="image/jpeg",
        headers={**headers, "X-Content-Type-Options": "nosniff"},
        filename=name,
        content_disposition_type="attachment",
    )
