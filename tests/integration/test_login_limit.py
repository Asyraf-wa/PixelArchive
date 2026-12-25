"""Wrong passwords on the sign-in page are limited (ADR 0028)."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import AuditLog, Role
from pixelarchive.services import logins
from pixelarchive.services.throttle import Throttle
from pixelarchive.web.auth import DEVICE_COOKIE
from tests.integration.test_account_security import FORM_CSRF_RE, NEW_PASSWORD, PASSWORD, _csrf
from tests.integration.test_account_security import _user as make_user

ALI, SITI = "ali@example.org", "siti@example.org"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The time the limits see; and fewer tries, as each one hashes a password."""
    now = [1000.0]
    monkeypatch.setattr(logins, "PER_PLACE", 3)
    monkeypatch.setattr(logins, "PER_ACCOUNT", 7)
    monkeypatch.setattr(logins, "tries", Throttle(logins.WINDOW, clock=lambda: now[0]))
    return now


def _from(state: AppState, address: str) -> TestClient:
    return TestClient(create_app(state), follow_redirects=False, client=(address, 50000))


def _login(c: TestClient, email: str, password: str) -> Any:
    token = FORM_CSRF_RE.search(c.get("/login").text)
    assert token is not None
    return c.post("/login", data={"email": email, "password": password, "csrf_token": token[1]})


def test_wrong_passwords_have_to_wait(
    session_factory: sessionmaker[Session], app_state: AppState, clock: list[float]
) -> None:
    uid = make_user(session_factory, ALI, Role.VIEWER)
    make_user(session_factory, SITI, Role.VIEWER)
    c = _from(app_state, "203.0.113.9")
    for _ in range(logins.PER_PLACE):
        assert _login(c, ALI, "wrong").status_code == 401
    r = _login(c, f" {ALI.upper()}", PASSWORD)  # even the right one, or guessing would pay off
    assert r.status_code == 429
    assert "Wait ten minutes" in r.text
    assert "/forgot" in r.text
    assert r.headers["retry-after"] == "600"
    assert _login(c, SITI, PASSWORD).status_code == 303  # other accounts are not affected
    assert _login(_from(app_state, "198.51.100.7"), ALI, PASSWORD).status_code == 303
    clock[0] += logins.WINDOW
    assert _login(_from(app_state, "203.0.113.9"), ALI, PASSWORD).status_code == 303
    with session_scope(session_factory) as s:
        row = s.scalars(select(AuditLog).where(AuditLog.action == "login.limited")).one()
        assert (row.entity_id, row.ip) == (str(uid), "203.0.113.9")


def test_the_limit_does_not_tell_who_has_an_account(
    session_factory: sessionmaker[Session], app_state: AppState, clock: list[float]
) -> None:
    make_user(session_factory, ALI, Role.VIEWER)
    seen = []
    for email in (ALI, "my secret password@typo"):
        c = _from(app_state, "203.0.113.9")
        seen.append([_login(c, email, "wrong").status_code for _ in range(logins.PER_PLACE + 1)])
    assert seen[0] == seen[1]
    assert seen[0][-1] == 429
    with session_scope(session_factory) as s:
        for row in s.scalars(select(AuditLog).where(AuditLog.action == "login.limited")):
            assert "secret" not in f"{row.after}{row.entity_id}"  # what was typed is not kept


def test_the_owner_is_not_kept_out(
    session_factory: sessionmaker[Session], app_state: AppState, clock: list[float]
) -> None:
    """Guessing from many addresses, and from the owner's own (a proxy, an office)."""
    make_user(session_factory, ALI, Role.VIEWER)
    make_user(session_factory, SITI, Role.VIEWER)
    home = _from(app_state, "203.0.113.1")
    assert _login(home, ALI, PASSWORD).status_code == 303
    other = _from(app_state, "203.0.113.1")
    assert _login(other, SITI, PASSWORD).status_code == 303
    for n in range(logins.PER_ACCOUNT):
        address = f"203.0.113.{1 + n // logins.PER_PLACE}"
        assert _login(_from(app_state, address), ALI, "wrong").status_code == 401
    assert _login(_from(app_state, "198.51.100.7"), ALI, PASSWORD).status_code == 429
    assert _login(other, ALI, PASSWORD).status_code == 429  # known, but for another account
    csrf = _csrf(home)
    home.post("/logout", data={"csrf_token": csrf})
    assert home.get("/account").status_code == 303
    assert _login(home, ALI, PASSWORD).status_code == 303

    # A known browser is limited too, and its cookie cannot be made up or let anyone in.
    for _ in range(logins.PER_PLACE):
        assert _login(home, ALI, "wrong").status_code == 401
    assert _login(home, ALI, PASSWORD).status_code == 429
    cookie = home.cookies[DEVICE_COOKIE]
    uid, _nonce, signature = cookie.split(".")
    for made_up in (f"{uid}.{'0' * 32}.{signature}", f"{uid}.x", "x"):
        thief = _from(app_state, "198.51.100.8")
        thief.cookies.set(DEVICE_COOKIE, made_up)
        assert _login(thief, ALI, PASSWORD).status_code == 429
    thief = _from(app_state, "198.51.100.8")
    thief.cookies.set(DEVICE_COOKIE, cookie)
    assert thief.get("/account").status_code == 303


def test_one_address_over_many_accounts(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logins, "PER_ADDRESS", 5)
    make_user(session_factory, ALI, Role.VIEWER)
    c = _from(app_state, "203.0.113.9")
    for n in range(5):
        assert _login(c, f"u{n}@example.org", "wrong").status_code == 401
    assert _login(c, ALI, PASSWORD).status_code == 429
    assert _login(_from(app_state, "203.0.113.10"), ALI, PASSWORD).status_code == 303


def test_guessing_the_current_password(
    session_factory: sessionmaker[Session], app_state: AppState, clock: list[float]
) -> None:
    make_user(session_factory, ALI, Role.VIEWER)
    c = _from(app_state, "203.0.113.9")
    _login(c, ALI, PASSWORD)
    form = {"new": NEW_PASSWORD, "confirm": NEW_PASSWORD, "csrf_token": _csrf(c)}
    for _ in range(logins.PER_PLACE):
        r = c.post("/account/password", data={**form, "current": "wrong"})
        assert "not correct" in r.text
    r = c.post("/account/password", data={**form, "current": PASSWORD})
    assert "Wait ten minutes" in r.text
    clock[0] += logins.WINDOW
    assert c.post("/account/password", data={**form, "current": PASSWORD}).status_code == 303
