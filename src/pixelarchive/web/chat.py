"""Chat with the archive in the web UI. The page keeps the conversation, not the server."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.services import chat
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render

router = APIRouter(include_in_schema=False)
Viewer = Annotated[User, Depends(auth.require(Role.VIEWER))]


def _ctx(state: StateDep) -> dict[str, object]:
    if not chat.enabled(state.settings):
        raise HTTPException(404, "Chat is not set up")
    return {
        "sends_out": chat.sends_out(state.settings),
        "host": chat.endpoint_host(state.settings),
        "model": state.settings.chat.model,
    }


@router.get("/chat", response_class=HTMLResponse)
def chat_page(request: Request, s: SessionDep, state: StateDep, user: Viewer) -> Response:
    ctx = _ctx(state) | {"answers": [], "history": "[]", "error": None, "question": ""}
    return render(request, "chat/index.html", ctx, s=s, user=user)


@router.post("/chat", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
async def chat_ask(request: Request, s: SessionDep, state: StateDep, user: Viewer) -> Response:
    ctx = _ctx(state)
    form = await request.form()
    turns = chat.parse_history(str(form.get("history") or ""))
    question = str(form.get("question") or "")
    if form.get("reset"):
        turns, question = [], ""
    answers = chat.replay(s, state.settings, turns)
    error = None
    status = 200
    if question.strip():
        try:
            a = chat.answer(s, state.settings, question, turns)
        except ValueError as e:
            error, status = _(str(e)), 400
        except chat.ChatError as e:
            error, status = _(str(e)), 502
        else:
            answers.append(a)
            turns.append(chat.Turn(a.question, a.interpretation.arguments))
            question = ""
    ctx |= {
        "answers": answers,
        "history": chat.dump_history(turns),
        "error": error,
        "question": question,
    }
    return render(request, "chat/index.html", ctx, s=s, user=user, status_code=status)
