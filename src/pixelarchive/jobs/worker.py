"""Worker loop over the jobs table (ADR 0001)."""

import os
import socket
import threading
import traceback
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Job, JobStatus
from pixelarchive.jobs.queue import get_handler
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)


class PermanentError(Exception):
    """Raise from a handler when retrying cannot help (bad input, unsupported file)."""


@dataclass(frozen=True)
class JobContext:
    job_id: uuid.UUID
    attempt: int
    worker_id: str
    settings: Settings
    session_factory: sessionmaker[Session]


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class Worker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        *,
        queues: list[str],
        worker_id: str | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.queues = queues
        self.worker_id = worker_id or default_worker_id()
        self.stop_event = threading.Event()

    # -- claim ---------------------------------------------------------------------------------

    def claim(self) -> Job | None:
        """Take the next due job. FOR UPDATE SKIP LOCKED on Postgres (SQLite ignores it and
        relies on the conditional UPDATE below, which is atomic under its single writer)."""
        now = utcnow()
        with session_scope(self.session_factory) as s:
            candidate = s.scalar(
                select(Job.id)
                .where(
                    Job.status.in_([JobStatus.QUEUED, JobStatus.FAILED]),
                    Job.queue.in_(self.queues),
                    Job.run_after <= now,
                )
                .order_by(Job.priority.desc(), Job.run_after, Job.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if candidate is None:
                return None
            claimed = s.execute(
                update(Job)
                .where(Job.id == candidate, Job.status.in_([JobStatus.QUEUED, JobStatus.FAILED]))
                .values(
                    status=JobStatus.RUNNING,
                    locked_by=self.worker_id,
                    started_at=now,
                    attempts=Job.attempts + 1,
                )
            )
            if claimed.rowcount != 1:  # type: ignore[attr-defined]
                return None  # someone else won the race
            return s.get(Job, candidate)

    # -- run -----------------------------------------------------------------------------------

    def run_once(self) -> bool:
        """Process at most one job. Returns True if a job was processed."""
        job = self.claim()
        if job is None:
            return False
        bound = log.bind(job_id=str(job.id), kind=job.kind, attempt=job.attempts)
        fn = get_handler(job.kind)
        if fn is None:
            self._finish(job, error=f"no handler registered for {job.kind!r}", permanent=True)
            bound.error("job.no_handler")
            return True
        ctx = JobContext(
            job_id=job.id,
            attempt=job.attempts,
            worker_id=self.worker_id,
            settings=self.settings,
            session_factory=self.session_factory,
        )
        try:
            result = fn(ctx, dict(job.payload))
        except PermanentError as e:
            self._finish(job, error=f"{type(e).__name__}: {e}", permanent=True)
            bound.warning("job.permanent_error", error=str(e))
        except Exception as e:
            self._finish(job, error=traceback.format_exc(limit=20), permanent=False)
            bound.warning("job.error", error=f"{type(e).__name__}: {e}")
        else:
            self._finish(job, result=result)
            bound.info("job.done")
        return True

    def _finish(
        self,
        job: Job,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        permanent: bool = False,
    ) -> None:
        now = utcnow()
        values: dict[str, Any] = {"locked_by": None, "finished_at": now}
        if error is None:
            values |= {"status": JobStatus.DONE, "result": result, "last_error": None}
        elif permanent or job.attempts >= job.max_attempts:
            values |= {"status": JobStatus.DEAD, "last_error": error}
        else:
            cfg = self.settings.worker
            delay = min(cfg.backoff_base * 2 ** (job.attempts - 1), cfg.backoff_max)
            values |= {
                "status": JobStatus.FAILED,
                "last_error": error,
                "run_after": now + timedelta(seconds=delay),
            }
        with session_scope(self.session_factory) as s:
            s.execute(update(Job).where(Job.id == job.id).values(**values))

    def run_forever(self) -> None:
        log.info("worker.start", worker=self.worker_id, queues=self.queues)
        while not self.stop_event.is_set():
            try:
                busy = self.run_once()
            except Exception:  # database down, etc.: keep the worker alive
                log.exception("worker.loop_error")
                busy = False
            if not busy:
                self.stop_event.wait(self.settings.worker.poll_interval)
        log.info("worker.stop", worker=self.worker_id)

    def stop(self) -> None:
        self.stop_event.set()
