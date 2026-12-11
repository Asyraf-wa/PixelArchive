"""Chat with the archive (ADR 0011): a question in plain words becomes a search.

An LLM behind any OpenAI-compatible API (DeepSeek, OpenAI, OpenRouter, Ollama, LM Studio)
gets one tool, `search_photos`, and must call it. We run the search here, on this server.

Only the question (and the earlier questions and their search arguments, for follow-ups)
leaves the machine. Photos, captions, OCR text, places and file names are never sent, so
nothing personal goes out (AGENTS.md rule 8). Place and camera names the model guesses are
matched against this library locally; names it does not have go back into the search words.
"""

import ipaddress
import json
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import structlog
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Asset
from pixelarchive.i18n import N_
from pixelarchive.services import filters as filters_service
from pixelarchive.services import library
from pixelarchive.services.filters import Filters
from pixelarchive.services.search import hybrid

log = structlog.get_logger(__name__)

MAX_QUESTION = 500
MAX_HISTORY = 6  # earlier turns sent for follow-ups ("and last year?")
RESULTS = 60
TOOL = "search_photos"

SYSTEM = """You turn a person's question about their own photo archive into one call of \
search_photos. They write in Malay or English, often mixed. Today is {today}.

- `query`: a few words for what is in the photos or written on them (things, events, \
scenes, text on signs), in the language the person used. Leave it empty when the question is \
only about dates, places, cameras or other filters.
- Put dates, places, cameras, orientation, quality and "has text"/"has location" into their \
own fields, not into `query`. "Tahun lepas" or "last year" means {last_year}. Months are \
YYYY-MM.
- Only use a field when the question asks for it.
- `explanation`: one short sentence, in the person's language, saying what you searched for.
- For a follow-up ("yang tahun lepas pula", "only portrait"), change the previous search \
instead of starting again.
Always call search_photos. Do not answer in text."""

PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Words for what is in or on the photos"},
        "explanation": {"type": "string", "description": "One sentence: what was searched"},
        "year": {"type": "integer"},
        "month": {"type": "string", "description": "YYYY-MM"},
        "date_from": {"type": "string", "description": "YYYY-MM-DD"},
        "date_to": {"type": "string", "description": "YYYY-MM-DD"},
        "country": {"type": "string"},
        "city": {"type": "string", "description": "City or town"},
        "camera": {"type": "string", "description": "Camera or phone model"},
        "orientation": {"type": "string", "enum": ["landscape", "portrait", "square"]},
        "quality": {"type": "string", "enum": ["good", "low"]},
        "has_text": {"type": "boolean", "description": "Text is written in the photo"},
        "has_location": {"type": "boolean", "description": "The photo has GPS"},
        "min_megapixels": {"type": "number"},
    },
    "required": ["query", "explanation"],
}


class ChatError(RuntimeError):
    """The model could not be reached or gave no usable answer. The message is for people."""


@dataclass(frozen=True)
class Turn:
    """An earlier question and the search the model made for it (sent back for follow-ups)."""

    question: str
    arguments: dict[str, Any]


@dataclass
class Interpretation:
    query: str
    filters: Filters
    explanation: str
    arguments: dict[str, Any]
    unmatched: list[str] = field(default_factory=list)  # names this library does not have

    @property
    def link(self) -> str:
        """The same search on the search page (or Photos), where filters can be changed."""
        params = self.filters.to_query()
        if self.query:
            return "/search?" + urlencode({"q": self.query, **params})
        return "/photos?" + urlencode(params)


@dataclass
class Answer:
    question: str
    interpretation: Interpretation
    assets: list[Asset]
    reasons: dict[uuid.UUID, list[hybrid.Reason]]
    total: int


# ---------- configuration ----------


def enabled(settings: Settings) -> bool:
    return settings.chat.enabled and bool(settings.chat.base_url and settings.chat.model)


def endpoint_host(settings: Settings) -> str:
    return urlparse(settings.chat.base_url).hostname or ""


def sends_out(settings: Settings) -> bool:
    """True unless the model runs on this machine or the local network."""
    host = endpoint_host(settings).lower()
    if host in ("localhost", "host.docker.internal") or host.endswith((".local", ".lan")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_loopback or ip.is_private or ip.is_link_local)


def make_client(settings: Settings) -> httpx.Client:
    """The HTTP client for the model (tests swap in a mock transport here)."""
    return httpx.Client(timeout=settings.chat.timeout)


# ---------- asking the model ----------


def _messages(question: str, history: list[Turn], today: date) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": SYSTEM.format(today=today.isoformat(), last_year=today.year - 1),
        }
    ]
    for turn in history[-MAX_HISTORY:]:
        out.append({"role": "user", "content": turn.question})
        out.append(
            {
                "role": "assistant",
                "content": f"{TOOL}({json.dumps(turn.arguments, ensure_ascii=False)})",
            }
        )
    out.append({"role": "user", "content": question})
    return out


def ask_model(
    settings: Settings,
    question: str,
    history: list[Turn],
    *,
    client: httpx.Client | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """The arguments the model chose for `search_photos`."""
    cfg = settings.chat
    body = {
        "model": cfg.model,
        "messages": _messages(question, history, today or date.today()),
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": TOOL,
                    "description": "Search the photo archive",
                    "parameters": PARAMETERS,
                },
            }
        ],
        "tool_choice": "auto",
        "temperature": 0,
        "max_tokens": 400,
    }
    headers = {"Content-Type": "application/json"}
    if cfg.api_key is not None and cfg.api_key.get_secret_value():
        headers["Authorization"] = f"Bearer {cfg.api_key.get_secret_value()}"
    url = cfg.base_url.rstrip("/") + "/chat/completions"
    own = client is None
    http = client or make_client(settings)
    try:
        r = http.post(url, json=body, headers=headers)
    except httpx.TimeoutException as e:
        raise ChatError(N_("The language model took too long to answer. Try again.")) from e
    except httpx.HTTPError as e:
        log.warning("chat.unreachable", host=endpoint_host(settings), error=str(e))
        raise ChatError(N_("The language model cannot be reached right now.")) from e
    finally:
        if own:
            http.close()
    if r.status_code in (401, 403):
        raise ChatError(N_("The language model refused the API key. Check the chat settings."))
    if r.status_code == 402:
        raise ChatError(N_("The language model account has no credit left."))
    if r.status_code >= 400:
        log.warning("chat.error", host=endpoint_host(settings), status=r.status_code)
        raise ChatError(N_("The language model returned an error. Try again later."))
    try:
        return _arguments(r.json(), question)
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise ChatError(N_("The language model gave an answer that could not be read.")) from e


def _arguments(data: dict[str, Any], question: str) -> dict[str, Any]:
    message = data["choices"][0]["message"]
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        if fn.get("name") == TOOL:
            args = fn.get("arguments") or "{}"
            parsed = json.loads(args) if isinstance(args, str) else args
            if isinstance(parsed, dict):
                return parsed
    # Some local models answer with the JSON as text instead of a tool call.
    content = (message.get("content") or "").strip()
    start, end = content.find("{"), content.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(content[start : end + 1])
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and ("query" in parsed or "explanation" in parsed):
            return parsed
    return {"query": question, "explanation": content[:300]}


# ---------- turning arguments into a search ----------


def _pick(value: str, choices: list[str]) -> str | None:
    """The library's own spelling of a name the model gave, or None."""
    want = value.strip().lower()
    if not want:
        return None
    for c in choices:
        if c.lower() == want:
            return c
    for c in choices:
        if want in c.lower() or c.lower() in want:
            return c
    return None


def interpret(s: Session, args: dict[str, Any]) -> Interpretation:
    """Arguments from the model, checked and matched to this library."""
    query = " ".join(str(args.get("query") or "").split())[:300]
    raw: dict[str, str] = {}
    for key, name in (
        ("year", "year"),
        ("month", "month"),
        ("date_from", "from"),
        ("date_to", "to"),
        ("orientation", "orientation"),
        ("quality", "quality"),
        ("min_megapixels", "mp"),
    ):
        if args.get(key) not in (None, ""):
            raw[name] = str(args[key])
    for key, name in (("has_text", "text"), ("has_location", "gps")):
        if isinstance(args.get(key), bool):
            raw[name] = "1" if args[key] else "0"
    unmatched: list[str] = []
    facets = filters_service.facets(s)
    known = {
        "country": [n for n, _ in facets.countries],
        "city": [n for n, _ in facets.cities],
        "camera": [n for n, _ in facets.cameras],
    }
    for key, choices in known.items():
        value = str(args.get(key) or "").strip()
        if not value:
            continue
        found = _pick(value, choices)
        if found:
            raw[key] = found
        else:
            unmatched.append(value)
    if unmatched:
        # Not a place or camera this library knows: the words may still be in captions or text.
        query = " ".join([query, *unmatched]).strip()
    f = Filters.from_query(raw)
    return Interpretation(
        query=query,
        filters=f,
        explanation=" ".join(str(args.get("explanation") or "").split())[:300],
        arguments={k: v for k, v in args.items() if k in PARAMETERS["properties"]},
        unmatched=unmatched,
    )


def parse_history(raw: str) -> list[Turn]:
    """Earlier turns as the page sent them back. Bad input is dropped, not an error."""
    try:
        data = json.loads(raw) if raw else []
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    turns = []
    for item in data[-MAX_HISTORY:]:
        if not isinstance(item, dict):
            continue
        question = " ".join(str(item.get("question") or "").split())[:MAX_QUESTION]
        args = item.get("arguments")
        if question and isinstance(args, dict):
            known = {k: v for k, v in args.items() if k in PARAMETERS["properties"]}
            turns.append(Turn(question, known))
    return turns


def dump_history(turns: list[Turn]) -> str:
    return json.dumps(
        [{"question": t.question, "arguments": t.arguments} for t in turns[-MAX_HISTORY:]],
        ensure_ascii=False,
    )


def results(s: Session, settings: Settings, question: str, it: Interpretation) -> Answer:
    """Run the search an interpretation describes, here on this server."""
    if it.query:
        res = hybrid.search(s, settings, it.query, it.filters, limit=RESULTS)
        reasons = {h.asset.id: h.reasons for h in res.hits}
        return Answer(question, it, [h.asset for h in res.hits], reasons, res.total)
    if not it.filters.active:
        # Nothing to search for: show nothing rather than the whole library.
        return Answer(question, it, [], {}, 0)
    page = library.page(s, None, it.filters, size=RESULTS)
    return Answer(question, it, page.assets, {}, library.count(s, it.filters))


def replay(s: Session, settings: Settings, turns: list[Turn]) -> list[Answer]:
    """Earlier answers again, from their saved arguments: no call to the model."""
    return [results(s, settings, t.question, interpret(s, t.arguments)) for t in turns]


def answer(
    s: Session,
    settings: Settings,
    question: str,
    history: list[Turn] | None = None,
    *,
    client: httpx.Client | None = None,
    today: date | None = None,
) -> Answer:
    question = " ".join(question.split())[:MAX_QUESTION]
    if not question:
        raise ValueError(N_("Type a question."))
    if not enabled(settings):
        raise ChatError(N_("Chat is not set up on this server."))
    args = ask_model(settings, question, history or [], client=client, today=today)
    it = interpret(s, args)
    log.info("chat.answer", chars=len(question), filters=sorted(it.filters.to_query()))
    return results(s, settings, question, it)
