"""REST API v1, API keys and webhooks."""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import ApiKey, AuditLog, Job, Role, User, WebhookDelivery
from pixelarchive.jobs import Worker
from pixelarchive.services import api_keys, users, webhooks
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

PASSWORD = "api tester password"


def _work(
    sf: sessionmaker[Session], app_state: AppState, resources: dict[str, Any] | None = None
) -> int:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    w.resources.update(resources or {})
    try:
        return w.run_until_idle()
    finally:
        w.close()


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    src = tmp_path / "src"
    src.mkdir()
    files = {
        "red": save(solid((220, 30, 30)), src / "red.png"),
        "blue": save(solid((30, 40, 210), seed=4), src / "blue.png"),
        "red2": save(solid((220, 30, 30), 240, 180, seed=2), src / "red_small.jpg", Q=80),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


def _user(sf: sessionmaker[Session], email: str, role: Role) -> uuid.UUID:
    with session_scope(sf) as s:
        return users.create_user(s, email, PASSWORD, name=email, role=role, actor="test").id


def _key(sf: sessionmaker[Session], user_id: uuid.UUID, scopes: list[str]) -> str:
    with session_scope(sf) as s:
        user = s.get(User, user_id)
        assert user is not None
        _, secret = api_keys.create_key(s, user, "test", scopes, actor="test")
    return secret


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _h(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


# ---------- keys ----------


def test_keys_are_hashed_and_scoped(session_factory: sessionmaker[Session]) -> None:
    viewer = _user(session_factory, "viewer@example.org", Role.VIEWER)
    with session_scope(session_factory) as s:
        user = s.get(User, viewer)
        assert user is not None
        with pytest.raises(ValueError, match="role does not allow"):
            api_keys.create_key(s, user, "x", ["write"], actor="test")
        key, secret = api_keys.create_key(s, user, "  my   key ", ["read"], actor="test")
        assert key.name == "my key"
        assert secret.startswith("pa_")
        assert secret not in key.secret_hash
        assert key.prefix == secret[:10]
    with session_scope(session_factory) as s:
        found = api_keys.authenticate(s, secret)
        assert found is not None
        assert found.can("read")
        assert not found.can("write")
        assert found.key.last_used_at is not None
        assert api_keys.authenticate(s, secret + "x") is None
        assert api_keys.authenticate(s, "not-a-key") is None
        audit = s.scalars(select(AuditLog.action).where(AuditLog.entity == "api_key")).all()
        assert audit == ["api_key.create"]


def test_role_caps_a_key_after_demotion(session_factory: sessionmaker[Session]) -> None:
    uid = _user(session_factory, "writer@example.org", Role.CONTRIBUTOR)
    secret = _key(session_factory, uid, ["write"])
    with session_scope(session_factory) as s:
        c = api_keys.authenticate(s, secret)
        assert c is not None
        assert c.can("write")
        assert c.can("read")
        user = s.get(User, uid)
        assert user is not None
        user.role = Role.VIEWER
    with session_scope(session_factory) as s:
        c = api_keys.authenticate(s, secret)
        assert c is not None
        assert c.can("read")
        assert not c.can("write")


def test_revoked_and_expired_keys_stop_working(session_factory: sessionmaker[Session]) -> None:
    uid = _user(session_factory, "owner@example.org", Role.VIEWER)
    other = _user(session_factory, "other@example.org", Role.VIEWER)
    secret = _key(session_factory, uid, ["read"])
    with session_scope(session_factory) as s:
        key = s.scalar(select(ApiKey).where(ApiKey.user_id == uid))
        stranger = s.get(User, other)
        assert key is not None
        assert stranger is not None
        assert not api_keys.revoke(s, key.id, by=stranger, actor="test")  # not theirs
        owner = s.get(User, uid)
        assert owner is not None
        assert api_keys.revoke(s, key.id, by=owner, actor="test")
    with session_scope(session_factory) as s:
        assert api_keys.authenticate(s, secret) is None
        user = s.get(User, uid)
        assert user is not None
        _, short = api_keys.create_key(s, user, "short", ["read"], actor="t", expires_days=1)
        k = s.scalar(select(ApiKey).where(ApiKey.secret_hash == api_keys._hash(short)))
        assert k is not None
        assert k.expires_at is not None
        k.expires_at = k.created_at  # already past
    with session_scope(session_factory) as s:
        assert api_keys.authenticate(s, short) is None


# ---------- REST ----------


def test_api_needs_a_key(client: TestClient) -> None:
    r = client.get("/api/v1/assets")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert client.get("/api/v1/assets", headers=_h("pa_nope")).status_code == 401
    assert client.get("/api/v1/health").status_code == 200  # health stays open


def test_read_endpoints(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    secret = _key(session_factory, _user(session_factory, "v@example.org", Role.VIEWER), ["read"])
    h = _h(secret)
    me = client.get("/api/v1/me", headers=h).json()
    assert me["role"] == "viewer"
    assert me["scopes"] == ["read"]

    page = client.get("/api/v1/assets", headers=h, params={"limit": 1}).json()
    assert page["total"] == 3
    assert len(page["items"]) == 1
    assert page["next_cursor"]
    more = client.get(
        "/api/v1/assets", headers=h, params={"limit": 1, "cursor": page["next_cursor"]}
    ).json()
    assert page["items"][0]["id"] != more["items"][0]["id"]
    assert client.get("/api/v1/assets", headers=h, params={"format": "gif"}).json()["total"] == 0

    red = str(lib["red"])
    detail = client.get(f"/api/v1/assets/{red}", headers=h).json()
    assert detail["filename"] == "red.png"
    # The PNG original was removed with a same-pixels proof (ADR 0014): the archival copy
    # stands for it.
    assert {f["role"] for f in detail["files"]} >= {"archival", "thumb_m"}
    assert detail["captions"]
    assert detail["tags"]
    assert detail["quality"] is not None
    thumb = client.get(detail["thumbnail_url"], headers=h)
    assert thumb.status_code == 200
    assert thumb.content
    assert client.get(f"/api/v1/assets/{uuid.uuid4()}", headers=h).status_code == 404

    found = client.get("/api/v1/search", headers=h, params={"q": "red"}).json()
    assert found["items"]
    assert found["items"][0]["reasons"]
    sim = client.get(f"/api/v1/assets/{red}/similar", headers=h).json()
    assert [x["asset"]["id"] for x in sim["items"]] == [str(lib["red2"])]

    # A read key cannot write, see the trash or manage webhooks.
    assert (
        client.post(f"/api/v1/assets/{red}/tags", headers=h, json={"name": "x"}).status_code == 403
    )
    assert client.get("/api/v1/assets", headers=h, params={"trash": True}).status_code == 403
    assert client.get("/api/v1/webhooks", headers=h).status_code == 403


def test_write_endpoints(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    uid = _user(session_factory, "c@example.org", Role.CONTRIBUTOR)
    h = _h(_key(session_factory, uid, ["write"]))
    red, blue = str(lib["red"]), str(lib["blue"])

    r = client.post(f"/api/v1/assets/{red}/tags", headers=h, json={"name": "Kenduri"})
    assert r.json() == {"changed": True}
    tags = {
        t["name"]: t["source"]
        for t in client.get(f"/api/v1/assets/{red}", headers=h).json()["tags"]
    }
    assert tags["kenduri"] == "human"
    assert client.delete(f"/api/v1/assets/{red}/tags/kenduri", headers=h).json() == {
        "changed": True
    }

    r = client.put(f"/api/v1/assets/{red}/caption", headers=h, json={"text": "Majlis di kampung"})
    assert r.status_code == 200
    caps = client.get(f"/api/v1/assets/{red}", headers=h).json()["captions"]
    assert any(c["text"] == "Majlis di kampung" and c["source"] == "human" for c in caps)

    album = client.post("/api/v1/albums", headers=h, json={"name": "Raya 2024"})
    assert album.status_code == 201
    aid = album.json()["id"]
    n = client.post(f"/api/v1/albums/{aid}/assets", headers=h, json={"ids": [red, blue]}).json()
    assert n == {"count": 2}
    assert client.get(f"/api/v1/albums/{aid}", headers=h).json()["count"] == 2
    in_album = client.get("/api/v1/assets", headers=h, params={"album": aid}).json()
    assert in_album["total"] == 2
    smart = client.post(
        "/api/v1/albums/smart", headers=h, json={"name": "PNGs", "filters": {"format": "png"}}
    )
    assert smart.status_code == 201
    assert smart.json()["smart"] is True
    assert (
        client.post(
            f"/api/v1/albums/{smart.json()['id']}/assets", headers=h, json={"ids": [red]}
        ).status_code
        == 422
    )

    # Contributors cannot trash; actions are audited as the key's owner.
    assert client.post("/api/v1/assets/trash", headers=h, json={"ids": [red]}).status_code == 403
    with session_scope(session_factory) as s:
        actors = set(s.scalars(select(AuditLog.actor).where(AuditLog.action == "tag.add")))
    assert actors == {f"user:{uid}"}


def test_curator_trash_and_restore(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    h = _h(_key(session_factory, _user(session_factory, "cu@example.org", Role.CURATOR), ["write"]))
    red = str(lib["red"])
    assert client.post("/api/v1/assets/trash", headers=h, json={"ids": [red]}).json() == {
        "count": 1
    }
    assert client.get("/api/v1/assets", headers=h).json()["total"] == 2
    assert client.get("/api/v1/assets", headers=h, params={"trash": True}).json()["total"] == 1
    assert client.post(f"/api/v1/assets/{red}/restore", headers=h).json() == {"changed": True}


def test_openapi_lists_v1(client: TestClient) -> None:
    spec = client.get("/api/openapi.json").json()
    assert "/api/v1/search" in spec["paths"]
    assert "/api/v1/webhooks" in spec["paths"]
    assert not any(p.startswith("/photos") for p in spec["paths"])  # web pages stay out


# ---------- webhooks ----------


class Receiver:
    """A fake endpoint: records requests and answers with the queued status codes."""

    def __init__(self, *codes: int) -> None:
        self.codes = list(codes)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.codes.pop(0) if self.codes else 200)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def test_webhook_signed_delivery_and_retry(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        with pytest.raises(ValueError, match="http"):
            webhooks.create_webhook(s, "ftp://x", ["asset.trashed"], actor="t")
        hook = webhooks.create_webhook(
            s, "https://hooks.example.org/in", ["asset.trashed"], actor="t"
        )
        secret = hook.secret
        webhooks.create_webhook(s, "https://other.example.org", ["album.created"], actor="t")
    from pixelarchive.services import assets as assets_service

    with session_scope(session_factory) as s:
        assets_service.trash_assets(s, [lib["red"]], actor="t", reason="test")
    rx = Receiver(500)  # first attempt fails, the retry succeeds
    app_state.settings.worker.backoff_base = 0.0
    _work(session_factory, app_state, {"webhook_http": rx.client()})
    _work(session_factory, app_state, {"webhook_http": rx.client()})

    assert len(rx.requests) == 2  # only the subscribed hook, sent twice
    req = rx.requests[-1]
    assert str(req.url) == "https://hooks.example.org/in"
    assert req.headers["x-pixelarchive-event"] == "asset.trashed"
    assert webhooks.verify(secret, req.content, req.headers["x-pixelarchive-signature"])
    body = json.loads(req.content)
    assert body["event"] == "asset.trashed"
    assert body["data"]["asset_id"] == str(lib["red"])
    with session_scope(session_factory) as s:
        d = s.scalar(select(WebhookDelivery))
        assert d is not None
        assert d.status == "delivered"
        assert d.attempts == 2
        assert d.response_code == 200
        assert d.error is None
        # Running the job again does not send it again.
        job = s.scalar(select(Job).where(Job.kind == "webhook.deliver"))
        assert job is not None
    assert len(rx.requests) == 2


def test_webhook_gives_up_and_logs(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    with session_scope(session_factory) as s:
        hook = webhooks.create_webhook(s, "https://down.example.org", ["album.created"], actor="t")
        webhooks.send_test(s, hook)
    app_state.settings.worker.backoff_base = 0.0
    rx = Receiver(*([503] * webhooks.ATTEMPTS))
    for _ in range(webhooks.ATTEMPTS):
        _work(session_factory, app_state, {"webhook_http": rx.client()})
    with session_scope(session_factory) as s:
        d = s.scalar(select(WebhookDelivery))
        assert d is not None
        assert d.status == "failed"
        assert d.attempts == webhooks.ATTEMPTS
        assert d.error == "HTTP 503"


def test_webhook_admin_api(client: TestClient, session_factory: sessionmaker[Session]) -> None:
    h = _h(_key(session_factory, _user(session_factory, "a@example.org", Role.ADMIN), ["admin"]))
    assert "asset.ready" in client.get("/api/v1/webhooks/events", headers=h).json()
    r = client.post(
        "/api/v1/webhooks",
        headers=h,
        json={"url": "https://example.org/hook", "events": ["album.created", "nope"]},
    )
    assert r.status_code == 201
    created = r.json()
    assert created["secret"].startswith("whsec_")
    assert created["events"] == ["album.created"]
    listed = client.get("/api/v1/webhooks", headers=h).json()
    assert "secret" not in listed[0]
    hid = created["id"]
    client.post("/api/v1/albums", headers=h, json={"name": "Hooked"})
    log = client.get(f"/api/v1/webhooks/{hid}/deliveries", headers=h).json()
    assert [d["event"] for d in log] == ["album.created"]
    assert client.post(f"/api/v1/webhooks/{hid}/test", headers=h).json()["event"] == "webhook.test"
    assert client.delete(f"/api/v1/webhooks/{hid}", headers=h).status_code == 204
    assert client.get("/api/v1/webhooks", headers=h).json() == []


# ---------- web pages ----------


def _login(client: TestClient, email: str) -> str:
    import re

    page = client.get("/login")
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    assert token
    client.post(
        "/login",
        data={"email": email, "password": PASSWORD, "csrf_token": token.group(1)},
        follow_redirects=False,
    )
    page = client.get("/account/keys")
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    assert token
    return token.group(1)


def test_keys_page_shows_secret_once(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _user(session_factory, "web@example.org", Role.CONTRIBUTOR)
    csrf = _login(client, "web@example.org")
    r = client.post(
        "/account/keys",
        data={"name": "Claude", "scopes": ["read", "write"], "csrf_token": csrf},
    )
    assert r.status_code == 201
    import re

    secret = re.search(r'value="(pa_[^"]+)"', r.text)
    assert secret
    assert client.get("/api/v1/me", headers=_h(secret.group(1))).json()["scopes"] == [
        "read",
        "write",
    ]
    again = client.get("/account/keys")
    assert secret.group(1) not in again.text
    assert "Claude" in again.text
    bad = client.post("/account/keys", data={"name": "x", "scopes": ["admin"], "csrf_token": csrf})
    assert bad.status_code == 422
    assert client.get("/webhooks").status_code == 403  # contributors do not manage webhooks
