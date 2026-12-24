"""Password reset links (ADR 0027).

The link is `<user id>.<expiry>.<signature>`, signed with `secret_key` over the current password
hash and session key. Using it replaces both, so it works once and nothing about it has to be
stored. Anything else that replaces them ("Sign out", deactivating, another reset) ends it too.
"""

import hashlib
import hmac
import time
import uuid
from datetime import timedelta
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Job, User
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import audit, mail, users
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

ADMIN_HOURS = 24  # passed on by hand, so it may take a while to arrive
MAIL_HOURS = 1
LINK = "[[link]]"  # stands in for the link in a queued email
KIND = "reset.mail"
WAIT_MINUTES = 10  # one email per address in this time
HOURLY = 60  # requests taken from the public page, for all addresses together
MAX_EMAIL = 320


def token(settings: Settings, user: User, expires: int) -> str:
    key = settings.secret_key.get_secret_value().encode()
    text = f"reset:{user.id.hex}:{expires}:{user.password_hash or ''}:{user.session_key}"
    signature = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
    return f"{user.id.hex}.{expires}.{signature}"


def link(settings: Settings, user: User, base: str, *, hours: int) -> str:
    """`mail.link_base` wins over the address the admin happens to use."""
    raw = token(settings, user, int(time.time()) + hours * 3600)
    return f"{(settings.mail.link_base or base).rstrip('/')}/reset/{raw}"


def by_token(s: Session, settings: Settings, raw: str, *, lock: bool = False) -> User | None:
    """The account behind a link, or None when it is wrong, used or expired."""
    parts = raw.split(".")
    if len(parts) != 3 or not (parts[1].isascii() and parts[1].isdigit()) or len(parts[1]) > 12:
        return None
    try:
        user_id = uuid.UUID(hex=parts[0])
    except ValueError:
        return None
    user = s.get(User, user_id, with_for_update=lock or None)
    if user is None or not user.is_active:
        return None
    expires = int(parts[1])
    # Bytes: compare_digest refuses text that is not ASCII.
    if not hmac.compare_digest(token(settings, user, expires).encode(), raw.encode()):
        return None
    return user if expires > time.time() else None


def create_for(s: Session, settings: Settings, target: User, *, base: str, actor: str) -> str:
    """A link an admin passes on. Audited: whoever holds it can enter the account."""
    audit.record(s, actor=actor, action="user.reset_link", entity="user", entity_id=target.id)
    return link(settings, target, base, hours=ADMIN_HOURS)


def apply(s: Session, user: User, password: str) -> None:
    users.set_password(s, user.email, password, actor="reset-link")


def self_service(settings: Settings) -> bool:
    """Whether people can ask for a link themselves. Needs `mail.link_base`: anyone can send
    this form with a made-up Host header, which must not decide where the emailed link goes."""
    return mail.enabled(settings) and bool(settings.mail.link_base)


def request(s: Session, settings: Settings, email: str, *, subject: str, body: str) -> None:
    """Queue a link for whoever has this address. Does the same work whether or not there is
    such an account, so neither the page nor its timing tells; the job looks."""
    email = email.strip().lower()
    if not self_service(settings) or "@" not in email or len(email) > MAX_EMAIL:
        return
    now = utcnow()
    recent = select(func.count()).where(Job.kind == KIND, Job.created_at > now - timedelta(hours=1))
    if (s.scalar(recent) or 0) >= HOURLY:
        log.warning("reset.too_many_requests")
        return
    slot = int(now.timestamp() // (WAIT_MINUTES * 60))
    who = hashlib.sha256(email.encode()).hexdigest()[:32]
    payload = {"email": email, "subject": subject, "body": body}
    enqueue(s, KIND, payload, queue="io", dedupe_key=f"reset:{who}:{slot}", max_attempts=3)


@handler(KIND, queue="io")
def mail_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with session_scope(ctx.session_factory) as s:
        user = s.scalar(
            select(User).where(User.email == str(payload["email"]), User.is_active.is_(True))
        )
        if user is None:
            return {"sent": 0}
        audit.record(
            s, actor=audit.SYSTEM, action="user.reset_mail", entity="user", entity_id=user.id
        )
        to = user.email
        url = link(ctx.settings, user, "", hours=MAIL_HOURS)
    body = str(payload["body"]).replace(LINK, url)
    mail.deliver(ctx.settings, [to], str(payload["subject"]), body)
    return {"sent": 1}
