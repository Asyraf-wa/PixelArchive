"""Ending sessions and invitations (ADR 0024)."""

import html
import re
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import AuditLog, Invite, Job, Role, User
from pixelarchive.jobs import Worker
from pixelarchive.services import api_keys, invites, mail, users
from pixelarchive.timeutil import utcnow

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
FORM_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
LINK_RE = re.compile(r'data-copy="([^"]+/invite/[^"]+)"')
PASSWORD = "account tester 1"
NEW_PASSWORD = "a different one 2"


def _user(sf: sessionmaker[Session], email: str, role: Role) -> uuid.UUID:
    with session_scope(sf) as s:
        return users.create_user(s, email, PASSWORD, name=email[:3], role=role, actor="t").id


def _browser(app_state: AppState, email: str, password: str = PASSWORD) -> tuple[TestClient, str]:
    """One signed-in browser and its CSRF token."""
    c = TestClient(create_app(app_state), follow_redirects=False)
    token = FORM_CSRF_RE.search(c.get("/login").text)
    assert token is not None
    form = {"email": email, "password": password, "csrf_token": token[1]}
    assert c.post("/login", data=form).status_code == 303
    return c, _csrf(c)


def _csrf(c: TestClient) -> str:
    token = CSRF_RE.search(c.get("/account").text)
    assert token is not None
    return token[1]


def _signed_in(c: TestClient) -> bool:
    return c.get("/account").status_code == 200


def test_password_change_ends_the_other_sessions(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    uid = _user(session_factory, "ali@example.org", Role.VIEWER)
    _user(session_factory, "siti@example.org", Role.VIEWER)
    here, csrf = _browser(app_state, "ali@example.org")
    phone, _ = _browser(app_state, "ali@example.org")
    other, _ = _browser(app_state, "siti@example.org")
    with session_scope(session_factory) as s:
        ali = s.get(User, uid)
        assert ali is not None
        _key, secret = api_keys.create_key(s, ali, "k", ["read"], actor="t")

    form = {"current": "wrong", "new": NEW_PASSWORD, "confirm": NEW_PASSWORD, "csrf_token": csrf}
    assert here.post("/account/password", data=form).status_code == 422
    assert _signed_in(phone)  # nothing changed
    assert here.post("/account/password", data={**form, "current": PASSWORD}).status_code == 303
    assert _signed_in(here)
    assert not _signed_in(phone)
    assert _signed_in(other)
    headers = {"Authorization": f"Bearer {secret}"}
    assert phone.get("/api/v1/me", headers=headers).status_code == 200  # keys are separate

    again, _ = _browser(app_state, "ali@example.org", NEW_PASSWORD)
    with session_scope(session_factory) as s:  # a reset from the command line
        users.set_password(s, "ali@example.org", PASSWORD, actor="cli")
    assert not _signed_in(again)
    assert not _signed_in(here)


def test_sign_out_other_devices(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    ali = _user(session_factory, "ali@example.org", Role.CURATOR)
    _user(session_factory, "boss@example.org", Role.ADMIN)
    here, csrf = _browser(app_state, "ali@example.org")
    phone, _ = _browser(app_state, "ali@example.org")
    assert here.post("/account/sessions", data={"csrf_token": "x"}).status_code == 403
    assert here.post("/account/sessions", data={"csrf_token": csrf}).status_code == 303
    assert _signed_in(here)
    assert not _signed_in(phone)

    boss, boss_csrf = _browser(app_state, "boss@example.org")
    url = f"/users/{ali}/sessions"
    assert here.post(url, data={"csrf_token": _csrf(here)}).status_code == 403  # admins only
    assert boss.post(url, data={"csrf_token": boss_csrf}).status_code == 303
    assert not _signed_in(here)
    assert _signed_in(boss)
    missing = f"/users/{uuid.uuid4()}/sessions"
    assert boss.post(missing, data={"csrf_token": boss_csrf}).status_code == 404
    with session_scope(session_factory) as s:
        n = s.scalar(select(func.count()).where(AuditLog.action == "user.sessions"))
        assert n == 2


def test_old_session_stays_ended_after_reactivation(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    ali = _user(session_factory, "ali@example.org", Role.VIEWER)
    boss = _user(session_factory, "boss@example.org", Role.ADMIN)
    phone, _ = _browser(app_state, "ali@example.org")
    for active in (False, True):
        with session_scope(session_factory) as s:
            target, by = s.get(User, ali), s.get(User, boss)
            assert target is not None
            assert by is not None
            users.set_active(s, target, active, actor="t", by=by)
        assert not _signed_in(phone)


def test_invite_from_link_to_account(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    _user(session_factory, "boss@example.org", Role.ADMIN)
    boss, csrf = _browser(app_state, "boss@example.org")
    form = {"email": "Baru@Example.org ", "name": "Baru", "role": "curator", "csrf_token": csrf}
    assert boss.post("/users/invites", data=form).status_code == 303
    page = boss.get("/users").text
    found = LINK_RE.search(page)
    assert found is not None
    path = "/invite/" + html.unescape(found[1]).rsplit("/invite/", 1)[1]
    with session_scope(session_factory) as s:
        invite = s.scalars(select(Invite)).one()
        assert path.rsplit(".", 1)[1] not in (invite.nonce, invite.email)  # not in the database
        assert s.scalar(select(func.count()).select_from(Job)) == 0  # no email without a server

    guest = TestClient(create_app(app_state), follow_redirects=False)
    r = guest.get(path)
    assert r.status_code == 200
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "baru@example.org" in r.text
    token = FORM_CSRF_RE.search(r.text)
    assert token is not None
    accept = {"name": "Baru Sekali", "password": "short", "csrf_token": token[1]}
    short = guest.post(path, data=accept)
    assert short.status_code == 422
    assert "at least 10 characters" in short.text
    # The role and address are the admin's choice, whatever the form says.
    accept |= {"password": NEW_PASSWORD, "role": "admin", "email": "x@example.org"}
    assert guest.post(path, data=accept).headers["location"] == "/photos"
    assert _signed_in(guest)
    with session_scope(session_factory) as s:
        new = s.scalar(select(User).where(User.email == "baru@example.org"))
        assert new is not None
        assert (new.role, new.display_name) == (Role.CURATOR, "Baru Sekali")
        assert s.scalar(select(func.count()).select_from(Invite)) == 0
        actions = set(s.scalars(select(AuditLog.action)))
        assert {"invite.create", "user.create"} <= actions
    assert guest.get(path).status_code == 404  # works once


def test_links_that_do_not_work(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    settings = app_state.settings
    boss_id = _user(session_factory, "boss@example.org", Role.ADMIN)
    second_id = _user(session_factory, "second@example.org", Role.ADMIN)
    with session_scope(session_factory) as s:
        boss = s.get(User, boss_id)
        assert boss is not None
        with pytest.raises(ValueError, match="already registered"):
            invites.create(s, "second@example.org", name="", role=Role.VIEWER, by=boss)
        with pytest.raises(ValueError, match="valid email"):
            invites.create(s, "a b@example.org", name="", role=Role.VIEWER, by=boss)
        first = invites.create(s, "a@example.org", name="", role=Role.VIEWER, by=boss)
        old = invites.token(settings, first)
        assert invites.by_token(s, settings, old) is first
        for bad in ("", "x", old[:-1], old + "0", f"{uuid.uuid4().hex}.{'0' * 64}", old + "é"):
            assert invites.by_token(s, settings, bad) is None
        # Inviting again replaces the first link.
        invite = invites.create(s, "a@example.org", name="", role=Role.VIEWER, by=boss)
        assert invites.by_token(s, settings, old) is None
        link = invites.token(settings, invite)
        invite.expires_at = utcnow() - timedelta(seconds=1)
        assert invites.by_token(s, settings, link) is None
        invite.expires_at = utcnow() + timedelta(days=1)
        # An admin who was removed cannot come back through their own invitation.
        second = s.get(User, second_id)
        assert second is not None
        users.set_role(s, boss, Role.VIEWER, actor="t")
        assert invites.by_token(s, settings, link) is None
        users.set_role(s, boss, Role.ADMIN, actor="t")
        assert invites.by_token(s, settings, link) is invite
        users.set_active(s, boss, False, actor="t", by=second)
        assert invites.by_token(s, settings, link) is None


def test_admin_only_and_withdraw(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    _user(session_factory, "boss@example.org", Role.ADMIN)
    _user(session_factory, "cur@example.org", Role.CURATOR)
    cur, csrf = _browser(app_state, "cur@example.org")
    form = {"email": "a@example.org", "role": "admin", "csrf_token": csrf}
    assert cur.post("/users/invites", data=form).status_code == 403
    boss, csrf = _browser(app_state, "boss@example.org")
    form["csrf_token"] = csrf
    assert boss.post("/users/invites", data={**form, "role": "god"}).status_code == 422
    assert boss.post("/users/invites", data=form).status_code == 303
    with session_scope(session_factory) as s:
        invite_id = s.scalars(select(Invite)).one().id
    url = f"/users/invites/{invite_id}/withdraw"
    assert cur.post(url, data={"csrf_token": _csrf(cur)}).status_code == 403
    for _ in range(2):  # a second click does no harm
        assert boss.post(url, data={"csrf_token": csrf}).status_code == 303
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Invite)) == 0


def test_invite_email(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(mail, "send", lambda _settings, *a: sent.append(a))
    app_state.settings.mail.host = "smtp.example.org"
    app_state.settings.mail.link_base = "https://photos.example.org/"
    _user(session_factory, "boss@example.org", Role.ADMIN)
    boss, csrf = _browser(app_state, "boss@example.org")
    for email in ("a@example.org", "b@example.org"):
        form = {"email": email, "role": "viewer", "csrf_token": csrf}
        assert boss.post("/users/invites", data=form).status_code == 303
    with session_scope(session_factory) as s:
        by_email = {i.email: i for i in s.scalars(select(Invite))}
        url = invites.link(app_state.settings, by_email["a@example.org"], "http://ignored")
        for job in s.scalars(select(Job).where(Job.kind == "invite.mail")):
            assert "/invite/" not in str(job.payload)  # no working link in the queue
        invites.withdraw(s, by_email["b@example.org"], actor="t")
    w = Worker(session_factory, app_state.settings, queues=["io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    assert [m[0] for m in sent] == [["a@example.org"]]  # the withdrawn one is not sent
    assert url.startswith("https://photos.example.org/invite/")
    assert url in sent[0][2]
