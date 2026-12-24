"""Password reset links (ADR 0027)."""

import html
import re
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import AuditLog, Job, Role, User
from pixelarchive.jobs import Worker
from pixelarchive.services import mail, resets, users
from tests.integration.test_account_security import (
    FORM_CSRF_RE,
    NEW_PASSWORD,
    PASSWORD,
    _browser,
    _signed_in,
    _user,
)

LINK_RE = re.compile(r'data-copy="[^"]*(/reset/[^"]+)"')
ALI, SITI, BOSS = "ali@example.org", "siti@example.org", "boss@example.org"


def _stranger(app_state: AppState) -> TestClient:
    return TestClient(create_app(app_state), follow_redirects=False)


def _choose(c: TestClient, url: str, password: str = NEW_PASSWORD) -> Any:
    token = FORM_CSRF_RE.search(c.get("/login").text)
    assert token is not None
    return c.post(url, data={"password": password, "csrf_token": token[1]})


def _ask(c: TestClient, email: str) -> Any:
    token = FORM_CSRF_RE.search(c.get("/login").text)
    assert token is not None
    return c.post("/forgot", data={"email": email, "csrf_token": token[1]})


def _link(sf: sessionmaker[Session], state: AppState, email: str, *, seconds: int = 60) -> str:
    with session_scope(sf) as s:
        user = s.scalars(select(User).where(User.email == email)).one()
        return "/reset/" + resets.token(state.settings, user, int(time.time()) + seconds)


def test_link_from_an_admin(session_factory: sessionmaker[Session], app_state: AppState) -> None:
    ali = _user(session_factory, ALI, Role.VIEWER)
    _user(session_factory, BOSS, Role.ADMIN)
    old, csrf = _browser(app_state, ALI)
    assert old.post(f"/users/{ali}/reset", data={"csrf_token": csrf}).status_code == 403
    boss, csrf = _browser(app_state, BOSS)
    r = boss.post(f"/users/{ali}/reset", data={"csrf_token": csrf})
    assert r.headers["cache-control"] == "no-store"
    found = LINK_RE.search(r.text)
    assert found is not None
    url = html.unescape(found[1])

    new = _stranger(app_state)
    page = new.get(url)
    assert ALI in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    assert new.post(url, data={"password": NEW_PASSWORD}).status_code == 403  # no CSRF token
    assert _choose(new, url, "short").status_code == 422
    assert _signed_in(old)  # nothing changed yet
    assert _choose(new, url).status_code == 303
    assert _signed_in(new)
    assert not _signed_in(old)
    assert _signed_in(boss)
    again = _stranger(app_state)
    assert again.get(url).status_code == 404  # once
    assert _choose(again, url, "yet another one 3").status_code == 404
    with session_scope(session_factory) as s:
        assert users.authenticate(s, ALI, NEW_PASSWORD) is not None
        assert users.authenticate(s, ALI, PASSWORD) is None
        actions = {a.action: a.actor for a in s.scalars(select(AuditLog))}
        assert actions["user.password"] == "reset-link"
        assert actions["user.reset_link"].startswith("user:")
        for row in s.scalars(select(AuditLog)):
            assert "/reset/" not in str(row.after)


def test_links_that_do_not_work(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    ali = _user(session_factory, ALI, Role.VIEWER)
    _user(session_factory, SITI, Role.VIEWER)
    boss_id = _user(session_factory, BOSS, Role.ADMIN)
    c = _stranger(app_state)
    good, siti = _link(session_factory, app_state, ALI), _link(session_factory, app_state, SITI)
    uid, expires, signature = good.removeprefix("/reset/").split(".")
    bad = [
        _link(session_factory, app_state, ALI, seconds=-1),
        f"/reset/{uid}.{int(expires) + 9999}.{signature}",  # a longer life
        f"/reset/{siti.removeprefix('/reset/').split('.')[0]}.{expires}.{signature}",
        f"/reset/{uid}.{expires}.é",
        f"/reset/{uid}.²³.{signature}",
        f"/reset/{uid}.{'9' * 400}.{signature}",
        f"/reset/{uid}.{expires}",
        "/reset/x",
    ]
    for url in bad:
        assert c.get(url).status_code == 404, url
    assert c.get(good).status_code == 200
    with session_scope(session_factory) as s:
        user, boss = s.get(User, ali), s.get(User, boss_id)
        assert user is not None
        assert boss is not None
        users.end_sessions(s, user, actor="t")  # an admin cancels it
    assert c.get(good).status_code == 404
    fresh = _link(session_factory, app_state, ALI)
    assert c.get(fresh).status_code == 200
    with session_scope(session_factory) as s:
        user, boss = s.get(User, ali), s.get(User, boss_id)
        assert user is not None
        assert boss is not None
        users.set_active(s, user, False, actor="t", by=boss)
    assert c.get(_link(session_factory, app_state, ALI)).status_code == 404
    admin, csrf = _browser(app_state, BOSS)
    r = admin.post(f"/users/{ali}/reset", data={"csrf_token": csrf})
    assert r.headers["location"] == "/users"


def test_link_by_email(
    session_factory: sessionmaker[Session], app_state: AppState, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(mail, "send", lambda _settings, *a: sent.append(a))
    _user(session_factory, ALI, Role.VIEWER)
    c = _stranger(app_state)

    def jobs() -> int:
        with session_scope(session_factory) as s:
            return s.scalar(select(func.count()).where(Job.kind == resets.KIND)) or 0

    app_state.settings.mail.host = "smtp.example.org"  # but no link_base: a made-up Host
    assert "Ask an admin" in c.get("/forgot").text  # header could otherwise choose the address
    assert _ask(c, ALI).headers["location"] == "/forgot"
    assert jobs() == 0

    app_state.settings.mail.link_base = "https://photos.example.org/"
    assert 'name="email"' in c.get("/forgot").text
    known, unknown = _ask(c, f" {ALI.upper()} "), _ask(c, "nobody@example.org")
    strip = FORM_CSRF_RE.pattern
    assert known.status_code == unknown.status_code == 200
    assert re.sub(strip, "", known.text) == re.sub(strip, "", unknown.text)
    _ask(c, "not an address")
    assert jobs() == 2
    with session_scope(session_factory) as s:
        assert all("/reset/" not in str(j.payload) for j in s.scalars(select(Job)))
    w = Worker(session_factory, app_state.settings, queues=["io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    assert [m[0] for m in sent] == [[ALI]]
    url = re.search(r"https://photos\.example\.org(/reset/\S+)", sent[0][2])
    assert url is not None
    assert _choose(c, url[1]).status_code == 303


def test_requests_are_limited(
    session_factory: sessionmaker[Session], app_state: AppState, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = app_state.settings
    settings.mail.host, settings.mail.link_base = "smtp.example.org", "https://p.example.org"
    monkeypatch.setattr(resets, "WAIT_MINUTES", 10_000_000)  # no new slot during the test
    with session_scope(session_factory) as s:
        for n in range(resets.HOURLY + 5):
            resets.request(s, settings, f"u{n % 62}@example.org", subject="s", body="b")
            resets.request(s, settings, "u0@example.org", subject="s", body="b")
            s.flush()
        n_jobs = s.scalar(select(func.count()).where(Job.kind == resets.KIND))
        assert n_jobs == resets.HOURLY
