"""Sessions, the signed-in user, roles and CSRF for the web UI.

The session is a signed cookie (Starlette SessionMiddleware, keyed by `secret_key`) holding the
user id, the user's `session_key` and a CSRF token. A cookie whose key is not the current one is
signed out: that is how sessions are ended from elsewhere (ADR 0024).

Every unsafe request must echo the token, as a `csrf_token` form field or an `X-CSRF-Token`
header (htmx sends the header, see static/js/archive.js).
"""

import secrets
import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response

from pixelarchive.api.deps import SessionDep
from pixelarchive.config import Settings
from pixelarchive.db.models import Role, User
from pixelarchive.services import logins, users

DEVICE_COOKIE = "pixelarchive_device"
ROLE_RANK = {Role.VIEWER: 0, Role.CONTRIBUTOR: 1, Role.CURATOR: 2, Role.ADMIN: 3}


class LoginRequired(Exception):
    """Raised by page dependencies; turned into a redirect to /login."""


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = secrets.token_urlsafe(32)
    return str(token)


async def verify_csrf(request: Request) -> None:
    sent = request.headers.get("x-csrf-token")
    if not sent:
        form = await request.form()  # cached by Starlette, the route can read it again
        value = form.get("csrf_token")
        sent = value if isinstance(value, str) else None
    expected = request.session.get("csrf")
    if not expected or not sent or not secrets.compare_digest(str(expected), sent):
        raise HTTPException(403, "CSRF token missing or wrong. Reload the page and try again.")


def sign_in(request: Request, user: User) -> None:
    request.session.clear()  # new session on login (no fixation)
    request.session["uid"] = str(user.id)
    request.session["key"] = user.session_key
    request.session["csrf"] = secrets.token_urlsafe(32)


def client_address(request: Request) -> str:
    """Behind a proxy this is the proxy's, unless FORWARDED_ALLOW_IPS names it (README)."""
    return request.client.host if request.client else "unknown"


def remember_device(response: Response, settings: Settings, user: User) -> None:
    """Mark this browser as one the user signed in with (ADR 0028)."""
    response.set_cookie(
        DEVICE_COOKIE,
        logins.device_token(settings, user),
        max_age=365 * 86400,
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
    )


def sign_out(request: Request) -> None:
    request.session.clear()


def optional_user(request: Request, s: SessionDep) -> User | None:
    raw = request.session.get("uid")
    if not raw:
        return None
    try:
        user = users.get_user(s, uuid.UUID(raw))
    except ValueError:
        return None
    key = str(request.session.get("key") or "")
    if user is None or not key or not secrets.compare_digest(key, user.session_key):
        return None
    return user


def current_user(user: Annotated[User | None, Depends(optional_user)]) -> User:
    if user is None:
        raise LoginRequired
    return user


def has_role(user: User, role: Role) -> bool:
    return ROLE_RANK.get(Role(user.role), 0) >= ROLE_RANK[role]


def require(role: Role) -> Callable[[User], User]:
    """Dependency factory: `user: Annotated[User, Depends(require(Role.CURATOR))]`."""

    def dep(user: Annotated[User, Depends(current_user)]) -> User:
        if not has_role(user, role):
            raise HTTPException(403, "You do not have permission to do this.")
        return user

    return dep


def actor(user: User) -> str:
    return f"user:{user.id}"


def flash(request: Request, message: str, kind: str = "success") -> None:
    request.session.setdefault("flash", []).append({"type": kind, "message": message})


def pull_flashes(request: Request) -> list[dict[str, str]]:
    return list(request.session.pop("flash", []))


UserDep = Annotated[User, Depends(current_user)]
