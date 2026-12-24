"""Email through the archive's own SMTP server, for alerts (ADR 0020).

Mail is sent by the `mail.send` job on the io queue, so a slow or broken server never holds
up the work that raised the alert, and a failed send is retried with backoff. Nothing is
sent unless `mail.host` is set.
"""

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Role, User
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler

log = structlog.get_logger(__name__)

MAX_RECIPIENTS = 50


def enabled(settings: Settings) -> bool:
    return bool(settings.mail.host)


def recipients(s: Session, settings: Settings) -> list[str]:
    """`mail.to`, or every active admin when it is empty."""
    if settings.mail.to:
        return list(dict.fromkeys(a.strip() for a in settings.mail.to if a.strip()))
    q = select(User.email).where(User.role == Role.ADMIN, User.is_active.is_(True))
    return sorted(set(s.scalars(q)))[:MAX_RECIPIENTS]


def queue_mail(
    s: Session, to: list[str], subject: str, body: str, *, dedupe_key: str | None = None
) -> bool:
    """Queue an email in the caller's transaction. False when there is no one to send to."""
    if not to:
        return False
    payload = {"to": to[:MAX_RECIPIENTS], "subject": subject, "body": body}
    enqueue(s, "mail.send", payload, queue="io", dedupe_key=dedupe_key, max_attempts=6)
    return True


def build(settings: Settings, to: list[str], subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.mail.sender
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=settings.mail.sender.rpartition("@")[2] or None)
    msg["Auto-Submitted"] = "auto-generated"  # no out-of-office replies to an alert
    msg.set_content(body)
    return msg


def send(settings: Settings, to: list[str], subject: str, body: str) -> None:
    """Send now (the job, and the CLI's test). Raises OSError / SMTPException on failure."""
    cfg = settings.mail
    if not cfg.host:
        raise PermanentError("mail is not set up (mail.host is empty)")
    msg = build(settings, to, subject, body)
    context = ssl.create_default_context()
    smtp: smtplib.SMTP
    if cfg.security == "ssl":
        smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=context)
    else:
        smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)
    with smtp:
        if cfg.security == "starttls":
            smtp.starttls(context=context)
        if cfg.username and cfg.password:
            smtp.login(cfg.username, cfg.password.get_secret_value())
        smtp.send_message(msg)
    log.info("mail.sent", to=len(to), subject=subject)


def deliver(settings: Settings, to: list[str], subject: str, body: str) -> None:
    """`send` for jobs: a refused login fails at once, other errors are retried."""
    try:
        send(settings, to, subject, body)
    except smtplib.SMTPAuthenticationError as e:
        raise PermanentError(f"mail login refused: {e.smtp_code}") from e


@handler("mail.send", queue="io")
def send_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    to = [str(a) for a in payload.get("to") or []]
    if not to:
        return {"sent": 0}
    deliver(ctx.settings, to, str(payload["subject"]), str(payload["body"]))
    return {"sent": len(to)}
