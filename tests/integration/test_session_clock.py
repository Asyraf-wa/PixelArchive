"""A server clock that is set back does not sign people out."""

import time

import pytest
from fastapi.testclient import TestClient
from itsdangerous import BadSignature, SignatureExpired
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import SESSION_DAYS, create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.models import Role
from pixelarchive.web.sessions import CLOCK_SLACK, PatientSigner
from tests.integration.test_account_security import FORM_CSRF_RE, PASSWORD
from tests.integration.test_account_security import _user as make_user


@pytest.fixture
def shift(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    start, moved = int(time.time()), [0]
    monkeypatch.setattr(PatientSigner, "get_timestamp", lambda self: start + moved[0])
    return moved


def test_signed_in_after_the_clock_moves(
    session_factory: sessionmaker[Session], app_state: AppState, shift: list[int]
) -> None:
    make_user(session_factory, "ali@example.org", Role.VIEWER)
    c = TestClient(create_app(app_state), follow_redirects=False)
    token = FORM_CSRF_RE.search(c.get("/login").text)
    assert token is not None
    form = {"email": "ali@example.org", "password": PASSWORD, "csrf_token": token[1]}
    assert c.post("/login", data=form).status_code == 303
    for seconds in (-1, -5, -60, 0):
        shift[0] = seconds
        assert c.get("/account").status_code == 200
    shift[0] = SESSION_DAYS * 86400 + 1  # sessions still end
    assert c.get("/account").status_code == 303


def test_what_is_still_refused(shift: list[int]) -> None:
    signer = PatientSigner("a")
    signed = signer.sign(b"x")
    shift[0] = -CLOCK_SLACK
    assert signer.unsign(signed, max_age=10) == b"x"
    assert signer.unsign(signed, max_age=10, return_timestamp=True)[0] == b"x"
    with pytest.raises(BadSignature):
        PatientSigner("b").unsign(signed, max_age=10)
    shift[0] = -CLOCK_SLACK - 1
    with pytest.raises(SignatureExpired):
        signer.unsign(signed, max_age=10)
    shift[0] = 11
    with pytest.raises(SignatureExpired):
        signer.unsign(signed, max_age=10)
