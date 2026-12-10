"""MCP server: the same services, over HTTP at /mcp with a bearer key."""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Album, Role, Tag, User
from pixelarchive.jobs import Worker
from pixelarchive.services import api_keys, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

pytest.importorskip("mcp")

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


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
    w = Worker(session_factory, settings, queues=["cpu", "io", "gpu"], worker_id="t")
    try:
        w.run_until_idle()
    finally:
        w.close()
    return {k: v for k, v in ids.items() if v}


def _key(sf: sessionmaker[Session], role: Role, scopes: list[str]) -> str:
    with session_scope(sf) as s:
        u = users.create_user(
            s,
            f"{role.value}-{uuid.uuid4().hex[:6]}@example.org",
            "mcp tester pw",
            name="M",
            role=role,
            actor="t",
        )
        _, secret = api_keys.create_key(s, u, "mcp", scopes, actor="t")
    return secret


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


class Mcp:
    def __init__(self, client: TestClient, secret: str | None) -> None:
        self.client = client
        self.headers = dict(HEADERS)
        if secret:
            self.headers["Authorization"] = f"Bearer {secret}"
        self.n = 0

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.n += 1
        r = self.client.post(
            "/mcp",
            headers=self.headers,
            json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert "error" not in body, body
        return body["result"]

    def call(self, tool: str, **args: Any) -> tuple[bool, Any]:
        res = self.rpc("tools/call", {"name": tool, "arguments": args})
        text = res["content"][0]["text"] if res.get("content") else ""
        data = res.get("structuredContent")
        if data is None and not res.get("isError"):
            data = json.loads(text)
        return bool(res.get("isError")), data if data is not None else text


def _init(m: Mcp) -> None:
    m.rpc(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    )


def test_mcp_needs_a_key(client: TestClient) -> None:
    r = client.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    bad = dict(HEADERS, Authorization="Bearer pa_wrong")
    assert client.post("/mcp", headers=bad, json={}).status_code == 401


def test_mcp_tools(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    m = Mcp(client, _key(session_factory, Role.CONTRIBUTOR, ["write"]))
    _init(m)
    names = {t["name"] for t in m.rpc("tools/list")["tools"]}
    assert names >= {
        "search_assets",
        "get_asset",
        "similar_assets",
        "list_albums",
        "add_tags",
        "create_album",
    }

    err, found = m.call("search_assets", query="red")
    assert not err
    assert found["hits"]
    assert found["hits"][0]["why"]
    red = str(lib["red"])
    err, detail = m.call("get_asset", asset_id=red, lang="ms")
    assert not err
    assert detail["filename"] == "red.png"
    assert detail["tags"]
    err, sim = m.call("similar_assets", asset_id=red)
    assert not err
    assert [h["id"] for h in sim["hits"]] == [str(lib["red2"])]
    err, _ = m.call("get_asset", asset_id="not-an-id")
    assert err

    err, added = m.call("add_tags", asset_id=red, tags=["Pantai", "pantai", "laut"])
    assert not err
    assert added["added"] == ["Pantai", "laut"]
    err, album = m.call("create_album", name="Dari Claude", asset_ids=[red])
    assert not err
    assert album["photos"] == 1
    err, _albums = m.call("list_albums")
    assert not err
    err, export = m.call("start_export", name="Untuk Claude", album_id=album["album_id"])
    assert not err
    assert export["photos"] == 1
    assert export["status_url"].endswith(export["export_id"])
    with session_scope(session_factory) as s:
        tags = set(s.scalars(select(Tag.name).where(Tag.source == "human")))
        assert {"pantai", "laut"} <= tags
        assert s.scalar(select(Album).where(Album.name == "Dari Claude")) is not None


def test_mcp_read_key_cannot_write(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    m = Mcp(client, _key(session_factory, Role.ADMIN, ["read"]))
    _init(m)
    err, msg = m.call("add_tags", asset_id=str(lib["red"]), tags=["x"])
    assert err
    assert "write" in str(msg)
    with session_scope(session_factory) as s:
        assert s.scalar(select(Tag).where(Tag.name == "x")) is None
        assert s.scalar(select(User).where(User.role == "admin")) is not None
