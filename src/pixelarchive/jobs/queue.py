"""Enqueue jobs and register handlers.

Handlers are plain functions: `def thumbs(ctx: JobContext, payload: dict) -> dict | None`.
They must be idempotent: a job can run twice (crash after work, before commit).
"""

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pixelarchive.db.models import Job
from pixelarchive.ids import uuid7
from pixelarchive.timeutil import utcnow

if TYPE_CHECKING:
    from pixelarchive.jobs.worker import JobContext

Handler = Callable[["JobContext", dict[str, Any]], dict[str, Any] | None]

_HANDLERS: dict[str, tuple[Handler, str]] = {}


def handler(kind: str, *, queue: str = "cpu") -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        if kind in _HANDLERS and _HANDLERS[kind][0] is not fn:
            raise ValueError(f"job kind already registered: {kind}")
        _HANDLERS[kind] = (fn, queue)
        return fn

    return register


def get_handler(kind: str) -> Handler | None:
    entry = _HANDLERS.get(kind)
    return entry[0] if entry else None


def registered_kinds() -> dict[str, str]:
    return {kind: queue for kind, (_, queue) in sorted(_HANDLERS.items())}


def enqueue(
    session: Session,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    queue: str | None = None,
    priority: int = 0,
    dedupe_key: str | None = None,
    run_after: datetime | None = None,
    max_attempts: int = 5,
) -> Job:
    """Add a job in the caller's transaction. With `dedupe_key`, returns the existing job if any."""
    if dedupe_key is not None:
        existing = session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))
        if existing is not None:
            return existing
    if queue is None:
        queue = _HANDLERS[kind][1] if kind in _HANDLERS else "cpu"
    job = Job(
        id=uuid7(),  # set now so callers can use job.id before flush
        kind=kind,
        queue=queue,
        payload=payload or {},
        priority=priority,
        dedupe_key=dedupe_key,
        run_after=run_after or utcnow(),
        max_attempts=max_attempts,
    )
    if dedupe_key is None:
        session.add(job)
        return job
    # Another process may insert the same key between our SELECT and INSERT.
    try:
        with session.begin_nested():
            session.add(job)
    except IntegrityError:
        found = session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))
        if found is None:  # pragma: no cover
            raise
        return found
    return job


@handler("system.ping", queue="io")
def _ping(ctx: "JobContext", payload: dict[str, Any]) -> dict[str, Any]:
    """Health check job: `pixelarchive jobs ping` then watch it finish."""
    return {"pong": payload.get("message", "pong"), "worker": ctx.worker_id}
