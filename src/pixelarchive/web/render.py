"""Jinja environment and the `render()` helper every page uses.

Templates get: `_()` / `ngettext()` (gettext), `icon()`, `human_bytes`, `static()`, the signed-in
`user`, `csrf`, the sidebar NAV with its storage meter, and pending flash messages.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from babel.dates import format_date
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy.orm import Session

from pixelarchive import __version__
from pixelarchive.db.models import Role, User
from pixelarchive.i18n import LOCALES, N_, current_locale, gettext, ngettext
from pixelarchive.services import backup, chat
from pixelarchive.services.stats import archive_stats, human_bytes
from pixelarchive.web import auth
from pixelarchive.web.icons import icon

TEMPLATES_DIR = Path(__file__).parent / "templates"

# (group, [(title, href, icon, minimum role)]). Titles are msgids, translated in the template.
NAV: list[tuple[str, list[tuple[str, str, str, Role]]]] = [
    (
        "Library",
        [
            ("Search", "/search", "search", Role.VIEWER),
            ("Ask", "/chat", "message-circle", Role.VIEWER),
            ("Photos", "/photos", "images", Role.VIEWER),
            ("Timeline", "/timeline", "calendar", Role.VIEWER),
            ("Map", "/map", "map-pin", Role.VIEWER),
            ("Albums", "/albums", "folder", Role.VIEWER),
            ("Events", "/events", "clock", Role.VIEWER),
            ("People", "/people", "users", Role.VIEWER),
            ("Upload", "/upload", "upload", Role.CONTRIBUTOR),
        ],
    ),
    (
        "Curate",
        [
            ("Duplicates", "/duplicates", "layers", Role.VIEWER),
            ("Concepts", "/concepts", "scan", Role.VIEWER),
            ("Exports", "/exports", "download", Role.CONTRIBUTOR),
            ("Share links", "/shares", "link", Role.CONTRIBUTOR),
            ("AI re-index", "/reindex", "refresh", Role.CURATOR),
        ],
    ),
    (
        "System",
        [
            ("Storage", "/storage", "hard-drive", Role.VIEWER),
            ("Watch folders", "/watch", "eye", Role.ADMIN),
            ("Jobs", "/jobs", "activity", Role.VIEWER),
            ("Users", "/users", "users", Role.ADMIN),
            ("Webhooks", "/webhooks", "bell", Role.ADMIN),
            ("Audit log", "/audit", "shield-check", Role.ADMIN),
        ],
    ),
]

templates = Jinja2Templates(directory=TEMPLATES_DIR)
env = templates.env
env.add_extension("jinja2.ext.i18n")
env.install_gettext_callables(gettext, ngettext, newstyle=True)  # type: ignore[attr-defined]
env.globals.update(icon=icon, human_bytes=human_bytes, version=__version__, LOCALES=LOCALES)


def _static(path: str) -> str:
    return f"/static/{path}?v={__version__}"


def _initials(name: str) -> str:
    parts = name.split()
    if not parts:
        return "?"
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()


def _localtime(value: datetime | None, fmt: str = "%d %b %Y, %H:%M") -> str:
    """UTC → the archive's display timezone. Times are stored in UTC (AGENTS.md)."""
    if value is None:
        return ""
    tz = env.globals.get("display_tz")
    return value.astimezone(tz if isinstance(tz, ZoneInfo) else None).strftime(fmt)


def _tojson_attr(value: Any) -> Markup:
    # Safe: JSON with <, >, & and ' escaped, for a single-quoted HTML attribute.
    return Markup(  # noqa: S704
        json.dumps(value, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("'", "\\u0027")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def _month_label(key: str) -> str:
    """'2024-03' → 'March 2024' / 'Mac 2024' in the current language."""
    try:
        year, month = (int(p) for p in key.split("-"))
        return format_date(datetime(year, month, 1), "LLLL y", locale=current_locale.get())
    except ValueError:
        return key


_MODE_LABELS = {
    "archival": N_("Keep the original (archival)"),
    "balanced": N_("Save space (balanced)"),
    "aggressive": N_("Save the most space (aggressive)"),
}


def _mode_label(mode: str) -> str:
    """A compression mode in the reader's language."""
    return gettext(_MODE_LABELS[mode]) if mode in _MODE_LABELS else mode


env.globals.update(static=_static, mode_label=_mode_label)
env.filters.update(
    initials=_initials, localtime=_localtime, tojson_attr=_tojson_attr, month_label=_month_label
)


def set_display_timezone(name: str) -> None:
    try:
        env.globals["display_tz"] = ZoneInfo(name)
    except (KeyError, ValueError):
        env.globals["display_tz"] = ZoneInfo("UTC")


def nav_for(
    user: User | None, *, chat: bool = False
) -> list[tuple[str, list[tuple[str, str, str]]]]:
    if user is None:
        return []
    out = []
    for group, items in NAV:
        visible = [
            (t, h, i)
            for t, h, i, role in items
            if auth.has_role(user, role) and (chat or h != "/chat")
        ]
        if visible:
            out.append((group, visible))
    return out


def _chat_on(request: Request) -> bool:
    state = getattr(request.app.state, "pixelarchive", None)
    return state is not None and chat.enabled(state.settings)


def _faces_on(request: Request) -> bool:
    state = getattr(request.app.state, "pixelarchive", None)
    return state is not None and "faces" in state.settings.analysis.modules


def render(
    request: Request,
    name: str,
    ctx: dict[str, Any] | None = None,
    *,
    s: Session | None = None,
    user: User | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    context: dict[str, Any] = {
        "user": user,
        "csrf": auth.csrf_token(request),
        "locale": current_locale.get(),
        "nav": nav_for(user, chat=_chat_on(request)),
        # An album is shown in the photo grid; mark Albums, not Photos, in the menu.
        "path": "/albums"
        if request.query_params.get("album") or request.query_params.get("smart")
        else request.url.path,
        "flashes": auth.pull_flashes(request),
        "can": (lambda role: user is not None and auth.has_role(user, Role(role))),
        "faces_on": _faces_on(request),
    }
    if s is not None and user is not None and not request.headers.get("hx-request"):
        context["meter"] = archive_stats(s)
        state = getattr(request.app.state, "pixelarchive", None)
        if state is not None and auth.has_role(user, Role.ADMIN):
            context["backup_warning"] = backup.warning(s, state.settings)
    context.update(ctx or {})
    return templates.TemplateResponse(request, name, context, status_code=status_code)
