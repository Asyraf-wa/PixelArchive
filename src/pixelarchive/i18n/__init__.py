"""Translations. English text is the msgid; `ms/LC_MESSAGES/messages.po` maps it to Malay.

Catalogues are read straight from the .po files at start-up (they are small), so there is no
compile step. Update them with:

    uv run pybabel extract -F babel.cfg -k N_ -o src/pixelarchive/i18n/messages.pot src/pixelarchive
    uv run pybabel update -i src/pixelarchive/i18n/messages.pot -d src/pixelarchive/i18n
"""

from contextvars import ContextVar
from functools import cache
from pathlib import Path

from babel.messages.pofile import read_po

LOCALES: dict[str, str] = {"en": "English", "ms": "Bahasa Melayu"}
DEFAULT_LOCALE = "en"
I18N_DIR = Path(__file__).parent

current_locale: ContextVar[str] = ContextVar("current_locale", default=DEFAULT_LOCALE)


@cache
def catalogue(locale: str) -> dict[str, str | tuple[str, ...]]:
    path = I18N_DIR / locale / "LC_MESSAGES" / "messages.po"
    if not path.is_file():
        return {}
    with path.open("rb") as f:
        cat = read_po(f, locale=locale)
    out: dict[str, str | tuple[str, ...]] = {}
    for msg in cat:
        if not msg.id or not msg.string or msg.fuzzy:
            continue
        key = str(msg.id[0] if isinstance(msg.id, (tuple, list)) else msg.id)
        string = msg.string
        out[key] = tuple(string) if isinstance(string, (tuple, list)) else str(string)
    return out


def N_(message: str) -> str:  # gettext convention
    """Mark a string for extraction without translating it yet (e.g. error messages)."""
    return message


def gettext(message: str, **params: object) -> str:
    """Translate and fill %(name)s placeholders. Missing strings fall back to English."""
    found = catalogue(current_locale.get()).get(message)
    text = found if isinstance(found, str) and found else message
    return text % params if params else text


def ngettext(singular: str, plural: str, n: int, **params: object) -> str:
    found = catalogue(current_locale.get()).get(singular)
    if isinstance(found, tuple) and found:
        # Malay has a single plural form; English uses two.
        text = found[0] if len(found) == 1 or n == 1 else found[1]
    else:
        text = singular if n == 1 else plural
    return text % {"num": n, **params}


def pick_locale(query: str | None, cookie: str | None, accept: str | None) -> str:
    for candidate in (query, cookie):
        if candidate in LOCALES:
            return candidate
    for part in (accept or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in LOCALES:
            return code
    return DEFAULT_LOCALE
