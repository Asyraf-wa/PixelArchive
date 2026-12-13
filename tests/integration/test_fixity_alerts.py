"""Fixity alerts (ADR 0020): a stored file that goes missing or changes is alerted once (audit,
webhook, one email per sweep), listed for admins, and alerted again when it passes after a
restore from backup."""

import re
import smtplib
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from email.message import EmailMessage
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import AuditLog, File, FileRole, Job, Role, WebhookDelivery
from pixelarchive.jobs import Worker, enqueue
from pixelarchive.services import fixity, mail, users, webhooks
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import jpeg

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PW = "fixity tester pw"


class FakeSMTP:
    """Stands in for smtplib.SMTP: records what would have been sent."""

    sent: ClassVar[list[EmailMessage]] = []
    refuse_login: ClassVar[bool] = False

    def __init__(self, host: str, port: int, timeout: float = 0) -> None:
        self.host, self.port = host, port

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def starttls(self, context: object = None) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        if FakeSMTP.refuse_login:
            raise smtplib.SMTPAuthenticationError(535, b"no")

    def send_message(self, msg: EmailMessage) -> None:
        FakeSMTP.sent.append(msg)


@pytest.fixture(autouse=True)
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.sent = []
    FakeSMTP.refuse_login = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    return FakeSMTP


def _mail_on(settings: Settings, **extra: object) -> None:
    settings.mail.host = "smtp.example.org"
    for k, v in extra.items():
        setattr(settings.mail, k, v)


def _work(sf: sessionmaker[Session], settings: Settings) -> None:
    w = Worker(sf, settings, queues=["cpu", "io"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


@pytest.fixture
def photo(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> tuple[uuid.UUID, Path]:
    """One processed photo; returns its thumbnail's file id and path on disk."""
    settings = app_state.settings
    store = LocalStorage(settings.resolved_storage_path)
    asset_id = (
        Ingestor(session_factory, store, settings)
        .ingest_file(jpeg(tmp_path / "rekod.jpg"))
        .asset_id
    )
    _work(session_factory, settings)
    with session_scope(session_factory) as s:
        users.create_user(s, "admin@example.org", PW, name="A", role=Role.ADMIN, actor="t")
        users.create_user(s, "view@example.org", PW, name="V", role=Role.VIEWER, actor="t")
        webhooks.create_webhook(
            s, "https://hooks.example.org/x", ["fixity.failed", "fixity.recovered"], actor="t"
        )
        f = s.scalar(select(File).where(File.asset_id == asset_id, File.role == FileRole.THUMB_S))
        assert f is not None
        return f.id, store.local_path(f.storage_key)


def _events(s: Session) -> list[str]:
    return [
        d.event for d in s.scalars(select(WebhookDelivery).order_by(WebhookDelivery.created_at))
    ]


def test_alerted_once_then_again_when_restored(
    session_factory: sessionmaker[Session], app_state: AppState, photo: tuple[uuid.UUID, Path]
) -> None:
    settings, store = app_state.settings, app_state.storage
    file_id, path = photo
    good = path.read_bytes()
    path.write_bytes(b"corrupt")
    with session_scope(session_factory) as s:
        r = fixity.check_due(s, store, settings, check_all=True)
        assert [c.problem for c in r.newly_failed] == ["changed"]
        assert r.newly_failed[0].name == "rekod.jpg"
    with session_scope(session_factory) as s:  # still broken: no second alert
        r = fixity.check_due(s, store, settings, check_all=True)
        assert len(r.failed) == 1
        assert r.newly_failed == []
        assert _events(s) == ["fixity.failed"]
    # Now it is gone altogether: a different problem, alerted again.
    path.unlink()
    with session_scope(session_factory) as s:
        r = fixity.recheck(s, store)
        assert [c.problem for c in r.newly_failed] == ["missing"]
        f = s.get(File, file_id)
        assert f is not None
        assert f.fixity_problem == "missing"
        assert [x.id for x in fixity.failures(s)] == [file_id]
    # Restored from backup: passes, alerted as recovered, off the list.
    path.write_bytes(good)
    with session_scope(session_factory) as s:
        r = fixity.recheck(s, store, [file_id])
        assert [c.file_id for c in r.recovered] == [file_id]
        f = s.get(File, file_id)
        assert f is not None
        assert (f.fixity_failed_at, f.fixity_problem) == (None, None)
        assert fixity.failures(s) == []
        assert _events(s) == ["fixity.failed", "fixity.failed", "fixity.recovered"]
        actions = [a.action for a in s.scalars(select(AuditLog).where(AuditLog.entity == "file"))]
        assert actions.count("fixity.failed") == 2
        assert actions.count("fixity.recovered") == 1


def test_daily_sweep_sends_one_email(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    photo: tuple[uuid.UUID, Path],
    smtp: type[FakeSMTP],
) -> None:
    settings = app_state.settings
    _, path = photo
    path.write_bytes(b"corrupt")
    # Mail off: the sweep works, no email.
    with session_scope(session_factory) as s:
        s.execute(File.__table__.update().values(last_fixity_at=None))
        enqueue(s, "maintenance.fixity", {}, dedupe_key="sweep-1")
    _work(session_factory, settings)
    assert smtp.sent == []
    # Mail on, to every active admin by default.
    _mail_on(settings, link_base="https://photos.example.org/")
    path.write_bytes(b"corrupt again")  # still failing the same way: no new alert...
    with session_scope(session_factory) as s:
        s.execute(File.__table__.update().values(last_fixity_at=None))
        enqueue(s, "maintenance.fixity", {}, dedupe_key="sweep-2")
    _work(session_factory, settings)
    assert smtp.sent == []
    path.unlink()  # ...but now it is missing: one email naming it
    with session_scope(session_factory) as s:
        s.execute(File.__table__.update().values(last_fixity_at=None))
        enqueue(s, "maintenance.fixity", {}, dedupe_key="sweep-3")
    _work(session_factory, settings)
    assert len(smtp.sent) == 1
    msg = smtp.sent[0]
    assert msg["To"] == "admin@example.org"  # the viewer is not told
    assert "1 stored file(s) failed their checksum" in msg["Subject"]
    assert msg["Auto-Submitted"] == "auto-generated"
    body = msg.get_content()
    assert "rekod.jpg (thumb_s): missing" in body
    assert "https://photos.example.org/storage/fixity" in body


def test_mail_settings_and_refused_login(
    session_factory: sessionmaker[Session], app_state: AppState, smtp: type[FakeSMTP]
) -> None:
    settings = app_state.settings
    assert not mail.enabled(settings)
    with session_scope(session_factory) as s:
        assert not fixity.notify(s, settings, [], [], key="x")
    _mail_on(settings, to=["arkib@example.org", "arkib@example.org", " "])
    with session_scope(session_factory) as s:
        assert mail.recipients(s, settings) == ["arkib@example.org"]
        assert mail.queue_mail(s, ["arkib@example.org"], "Hi", "Body", dedupe_key="m1")
        assert not mail.queue_mail(s, [], "Hi", "Body")
    settings.mail.username, settings.mail.password = "u", "p"  # type: ignore[assignment]
    smtp.refuse_login = True
    _work(session_factory, settings)
    with session_scope(session_factory) as s:
        job = s.scalar(select(Job).where(Job.kind == "mail.send"))
        assert job is not None
        assert job.status == "failed"  # a refused login is not retried
        assert job.attempts == 1
    assert smtp.sent == []


# ---- web -----------------------------------------------------------------------------------


@pytest.fixture
def client(app_state: AppState) -> Iterator[Callable[[str], TestClient]]:
    """Signed-in clients, each on a fresh app (an app starts its MCP manager only once)."""
    with ExitStack() as stack:

        def make(email: str) -> TestClient:
            c = stack.enter_context(TestClient(create_app(app_state)))
            token = CSRF_RE.search(c.get("/login").text)
            assert token is not None
            c.post("/login", data={"email": email, "password": PW, "csrf_token": token[1]})
            return c

        yield make


def test_admins_see_and_recheck_failing_files(
    session_factory: sessionmaker[Session],
    app_state: AppState,
    photo: tuple[uuid.UUID, Path],
    client: Callable[[str], TestClient],
) -> None:
    file_id, path = photo
    good = path.read_bytes()
    admin = client("admin@example.org")
    assert "Every checked file is intact" in admin.get("/storage/fixity").text
    assert "fails its checksum" not in admin.get("/photos").text
    path.write_bytes(b"corrupt")
    with session_scope(session_factory) as s:
        fixity.check_due(s, app_state.storage, app_state.settings, check_all=True)

    photos = admin.get("/photos").text
    assert "1 stored file fails its checksum" in photos  # the banner on every page
    assert 'href="/storage/fixity"' in photos
    page = admin.get("/storage/fixity").text
    assert "rekod.jpg" in page
    assert "Bytes changed" in page
    assert "Email alerts are off" in page
    token = CSRF_RE.search(page)
    assert token is not None
    still = admin.post(
        "/storage/fixity/check", data={"csrf_token": token[1], "file_id": str(file_id)}
    )
    assert "still fails" in still.text
    path.write_bytes(good)
    fixed = admin.post("/storage/fixity/check", data={"csrf_token": token[1]})
    assert "matches its checksum again" in fixed.text
    assert "Every checked file is intact" in fixed.text
    assert "fails its checksum" not in admin.get("/photos").text

    viewer = client("view@example.org")
    assert viewer.get("/storage/fixity").status_code == 403
    path.write_bytes(b"corrupt")
    with session_scope(session_factory) as s:
        fixity.check_due(s, app_state.storage, app_state.settings, check_all=True)
    assert "stored file fails its checksum" not in viewer.get("/photos").text  # admins only
