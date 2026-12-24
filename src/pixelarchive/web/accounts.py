"""Invitations and ending sessions (ADR 0024)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Invite, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.services import invites, users
from pixelarchive.web import auth
from pixelarchive.web.auth import UserDep, verify_csrf
from pixelarchive.web.render import render

router = APIRouter(include_in_schema=False)

Csrf = Depends(verify_csrf)
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]


def _to(url: str) -> Response:
    return RedirectResponse(url, status_code=303)


@router.post("/account/sessions", dependencies=[Csrf])
def end_own_sessions(request: Request, s: SessionDep, user: UserDep) -> Response:
    users.end_sessions(s, user, actor=auth.actor(user))
    s.commit()
    auth.sign_in(request, user)  # this browser stays
    auth.flash(request, _("Signed out everywhere else."))
    return _to("/account")


@router.post("/users/{user_id}/sessions", dependencies=[Csrf])
def end_user_sessions(request: Request, s: SessionDep, user: Admin, user_id: uuid.UUID) -> Response:
    target = users.find_user(s, user_id)
    if target is None:
        raise HTTPException(404, "User not found")
    users.end_sessions(s, target, actor=auth.actor(user))
    s.commit()
    if target.id == user.id:
        auth.sign_in(request, user)
    auth.flash(request, _("%(name)s is signed out on every device.", name=target.display_name))
    return _to("/users")


@router.post("/users/invites", dependencies=[Csrf])
def invite_create(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: Admin,
    email: Annotated[str, Form()] = "",
    name: Annotated[str, Form(max_length=200)] = "",
    role: Annotated[str, Form()] = Role.VIEWER,
) -> Response:
    try:
        chosen = Role(role)
    except ValueError as e:
        raise HTTPException(422, "Unknown role") from e
    try:
        invite = invites.create(s, email, name=name, role=chosen, by=user)
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _to("/users")
    body = _(
        "Hello,\n\n%(by)s invited you to a photo archive (PixelArchive). Choose your password "
        "here to create your account:\n\n%(link)s\n\nThe link works once, for %(days)s days. If "
        "you did not expect this, ignore this email.\n",
        by=user.display_name,
        link=invites.LINK,
        days=invites.EXPIRES_DAYS,
    )
    subject = _("Your invitation to the photo archive")
    sent = invites.queue_email(
        s, state.settings, invite, base=str(request.base_url), subject=subject, body=body
    )
    s.commit()
    auth.flash(
        request,
        _("Invitation on its way to %(email)s.", email=invite.email)
        if sent
        else _("Invitation ready. Copy the link and send it to %(email)s.", email=invite.email),
    )
    return _to("/users")


@router.post("/users/invites/{invite_id}/withdraw", dependencies=[Csrf])
def invite_withdraw(request: Request, s: SessionDep, user: Admin, invite_id: uuid.UUID) -> Response:
    invite = s.get(Invite, invite_id)
    if invite is not None:  # else already used or withdrawn
        invites.withdraw(s, invite, actor=auth.actor(user))
        s.commit()
    auth.flash(request, _("Invitation withdrawn. Its link no longer works."))
    return _to("/users")


def _page(
    request: Request, invite: Invite | None, *, name: str = "", error: str = "", status: int = 200
) -> Response:
    ctx = {"invite": invite, "name": name, "error": error}
    r = render(request, "auth/invite.html", ctx, status_code=status)
    r.headers["Referrer-Policy"] = "no-referrer"  # the address is the secret
    r.headers["Cache-Control"] = "no-store"
    return r


@router.get("/invite/{token}", response_class=HTMLResponse)
def invite_form(request: Request, s: SessionDep, state: StateDep, token: str) -> Response:
    invite = invites.by_token(s, state.settings, token)
    if invite is None:
        return _page(request, None, status=404)
    return _page(request, invite, name=invite.display_name)


@router.post("/invite/{token}", dependencies=[Csrf])
def invite_accept(
    request: Request,
    s: SessionDep,
    state: StateDep,
    token: str,
    name: Annotated[str, Form(max_length=200)] = "",
    password: Annotated[str, Form()] = "",
) -> Response:
    invite = invites.by_token(s, state.settings, token, lock=True)
    if invite is None:
        return _page(request, None, status=404)
    try:
        user = invites.accept(s, invite, name=name, password=password)
    except ValueError as e:
        s.rollback()
        return _page(request, invite, name=name, error=_(str(e)), status=422)
    s.commit()
    auth.sign_in(request, user)
    auth.flash(request, _("Your account is ready. Welcome!"))
    return _to("/photos")
