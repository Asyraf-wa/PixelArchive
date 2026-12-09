"""Pages for connecting other programs: API keys (everyone, under Account) and webhooks
(admins). Secrets are shown once, in the response that created them, never in a flash
message (those live in the session cookie)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep
from pixelarchive.db.models import Role, User, Webhook
from pixelarchive.i18n import gettext as _
from pixelarchive.services import api_keys, webhooks
from pixelarchive.web import auth
from pixelarchive.web.auth import UserDep, verify_csrf
from pixelarchive.web.render import render

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]


def _see_other(url: str) -> Response:
    return Response(status_code=303, headers={"Location": url})


# ---------- API keys ----------


def _keys_ctx(s: SessionDep, user: User, **extra: Any) -> dict[str, Any]:
    return {
        "keys": api_keys.list_keys(s, user),
        "allowed": api_keys.allowed_scopes(user),
        "is_active": api_keys.is_active,
        **extra,
    }


@router.get("/account/keys", response_class=HTMLResponse)
def keys_page(request: Request, s: SessionDep, user: UserDep) -> Response:
    return render(request, "system/keys.html", _keys_ctx(s, user), s=s, user=user)


@router.post("/account/keys", dependencies=[Csrf])
def keys_create(
    request: Request,
    s: SessionDep,
    user: UserDep,
    name: Annotated[str, Form()] = "",
    scopes: Annotated[list[str] | None, Form()] = None,
    expires: Annotated[str, Form()] = "",
) -> Response:
    try:
        days = int(expires) if expires.strip() else None
    except ValueError:
        days = 0  # rejected by the service with a clear message
    try:
        key, secret = api_keys.create_key(
            s, user, name, scopes or [], actor=auth.actor(user), expires_days=days
        )
    except ValueError as e:
        s.rollback()
        ctx = _keys_ctx(s, user, error=_(str(e)), form={"name": name, "scopes": scopes or []})
        return render(request, "system/keys.html", ctx, s=s, user=user, status_code=422)
    s.commit()
    ctx = _keys_ctx(s, user, created=key, secret=secret, base=str(request.base_url).rstrip("/"))
    return render(request, "system/keys.html", ctx, s=s, user=user, status_code=201)


@router.post("/account/keys/{key_id}/revoke", dependencies=[Csrf])
def keys_revoke(request: Request, s: SessionDep, user: UserDep, key_id: uuid.UUID) -> Response:
    if api_keys.revoke(s, key_id, by=user, actor=auth.actor(user)):
        s.commit()
        auth.flash(request, _("Key revoked. Programs using it can no longer connect."))
    return _see_other("/account/keys")


# ---------- webhooks ----------


def _hooks_ctx(s: SessionDep, **extra: Any) -> dict[str, Any]:
    hooks = webhooks.list_webhooks(s)
    return {
        "hooks": hooks,
        "events": webhooks.EVENTS,
        "deliveries": {h.id: webhooks.deliveries(s, h.id, limit=10) for h in hooks},
        **extra,
    }


def _hook(s: SessionDep, hook_id: uuid.UUID) -> Webhook:
    hook = s.get(Webhook, hook_id)
    if hook is None:
        raise HTTPException(404, "Webhook not found")
    return hook


@router.get("/webhooks", response_class=HTMLResponse)
def webhooks_page(request: Request, s: SessionDep, user: Admin) -> Response:
    return render(request, "system/webhooks.html", _hooks_ctx(s), s=s, user=user)


@router.post("/webhooks", dependencies=[Csrf])
def webhooks_create(
    request: Request,
    s: SessionDep,
    user: Admin,
    url: Annotated[str, Form()] = "",
    events: Annotated[list[str] | None, Form()] = None,
) -> Response:
    try:
        hook = webhooks.create_webhook(s, url, events or [], actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        ctx = _hooks_ctx(s, error=_(str(e)), form={"url": url, "events": events or []})
        return render(request, "system/webhooks.html", ctx, s=s, user=user, status_code=422)
    s.commit()
    ctx = _hooks_ctx(s, created=hook, secret=hook.secret)
    return render(request, "system/webhooks.html", ctx, s=s, user=user, status_code=201)


@router.post("/webhooks/{hook_id}/active", dependencies=[Csrf])
def webhooks_active(
    request: Request,
    s: SessionDep,
    user: Admin,
    hook_id: uuid.UUID,
    active: Annotated[bool, Form()] = False,
) -> Response:
    hook = _hook(s, hook_id)
    webhooks.update_webhook(
        s, hook, url=hook.url, events=list(hook.events), active=active, actor=auth.actor(user)
    )
    s.commit()
    auth.flash(request, _("Webhook turned on.") if active else _("Webhook paused."))
    return _see_other("/webhooks")


@router.post("/webhooks/{hook_id}/test", dependencies=[Csrf])
def webhooks_test(request: Request, s: SessionDep, user: Admin, hook_id: uuid.UUID) -> Response:
    webhooks.send_test(s, _hook(s, hook_id))
    s.commit()
    auth.flash(request, _("Test event queued. Reload in a moment to see the result."))
    return _see_other("/webhooks")


@router.post("/webhooks/{hook_id}/delete", dependencies=[Csrf])
def webhooks_delete(request: Request, s: SessionDep, user: Admin, hook_id: uuid.UUID) -> Response:
    webhooks.delete_webhook(s, _hook(s, hook_id), actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Webhook deleted."))
    return _see_other("/webhooks")
