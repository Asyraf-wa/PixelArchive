"""Worker loop over the jobs table (ADR 0001)."""

import os
import socket
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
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
    # Long-lived objects shared by jobs in this worker (exiftool process, storage client, ...).
    resources: dict[str, Any] = field(default_factory=dict)

    def resource(self, name: str, factory: Callable[[], Any]) -> Any:
        if name not in self.resources:
            self.resources[name] = factory()
        return self.resources[name]


LOST = (
    "The worker stopped in the middle of this job. It may have been killed because the system "
    "ran out of memory (see `pixelarchive doctor`)."
)


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # signal 0 only asks
    except ProcessLookupError:
        return False
    except OSError:  # someone else's process
        return True
    return True


class Worker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        *,
        queues: list[str],
        worker_id: str | None = None,
        maintenance: Callable[[], None] | None = None,
    ) -> None:
        from pixelarchive.jobs.handlers import load_handlers

        load_handlers()
        self.session_factory = session_factory
        self.settings = settings
        self.queues = queues
        self.worker_id = worker_id or default_worker_id()
        self.stop_event = threading.Event()
        self.resources: dict[str, Any] = {}
        self.maintenance = maintenance

    # -- recover -------------------------------------------------------------------------------

    def recover(self) -> int:
        """Put back jobs a killed worker left "running": Linux kills a process that takes too
        much memory without a word. Only jobs of this machine whose process is gone, or had our
        process id (a restarted container gets the same one). Call before the first claim."""
        host = socket.gethostname()
        if self.worker_id != default_worker_id():
            return 0  # a shared name such as "cli" does not say which process it was
        now, n = utcnow(), 0
        with session_scope(self.session_factory) as s:
            q = select(Job).where(Job.status == JobStatus.RUNNING, Job.locked_by.is_not(None))
            for job in s.scalars(q):
                owner, _, pid = (job.locked_by or "").rpartition(":")
                if owner != host or not pid.isdigit():
                    continue
                if int(pid) != os.getpid() and _alive(int(pid)):
                    continue
                last = job.attempts >= job.max_attempts
                job.status = JobStatus.DEAD if last else JobStatus.QUEUED
                job.locked_by = None
                job.run_after = now
                job.finished_at = now if last else None
                job.last_error = LOST
                n += 1
                log.warning("job.recovered", job_id=str(job.id), kind=job.kind, dead=last)
        return n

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
            resources=self.resources,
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

    def run_until_idle(self, max_jobs: int | None = None) -> int:
        """Process due jobs until none are left (used by the CLI's --process). Returns count."""
        done = 0
        while (max_jobs is None or done < max_jobs) and self.run_once():
            done += 1
        return done

    def run_forever(self) -> None:
        log.info("worker.start", worker=self.worker_id, queues=self.queues)
        next_maintenance = time.monotonic()
        try:
            self.recover()
        except Exception:  # database not ready yet: the loop below keeps trying
            log.exception("worker.recover_error")
        try:
            while not self.stop_event.is_set():
                if self.maintenance and time.monotonic() >= next_maintenance:
                    next_maintenance = time.monotonic() + self.settings.worker.maintenance_interval
                    try:
                        self.maintenance()
                    except Exception:
                        log.exception("worker.maintenance_error")
                try:
                    busy = self.run_once()
                except Exception:  # database down, etc.: keep the worker alive
                    log.exception("worker.loop_error")
                    busy = False
                if not busy:
                    self.stop_event.wait(self.settings.worker.poll_interval)
        finally:
            self.close()
        log.info("worker.stop", worker=self.worker_id)

    def close(self) -> None:
        for res in self.resources.values():
            close = getattr(res, "close", None)
            if callable(close):
                close()
        self.resources.clear()

    def stop(self) -> None:
        self.stop_event.set()
