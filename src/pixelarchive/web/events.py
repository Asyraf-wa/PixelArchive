"""Events in the web UI (ADR 0022): the Events page and people's corrections. One event is
shown by the photo grid as `/photos?event=<id>`, so filters and selection work there too."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Event, Role, User
from pixelarchive.i18n import current_locale, ngettext
from pixelarchive.i18n import gettext as _
from pixelarchive.services import events
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _back, _ids, _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Viewer = Annotated[User, Depends(auth.require(Role.VIEWER))]
Contributor = Annotated[User, Depends(auth.require(Role.CONTRIBUTOR))]
Curator = Annotated[User, Depends(auth.require(Role.CURATOR))]


def _event(s: SessionDep, event_id: uuid.UUID) -> Event:
    event = events.get(s, event_id)
    if event is None:
        raise HTTPException(404, "Event not found")
    return event


def _url(event_id: uuid.UUID) -> str:
    return f"/photos?event={event_id}"


@router.get("/events", response_class=HTMLResponse)
def events_page(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: Viewer,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    hidden: bool = False,
) -> Response:
    ctx = {
        "rows": events.list_events(
            s, state.settings, current_locale.get(), hidden=hidden, page=page
        ),
        "page": page,
        "has_next": events.count(s, hidden=hidden) > page * events.PAGE,
        "show_hidden": hidden,
        "hidden_count": events.count(s, hidden=True),
        "min_photos": state.settings.events.min_photos,
    }
    return render(request, "events/index.html", ctx, s=s, user=user)


@router.post("/events/rebuild", dependencies=[Csrf])
def events_rebuild(request: Request, s: SessionDep, user: Curator) -> Response:
    events.enqueue_rebuild(s)
    s.commit()
    auth.flash(request, _("Looking for events. Refresh this page in a moment."))
    return _redirect("/events", request)


@router.post("/events/{event_id}/edit", dependencies=[Csrf])
async def event_edit(
    request: Request, s: SessionDep, user: Contributor, event_id: uuid.UUID
) -> Response:
    event = _event(s, event_id)
    form = await request.form()
    try:
        events.update(
            s,
            event,
            name=str(form.get("name") or ""),
            description=str(form.get("description") or ""),
            actor=auth.actor(user),
        )
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
    else:
        s.commit()
        auth.flash(request, _("Saved."))
    return _redirect(_url(event_id), request)


@router.post("/events/{event_id}/hide", dependencies=[Csrf])
async def event_hide(
    request: Request, s: SessionDep, user: Contributor, event_id: uuid.UUID
) -> Response:
    event = _event(s, event_id)
    form = await request.form()
    hide = form.get("hidden") == "1"
    events.set_hidden(s, event, hide, actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Event hidden.") if hide else _("Event shown again."))
    return _redirect("/events" if hide else _url(event_id), request)


@router.post("/events/{event_id}/merge", dependencies=[Csrf])
async def event_merge(
    request: Request, s: SessionDep, user: Contributor, event_id: uuid.UUID
) -> Response:
    event = _event(s, event_id)
    form = await request.form()
    try:
        other = events.get(s, uuid.UUID(str(form.get("other") or "")))
    except ValueError:
        other = None
    if other is None or other.id == event.id:
        auth.flash(request, _("Choose another event to merge with."), "warning")
        return _redirect(_url(event_id), request)
    n = events.merge(s, event, other, actor=auth.actor(user))
    s.commit()
    auth.flash(request, ngettext("%(num)s photo moved here.", "%(num)s photos moved here.", n))
    return _redirect(_url(event_id), request)


@router.post("/events/{event_id}/remove", dependencies=[Csrf])
async def event_remove(
    request: Request, s: SessionDep, user: Contributor, event_id: uuid.UUID
) -> Response:
    event = _event(s, event_id)
    ids, form = await _ids(request)
    n = events.remove_assets(s, event, ids, actor=auth.actor(user))
    s.commit()
    auth.flash(
        request,
        ngettext(
            "%(num)s photo removed from the event.", "%(num)s photos removed from the event.", n
        ),
    )
    return _redirect(_back(form, _url(event_id)), request)


@router.post("/events/{event_id}/album", dependencies=[Csrf])
def event_album(
    request: Request, s: SessionDep, state: StateDep, user: Contributor, event_id: uuid.UUID
) -> Response:
    album = events.to_album(
        s,
        state.settings,
        _event(s, event_id),
        lang=current_locale.get(),
        actor=auth.actor(user),
        user_id=user.id,
    )
    s.commit()
    auth.flash(request, _("Album created from this event."))
    return _redirect(f"/photos?album={album.id}", request)
