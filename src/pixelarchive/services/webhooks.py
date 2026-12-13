"""Webhooks: tell other systems when something happens in the archive.

`emit()` runs inside the transaction of the change, so an event is sent only if the change
commits. It writes one `webhook_deliveries` row per subscribed hook and an `io` job that POSTs
it. The body is signed: `X-PixelArchive-Signature: sha256=<hex HMAC-SHA256 of the raw body>`
with the hook's secret. Failed sends retry with the job queue's backoff; every attempt is
kept on the delivery row so admins can see what happened.
"""

import hashlib
import hmac
import json
import secrets
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive import __version__
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Webhook, WebhookDelivery
from pixelarchive.i18n import N_
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.services import audit
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

EVENTS = (
    "asset.ready",  # a new photo finished processing
    "asset.trashed",
    "asset.restored",
    "asset.annotated",  # a person changed its caption or tags
    "analysis.completed",  # an AI module finished for a photo
    "album.created",
    "duplicate.resolved",
    "fixity.failed",  # a stored file started failing its checksum (missing or changed)
    "fixity.recovered",  # a failing file matches its checksum again
    "export.ready",
    "concept.applied",  # a custom concept tagged or untagged photos
)
TEST_EVENT = "webhook.test"
ATTEMPTS = 6  # with the default backoff, about half an hour of retries
TIMEOUT = 10.0
MAX_URL = 2000
SIGNATURE_HEADER = "X-PixelArchive-Signature"


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, signature: str) -> bool:
    """For receivers (and tests): does `signature` match this body?"""
    return hmac.compare_digest(sign(secret, body), signature)


def _check_url(url: str) -> str:
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or len(url) > MAX_URL:
        raise ValueError(N_("Enter a full http:// or https:// address."))
    return url


def _check_events(events: list[str]) -> list[str]:
    wanted = [e for e in EVENTS if e in events]
    if not wanted:
        raise ValueError(N_("Choose at least one event."))
    return wanted


def create_webhook(s: Session, url: str, events: list[str], *, actor: str) -> Webhook:
    hook = Webhook(
        url=_check_url(url),
        events=_check_events(events),
        secret="whsec_" + secrets.token_urlsafe(32),
        created_by=actor,
    )
    s.add(hook)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="webhook.create",
        entity="webhook",
        entity_id=hook.id,
        after={"url": hook.url, "events": hook.events},
    )
    return hook


def update_webhook(
    s: Session, hook: Webhook, *, url: str, events: list[str], active: bool, actor: str
) -> None:
    before = {"url": hook.url, "events": hook.events, "active": hook.active}
    hook.url, hook.events, hook.active = _check_url(url), _check_events(events), active
    audit.record(
        s,
        actor=actor,
        action="webhook.update",
        entity="webhook",
        entity_id=hook.id,
        before=before,
        after={"url": hook.url, "events": hook.events, "active": hook.active},
    )


def delete_webhook(s: Session, hook: Webhook, *, actor: str) -> None:
    audit.record(
        s,
        actor=actor,
        action="webhook.delete",
        entity="webhook",
        entity_id=hook.id,
        before={"url": hook.url, "events": hook.events},
    )
    s.delete(hook)


def list_webhooks(s: Session) -> list[Webhook]:
    return list(s.scalars(select(Webhook).order_by(Webhook.created_at)))


def deliveries(s: Session, hook_id: uuid.UUID, limit: int = 50) -> list[WebhookDelivery]:
    q = (
        select(WebhookDelivery)
        .where(WebhookDelivery.webhook_id == hook_id)
        .order_by(WebhookDelivery.created_at.desc())
        .limit(limit)
    )
    return list(s.scalars(q))


def _queue(s: Session, hook: Webhook, event: str, data: dict[str, Any]) -> WebhookDelivery:
    d = WebhookDelivery(webhook_id=hook.id, event=event, payload=audit.jsonable(data) or {})
    s.add(d)
    s.flush()
    enqueue(
        s,
        "webhook.deliver",
        {"delivery_id": str(d.id)},
        dedupe_key=f"webhook:{d.id}",
        max_attempts=ATTEMPTS,
    )
    return d


def emit(s: Session, event: str, data: dict[str, Any]) -> int:
    """Queue `event` for every active hook that wants it, in the caller's transaction.
    Returns how many deliveries were queued."""
    if event not in EVENTS:
        raise ValueError(f"unknown webhook event: {event}")
    hooks = s.scalars(select(Webhook).where(Webhook.active.is_(True))).all()
    n = 0
    for hook in hooks:
        if event in hook.events:
            _queue(s, hook, event, data)
            n += 1
    return n


def send_test(s: Session, hook: Webhook) -> WebhookDelivery:
    """Queue a `webhook.test` delivery to check the endpoint and its signature check."""
    return _queue(s, hook, TEST_EVENT, {"webhook_id": hook.id})


def body_for(d: WebhookDelivery) -> bytes:
    """The exact bytes sent (and signed). `timestamp` lets receivers refuse old replays."""
    doc = {
        "id": str(d.id),
        "event": d.event,
        "created_at": d.created_at.isoformat(),
        "timestamp": int(utcnow().timestamp()),
        "data": d.payload,
    }
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()


def _client() -> httpx.Client:
    # No redirects: a hook must name its real endpoint, and a redirect could send the signed
    # body somewhere the admin never chose.
    return httpx.Client(timeout=TIMEOUT, follow_redirects=False)


@handler("webhook.deliver", queue="io")
def deliver(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    delivery_id = uuid.UUID(payload["delivery_id"])
    with session_scope(ctx.session_factory) as s:
        d = s.get(WebhookDelivery, delivery_id)
        if d is None or d.status != "pending":
            return {"skipped": True}  # already delivered (job ran twice) or hook deleted
        hook = s.get(Webhook, d.webhook_id)
        if hook is None or not hook.active:
            d.status, d.error = "failed", "webhook disabled"
            return {"skipped": True}
        url, secret, event = hook.url, hook.secret, d.event
        body = body_for(d)

    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"PixelArchive/{__version__}",
        "X-PixelArchive-Event": event,
        "X-PixelArchive-Delivery": str(delivery_id),
        SIGNATURE_HEADER: sign(secret, body),
    }
    code: int | None = None
    error: str | None = None
    try:
        client: httpx.Client = ctx.resource("webhook_http", _client)
        response = client.post(url, content=body, headers=headers)
        code = response.status_code
        if not 200 <= code < 300:
            error = f"HTTP {code}"
    except httpx.HTTPError as e:
        error = f"{type(e).__name__}: {e}"[:2000]

    last = ctx.attempt >= ATTEMPTS
    with session_scope(ctx.session_factory) as s:
        d = s.get(WebhookDelivery, delivery_id)
        if d is None:
            return {"skipped": True}
        d.attempts += 1
        d.response_code, d.error = code, error
        if error is None:
            d.status, d.delivered_at = "delivered", utcnow()
        elif last:
            d.status = "failed"
    if error is None:
        return {"status": code}
    log.warning("webhook.failed", url=url, event=event, error=error, attempt=ctx.attempt)
    if last:
        raise PermanentError(error)
    raise RuntimeError(error)  # the queue retries with backoff
