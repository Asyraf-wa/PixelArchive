"""People in the web UI: the people grid, one person's photos, naming, merging, hiding, and
deleting all face data. Face data stays on this server (ADR 0012)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Asset, Face, Person, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.i18n import ngettext
from pixelarchive.services import filters as filters_service
from pixelarchive.services import library, people
from pixelarchive.services.filters import Filters
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _back, _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Viewer = Annotated[User, Depends(auth.require(Role.VIEWER))]
Contributor = Annotated[User, Depends(auth.require(Role.CONTRIBUTOR))]
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]
PHOTOS = 120


def _person(s: SessionDep, person_id: uuid.UUID) -> Person:
    p = people.get(s, person_id)
    if p is None:
        raise HTTPException(404, "Person not found")
    return p


@router.get("/people", response_class=HTMLResponse)
def people_page(
    request: Request, s: SessionDep, state: StateDep, user: Viewer, hidden: bool = False
) -> Response:
    ctx = {
        "rows": people.list_people(s, hidden=hidden),
        "hidden_count": len(people.list_people(s, hidden=True)),
        "show_hidden": hidden,
        "module_on": people.module_on(state.settings),
        "stats": people.stats(s),
    }
    return render(request, "people/index.html", ctx, s=s, user=user)


@router.get("/people/faces/{face_id}.jpg")
def face_image(s: SessionDep, state: StateDep, user: Viewer, face_id: uuid.UUID) -> Response:
    face = people.face_for_crop(s, face_id)
    asset = s.get(Asset, face.asset_id) if face else None
    data = people.crop_jpeg(state.storage, face, asset) if face and asset else None
    if data is None:
        raise HTTPException(404)
    # Faces are personal: private cache only, and short, so deleted data stops showing.
    headers = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
    return Response(data, media_type="image/jpeg", headers=headers)


@router.get("/people/unknown", response_class=HTMLResponse)
def unknown_page(request: Request, s: SessionDep, state: StateDep, user: Viewer) -> Response:
    ctx = {
        "items": people.unknown_faces(s, state.settings),
        "names": [name for _, name, _ in filters_service.named_people(s)],
    }
    return render(request, "people/unknown.html", ctx, s=s, user=user)


def _face(s: SessionDep, face_id: uuid.UUID) -> Face:
    face = s.get(Face, face_id)
    if face is None:
        raise HTTPException(404, "Face not found")
    return face


@router.post("/people/faces/{face_id}/name", dependencies=[Csrf])
async def face_name(
    request: Request, s: SessionDep, user: Contributor, face_id: uuid.UUID
) -> Response:
    face = _face(s, face_id)
    form = await request.form()
    try:
        p = people.name_face(s, face, str(form.get("name") or ""), actor=auth.actor(user))
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
    else:
        s.commit()
        auth.flash(request, _("Saved as %(name)s.", name=p.name or ""))
    return _redirect(_back(form, "/people/unknown"), request)


@router.post("/people/faces/{face_id}/dismiss", dependencies=[Csrf])
async def face_dismiss(
    request: Request, s: SessionDep, user: Contributor, face_id: uuid.UUID
) -> Response:
    face = _face(s, face_id)
    form = await request.form()
    people.move_faces(s, [face], None, actor=auth.actor(user))
    s.commit()
    return _redirect(_back(form, "/people/unknown"), request)


@router.get("/people/{person_id}", response_class=HTMLResponse)
def person_page(request: Request, s: SessionDep, user: Viewer, person_id: uuid.UUID) -> Response:
    p = _person(s, person_id)
    f = Filters(person=p.id)
    ctx = {
        "person": p,
        "faces": people.person_faces(s, p.id),
        "names": [n for pid, n, _ in filters_service.named_people(s) if pid != p.id],
        "assets": library.page(s, None, f, size=PHOTOS).assets,
        "total": library.count(s, f),
        "others": [r for r in people.list_people(s) if r.person.id != p.id]
        + [r for r in people.list_people(s, hidden=True) if r.person.id != p.id],
    }
    return render(request, "people/person.html", ctx, s=s, user=user)


@router.post("/people/{person_id}/name", dependencies=[Csrf])
async def person_name(
    request: Request, s: SessionDep, user: Contributor, person_id: uuid.UUID
) -> Response:
    p = _person(s, person_id)
    form = await request.form()
    people.rename(s, p, str(form.get("name") or ""), actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Saved."))
    return _redirect(f"/people/{p.id}", request)


@router.post("/people/{person_id}/hide", dependencies=[Csrf])
async def person_hide(
    request: Request, s: SessionDep, user: Contributor, person_id: uuid.UUID
) -> Response:
    p = _person(s, person_id)
    form = await request.form()
    hide = form.get("hidden") == "1"
    people.set_hidden(s, p, hide, actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Hidden from People.") if hide else _("Shown in People."))
    return _redirect(f"/people/{p.id}", request)


@router.post("/people/{person_id}/merge", dependencies=[Csrf])
async def person_merge(
    request: Request, s: SessionDep, user: Contributor, person_id: uuid.UUID
) -> Response:
    p = _person(s, person_id)
    form = await request.form()
    others = []
    for raw in form.getlist("other"):
        try:
            other = people.get(s, uuid.UUID(str(raw)))
        except ValueError:
            continue
        if other is not None:
            others.append(other)
    try:
        moved = people.merge(s, p, others, actor=auth.actor(user))
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
    else:
        s.commit()
        auth.flash(request, _("Merged: %(num)s faces moved.", num=moved))
    return _redirect(f"/people/{p.id}", request)


@router.post("/people/{person_id}/faces", dependencies=[Csrf])
async def person_faces(
    request: Request, s: SessionDep, user: Contributor, person_id: uuid.UUID
) -> Response:
    """Fix a group: take faces out, split them into a new person, or move them to another."""
    p = _person(s, person_id)
    form = await request.form()
    faces = []
    for raw in form.getlist("face"):
        try:
            face = s.get(Face, uuid.UUID(str(raw)))
        except ValueError:
            continue
        if face is not None and face.person_id == p.id:
            faces.append(face)
    if not faces:
        auth.flash(request, _("Choose one or more faces first."), "warning")
        return _redirect(f"/people/{p.id}#faces", request)
    action = str(form.get("action") or "")
    actor = auth.actor(user)
    if action == "split":
        new = people.split(s, p, faces, actor=actor, name=str(form.get("new_name") or ""))
        s.commit()
        auth.flash(request, _("Moved to a new person."))
        return _redirect(f"/people/{new.id}", request)
    if action == "move":
        target = people.by_name(s, str(form.get("target") or ""))
        if target is None or target.id == p.id:
            auth.flash(request, _("Type the name of another person."), "warning")
            return _redirect(f"/people/{p.id}#faces", request)
        people.move_faces(s, faces, target, actor=actor)
    else:
        people.move_faces(s, faces, None, actor=actor)
    s.commit()
    n = len(faces)
    auth.flash(request, ngettext("%(num)s face moved.", "%(num)s faces moved.", n))
    return _redirect(f"/people/{p.id}", request)


@router.post("/people/purge", dependencies=[Csrf])
def people_purge(request: Request, s: SessionDep, user: Admin) -> Response:
    out = people.purge_all(s, actor=auth.actor(user))
    s.commit()
    msg = _("Deleted %(faces)s faces and %(people)s people.", **out)
    auth.flash(request, msg)
    return _redirect("/people", request)
