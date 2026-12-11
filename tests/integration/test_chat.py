"""Chat with the archive: the model only picks words and filters; the search runs here."""

import json
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.config import ChatSettings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Role
from pixelarchive.jobs import Worker
from pixelarchive.services import api_keys, chat, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
TODAY = date(2026, 12, 11)


class FakeModel:
    """An OpenAI-compatible endpoint that answers with fixed tool arguments."""

    def __init__(self, args: dict[str, Any] | None = None, status: int = 200) -> None:
        self.args = args or {}
        self.status = status
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        self.headers.append(request.headers)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
        call = {"function": {"name": "search_photos", "arguments": json.dumps(self.args)}}
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [call]}}]})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    app_state.settings.chat = ChatSettings(enabled=True, api_key=SecretStr("sk-test"))
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {
        "red": ingestor.ingest_file(save(solid((220, 30, 30)), tmp_path / "one.png")).asset_id,
        "blue": ingestor.ingest_file(save(solid((30, 40, 210), 4), tmp_path / "two.png")).asset_id,
    }
    w = Worker(session_factory, settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()
    return {k: v for k, v in ids.items() if v}


Ask = Callable[..., chat.Answer]


@pytest.fixture
def ask(session_factory: sessionmaker[Session], app_state: AppState) -> Ask:
    def run(model: FakeModel, question: str, history: list[chat.Turn] | None = None) -> chat.Answer:
        with session_scope(session_factory) as s:
            a = chat.answer(
                s, app_state.settings, question, history, client=model.client(), today=TODAY
            )
            a.assets = list(a.assets)
            return a

    return run


def test_words_are_searched_here(ask: Ask, lib: dict[str, uuid.UUID]) -> None:
    model = FakeModel({"query": "red", "explanation": "Gambar merah"})
    a = ask(model, "tunjuk gambar merah")
    assert [x.id for x in a.assets][:1] == [lib["red"]]
    assert a.interpretation.explanation == "Gambar merah"
    assert a.interpretation.link == "/search?q=red"
    sent = model.requests[0]
    assert sent["model"] == "deepseek-chat"
    assert sent["tools"][0]["function"]["name"] == "search_photos"
    assert "2026-12-11" in sent["messages"][0]["content"]
    assert sent["messages"][-1] == {"role": "user", "content": "tunjuk gambar merah"}
    assert model.headers[0]["authorization"] == "Bearer sk-test"
    # Nothing about the library goes to the model: only the question.
    body = json.dumps(sent)
    assert "one.png" not in body
    assert str(lib["red"]) not in body


def test_unknown_place_becomes_words_and_filters_apply(ask: Ask, lib: dict[str, uuid.UUID]) -> None:
    model = FakeModel(
        {"query": "", "explanation": "x", "city": "Atlantis", "orientation": "landscape"}
    )
    a = ask(model, "gambar di Atlantis")
    it = a.interpretation
    assert it.unmatched == ["Atlantis"]
    assert it.query == "Atlantis"
    assert it.filters.orientation == "landscape"
    assert a.assets == []


def test_filters_only_list_the_library(ask: Ask, lib: dict[str, uuid.UUID]) -> None:
    a = ask(FakeModel({"query": "", "explanation": "x", "has_text": False}), "tanpa teks")
    assert {x.id for x in a.assets} == set(lib.values())
    assert a.total == 2
    assert a.interpretation.link == "/photos?text=0"
    nothing = ask(FakeModel({"query": "", "explanation": "?"}), "hmm")
    assert nothing.assets == []


def test_follow_up_sends_the_earlier_search(ask: Ask, lib: dict[str, uuid.UUID]) -> None:
    model = FakeModel({"query": "red", "explanation": "x", "year": 2025})
    ask(model, "yang tahun lepas pula", [chat.Turn("gambar merah", {"query": "red"})])
    messages = model.requests[0]["messages"]
    assert messages[1] == {"role": "user", "content": "gambar merah"}
    assert messages[2]["role"] == "assistant"
    assert '"query": "red"' in messages[2]["content"]


@pytest.mark.parametrize(("status", "words"), [(401, "API key"), (402, "credit"), (500, "error")])
def test_model_errors_are_explained(
    ask: Ask, lib: dict[str, uuid.UUID], status: int, words: str
) -> None:
    with pytest.raises(chat.ChatError, match=words):
        ask(FakeModel(status=status), "apa-apa")


def test_unreachable_model(ask: Ask, lib: dict[str, uuid.UUID]) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    model = FakeModel()
    model.client = lambda: httpx.Client(transport=httpx.MockTransport(down))  # type: ignore[method-assign]
    with pytest.raises(chat.ChatError, match="cannot be reached"):
        ask(model, "apa-apa")


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def test_web_and_api(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = FakeModel({"query": "red", "explanation": "Gambar berwarna merah"})
    monkeypatch.setattr(chat, "make_client", lambda settings: model.client())
    with session_scope(session_factory) as s:
        u = users.create_user(
            s, "c@example.org", "chat tester pw", name="C", role=Role.VIEWER, actor="t"
        )
        _, secret = api_keys.create_key(s, u, "k", ["read"], actor="t")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": "c@example.org", "password": "chat tester pw", "csrf_token": token},
        follow_redirects=False,
    )
    page = client.get("/chat").text
    token = CSRF_RE.search(page).group(1)  # type: ignore[union-attr]  # new after login
    assert 'href="/chat"' in page  # in the menu
    assert "api.deepseek.com" in page  # says where questions go
    r = client.post(
        "/chat", data={"question": "gambar merah", "history": "[]", "csrf_token": token}
    )
    assert r.status_code == 200
    assert "Gambar berwarna merah" in r.text
    assert f"/photos/{lib['red']}" in r.text
    assert "&#34;question&#34;: &#34;gambar merah&#34;" in r.text  # history for the next turn
    model.status = 401
    r = client.post("/chat", data={"question": "lagi", "history": "[]", "csrf_token": token})
    assert r.status_code == 502
    assert "API key" in r.text

    model.status = 200
    h = {"Authorization": f"Bearer {secret}"}
    body = client.post("/api/v1/chat", headers=h, json={"question": "gambar merah"}).json()
    assert body["explanation"] == "Gambar berwarna merah"
    assert body["items"][0]["id"] == str(lib["red"])
    assert body["arguments"]["query"] == "red"

    app_state.settings.chat = ChatSettings(enabled=False)
    assert client.get("/chat").status_code == 404
    assert 'href="/chat"' not in client.get("/photos").text
    assert client.post("/api/v1/chat", headers=h, json={"question": "x"}).status_code == 404
