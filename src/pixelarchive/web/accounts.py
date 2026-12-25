"""Invitations, ending sessions (ADR 0024) and password reset links (ADR 0027)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Invite, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.services import invites, resets, users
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
    return _secret(render(request, "auth/invite.html", ctx, status_code=status))


def _secret(r: Response) -> Response:
    """For pages whose address, or text, is a working link."""
    r.headers["Referrer-Policy"] = "no-referrer"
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
    done = _to("/photos")
    auth.remember_device(done, state.settings, user)
    return done


# ---------- Password reset ----------


@router.post("/users/{user_id}/reset", dependencies=[Csrf])
def reset_link(
    request: Request, s: SessionDep, state: StateDep, user: Admin, user_id: uuid.UUID
) -> Response:
    target = users.find_user(s, user_id)
    if target is None:
        raise HTTPException(404, "User not found")
    if not target.is_active:
        auth.flash(request, _("Reactivate the account first."), "warning")
        return _to("/users")
    url = resets.create_for(
        s, state.settings, target, base=str(request.base_url), actor=auth.actor(user)
    )
    s.commit()
    # Shown in the answer itself: a flash message would keep the link in the session cookie.
    ctx = {"target": target, "url": url, "hours": resets.ADMIN_HOURS}
    return _secret(render(request, "system/reset_link.html", ctx, s=s, user=user))


@router.get("/forgot", response_class=HTMLResponse)
def forgot_form(request: Request, state: StateDep) -> Response:
    return render(
        request, "auth/forgot.html", {"self_service": resets.self_service(state.settings)}
    )


@router.post("/forgot", dependencies=[Csrf])
def forgot(
    request: Request, s: SessionDep, state: StateDep, email: Annotated[str, Form()] = ""
) -> Response:
    if not resets.self_service(state.settings):
        return _to("/forgot")
    body = _(
        "Hello,\n\nSomeone, hopefully you, asked for a new password for the photo archive "
        "(PixelArchive). Choose it here:\n\n%(link)s\n\nThe link works once, for one hour. If it "
        "was not you, ignore this email: your password stays the same.\n",
        link=resets.LINK,
    )
    resets.request(
        s,
        state.settings,
        email,
        subject=_("Choose a new password for the photo archive"),
        body=body,
    )
    s.commit()
    return render(request, "auth/forgot.html", {"sent": True})  # the same for every address


def _reset_page(
    request: Request, account: User | None, *, error: str = "", status: int = 200
) -> Response:
    ctx = {"account": account, "error": error}
    return _secret(render(request, "auth/reset.html", ctx, status_code=status))


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_form(request: Request, s: SessionDep, state: StateDep, token: str) -> Response:
    account = resets.by_token(s, state.settings, token)
    return _reset_page(request, account, status=200 if account else 404)


@router.post("/reset/{token}", dependencies=[Csrf])
def reset_save(
    request: Request,
    s: SessionDep,
    state: StateDep,
    token: str,
    password: Annotated[str, Form()] = "",
) -> Response:
    account = resets.by_token(s, state.settings, token, lock=True)
    if account is None:
        return _reset_page(request, None, status=404)
    try:
        resets.apply(s, account, password)
    except ValueError as e:
        return _reset_page(request, account, error=_(str(e)), status=422)
    s.commit()
    auth.sign_in(request, account)
    auth.flash(request, _("Your new password is saved."))
    done = _to("/photos")
    auth.remember_device(done, state.settings, account)
    return done
