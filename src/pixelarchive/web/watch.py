"""Watch folders in the web UI (admins, ADR 0016): folders on the server imported
automatically. Their files are only read."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Collection, Role, User, WatchFolder
from pixelarchive.i18n import gettext as _
from pixelarchive.services import albums, watch
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]


def _ctx(s: SessionDep, state: StateDep, user: User, **extra: Any) -> dict[str, Any]:
    folders = watch.list_folders(s)
    names = {c.id: c.name for c in s.scalars(select(Collection).order_by(Collection.name))}
    album_list = albums.list_albums(s, user=user, manual_only=True)
    return {
        "folders": folders,
        "collections": names,
        "albums": {a.album.id: a.album.name for a in album_list},
        "intervals": watch.INTERVALS,
        "roots": state.settings.resolved_watch_roots,
        "settle": state.settings.ingest.watch_settle_seconds,
        **extra,
    }


def _folder(s: SessionDep, folder_id: uuid.UUID) -> WatchFolder:
    f = s.get(WatchFolder, folder_id)
    if f is None:
        raise HTTPException(404, "Watch folder not found")
    return f


def _uuid(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw) if raw else None
    except ValueError:
        return None


@router.get("/watch", response_class=HTMLResponse)
def watch_page(request: Request, s: SessionDep, state: StateDep, user: Admin) -> Response:
    return render(request, "system/watch.html", _ctx(s, state, user), s=s, user=user)


@router.post("/watch", dependencies=[Csrf])
def watch_create(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: Admin,
    path: Annotated[str, Form()] = "",
    collection_id: Annotated[str, Form()] = "",
    album_id: Annotated[str, Form()] = "",
    interval_minutes: Annotated[int, Form()] = 5,
    recursive: Annotated[bool, Form()] = False,
) -> Response:
    try:
        f = watch.create(
            s,
            state.settings,
            path,
            collection_id=_uuid(collection_id),
            album_id=_uuid(album_id),
            recursive=recursive,
            interval_minutes=interval_minutes,
            actor=auth.actor(user),
            user_id=user.id,
        )
        watch.request_scan(s, f, now=True)
    except ValueError as e:
        s.rollback()
        form = {
            "path": path,
            "collection_id": collection_id,
            "album_id": album_id,
            "interval_minutes": interval_minutes,
            "recursive": recursive,
        }
        ctx = _ctx(s, state, user, error=_(str(e)), form=form)
        return render(request, "system/watch.html", ctx, s=s, user=user, status_code=422)
    s.commit()
    auth.flash(request, _("Watching %(path)s. The first scan starts shortly.", path=f.path))
    return _redirect("/watch", request)


@router.post("/watch/{folder_id}", dependencies=[Csrf])
def watch_update(
    request: Request,
    s: SessionDep,
    user: Admin,
    folder_id: uuid.UUID,
    collection_id: Annotated[str, Form()] = "",
    album_id: Annotated[str, Form()] = "",
    interval_minutes: Annotated[int, Form()] = 5,
    recursive: Annotated[bool, Form()] = False,
) -> Response:
    f = _folder(s, folder_id)
    try:
        watch.update(
            s,
            f,
            collection_id=_uuid(collection_id),
            album_id=_uuid(album_id),
            recursive=recursive,
            interval_minutes=interval_minutes,
            enabled=f.enabled,
            actor=auth.actor(user),
        )
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "danger")
        return _redirect("/watch", request)
    s.commit()
    auth.flash(request, _("Saved. New photos from this folder follow the new settings."))
    return _redirect("/watch", request)


@router.post("/watch/{folder_id}/enabled", dependencies=[Csrf])
def watch_enabled(
    request: Request,
    s: SessionDep,
    user: Admin,
    folder_id: uuid.UUID,
    enabled: Annotated[bool, Form()] = False,
) -> Response:
    f = _folder(s, folder_id)
    watch.update(
        s,
        f,
        collection_id=f.collection_id,
        album_id=f.album_id,
        recursive=f.recursive,
        interval_minutes=f.interval_minutes,
        enabled=enabled,
        actor=auth.actor(user),
    )
    if enabled:
        watch.request_scan(s, f, now=True)
    s.commit()
    auth.flash(request, _("Watching again.") if enabled else _("Paused."))
    return _redirect("/watch", request)


@router.post("/watch/{folder_id}/scan", dependencies=[Csrf])
def watch_scan(request: Request, s: SessionDep, user: Admin, folder_id: uuid.UUID) -> Response:
    f = _folder(s, folder_id)
    watch.request_scan(s, f, now=True)
    s.commit()
    auth.flash(request, _("Scan queued. New photos appear once they are processed."))
    return _redirect("/watch", request)


@router.post("/watch/{folder_id}/delete", dependencies=[Csrf])
def watch_delete(request: Request, s: SessionDep, user: Admin, folder_id: uuid.UUID) -> Response:
    f = _folder(s, folder_id)
    watch.delete(s, f, actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("No longer watched. Photos already imported stay."))
    return _redirect("/watch", request)
