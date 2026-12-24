"""Invitations: an admin names an email address and a role, the person sets their own password
through a link that works once and expires (ADR 0024).

The link is `<invite id>.<signature>`, signed with `secret_key` over a random value kept in the
row. So neither the database nor the job queue holds a working link, and it can still be shown
again to an admin. An invitation exists only while it can be used: accepting or withdrawing it
deletes the row, and the audit log keeps the history.
"""

import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Invite, Role, User
from pixelarchive.jobs import JobContext, enqueue, handler
from pixelarchive.services import audit, mail, users
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

EXPIRES_DAYS = 7
LINK = "[[link]]"  # stands in for the link in a queued email


def token(settings: Settings, invite: Invite) -> str:
    key = settings.secret_key.get_secret_value().encode()
    text = f"invite:{invite.id.hex}:{invite.nonce}".encode()
    return f"{invite.id.hex}.{hmac.new(key, text, hashlib.sha256).hexdigest()}"


def link(settings: Settings, invite: Invite, base: str) -> str:
    """`mail.link_base` wins over the address the admin happens to use."""
    return f"{(settings.mail.link_base or base).rstrip('/')}/invite/{token(settings, invite)}"


def create(
    s: Session, email: str, *, name: str, role: Role, by: User, days: int = EXPIRES_DAYS
) -> Invite:
    """Invite someone. A new invitation for the same address replaces the old one."""
    email = users.clean_email(s, email)
    old = s.scalar(select(Invite).where(Invite.email == email))
    if old is not None:
        s.delete(old)
        s.flush()
    invite = Invite(
        email=email,
        display_name=name.strip(),
        role=role,
        nonce=secrets.token_urlsafe(24),
        invited_by=by.id,
        expires_at=utcnow() + timedelta(days=days),
    )
    s.add(invite)
    s.flush()
    audit.record(
        s,
        actor=f"user:{by.id}",
        action="invite.create",
        entity="invite",
        entity_id=invite.id,
        after={"email": email, "role": role, "expires_at": invite.expires_at.isoformat()},
    )
    return invite


def list_open(s: Session) -> list[Invite]:
    """Not yet accepted, expired ones included (so an admin can see and remove them)."""
    return list(s.scalars(select(Invite).order_by(Invite.created_at.desc())))


def usable(s: Session, invite: Invite) -> bool:
    """Not expired, and the admin who sent it still is one: a removed admin must not be able
    to come back through an invitation of their own."""
    if invite.expires_at <= utcnow():
        return False
    by = s.get(User, invite.invited_by) if invite.invited_by else None
    return by is not None and by.is_active and by.role == Role.ADMIN


def by_token(s: Session, settings: Settings, raw: str, *, lock: bool = False) -> Invite | None:
    """The invitation behind a link, or None when it is wrong, used, withdrawn or expired."""
    try:
        invite_id = uuid.UUID(hex=raw.partition(".")[0])
    except ValueError:
        return None
    invite = s.get(Invite, invite_id, with_for_update=lock or None)
    if invite is None:
        return None
    # Bytes: compare_digest refuses text that is not ASCII.
    if not hmac.compare_digest(token(settings, invite).encode(), raw.encode()):
        return None
    return invite if usable(s, invite) else None


def accept(s: Session, invite: Invite, *, name: str, password: str) -> User:
    user = users.create_user(
        s,
        invite.email,
        password,
        name=name or invite.display_name,
        role=Role(invite.role),
        actor=f"invite:{invite.id}",
    )
    s.delete(invite)
    s.flush()
    return user


def withdraw(s: Session, invite: Invite, *, actor: str) -> None:
    audit.record(
        s,
        actor=actor,
        action="invite.withdraw",
        entity="invite",
        entity_id=invite.id,
        before={"email": invite.email, "role": invite.role},
    )
    s.delete(invite)


def queue_email(
    s: Session, settings: Settings, invite: Invite, *, base: str, subject: str, body: str
) -> bool:
    """Send the link by email, in the caller's transaction. `body` holds LINK where the link
    goes; it is filled in only when sending. False when email is not set up."""
    if not mail.enabled(settings):
        return False
    payload = {"invite_id": str(invite.id), "base": base, "subject": subject, "body": body}
    enqueue(s, "invite.mail", payload, queue="io", dedupe_key=f"invite:{invite.id}", max_attempts=6)
    return True


@handler("invite.mail", queue="io")
def mail_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    with ctx.session_factory() as s:
        invite = s.get(Invite, uuid.UUID(payload["invite_id"]))
        if invite is None or not usable(s, invite):
            return {"sent": 0}  # accepted or withdrawn in the meantime
        to = invite.email
        url = link(ctx.settings, invite, str(payload["base"]))
    body = str(payload["body"]).replace(LINK, url)
    mail.deliver(ctx.settings, [to], str(payload["subject"]), body)
    return {"sent": 1}
