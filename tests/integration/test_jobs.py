from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Job, JobStatus
from pixelarchive.jobs import JobContext, PermanentError, Worker, enqueue, handler
from pixelarchive.timeutil import utcnow

calls: list[dict[str, Any]] = []


@handler("test.echo", queue="cpu")
def _echo(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    calls.append(payload)
    return {"echo": payload["x"], "attempt": ctx.attempt}


@handler("test.flaky", queue="cpu")
def _flaky(ctx: JobContext, payload: dict[str, Any]) -> None:
    if ctx.attempt < payload["succeed_on"]:
        raise RuntimeError(f"fail {ctx.attempt}")


@handler("test.bad_input", queue="cpu")
def _bad(ctx: JobContext, payload: dict[str, Any]) -> None:
    raise PermanentError("unsupported file")


@pytest.fixture
def worker(session_factory: sessionmaker[Session], settings: Settings) -> Worker:
    return Worker(session_factory, settings, queues=["cpu"], worker_id="test-1")


def _job(session_factory: sessionmaker[Session], job_id: Any) -> Job:
    with session_factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        return job


def _make_due(session_factory: sessionmaker[Session], job_id: Any) -> None:
    with session_scope(session_factory) as s:
        job = s.get(Job, job_id)
        assert job is not None
        job.run_after = utcnow() - timedelta(seconds=1)


def test_enqueue_and_run(session_factory: sessionmaker[Session], worker: Worker) -> None:
    with session_scope(session_factory) as s:
        job_id = enqueue(s, "test.echo", {"x": 42}).id
    assert worker.run_once() is True
    job = _job(session_factory, job_id)
    assert job.status == JobStatus.DONE
    assert job.result == {"echo": 42, "attempt": 1}
    assert job.locked_by is None
    assert worker.run_once() is False  # queue empty


def test_dedupe_key_is_idempotent(session_factory: sessionmaker[Session]) -> None:
    with session_scope(session_factory) as s:
        a = enqueue(s, "test.echo", {"x": 1}, dedupe_key="asset1:echo:v1")
    with session_scope(session_factory) as s:
        b = enqueue(s, "test.echo", {"x": 2}, dedupe_key="asset1:echo:v1")
    assert a.id == b.id


def test_queue_filter_and_priority(
    session_factory: sessionmaker[Session], settings: Settings, worker: Worker
) -> None:
    with session_scope(session_factory) as s:
        enqueue(s, "test.echo", {"x": "gpu"}, queue="gpu")
        low = enqueue(s, "test.echo", {"x": "low"}).id
        high = enqueue(s, "test.echo", {"x": "high"}, priority=10).id
    claimed = worker.claim()
    assert claimed is not None
    assert claimed.id == high
    claimed = worker.claim()
    assert claimed is not None
    assert claimed.id == low
    assert worker.claim() is None  # gpu job not on this worker's queues


def test_future_job_waits(session_factory: sessionmaker[Session], worker: Worker) -> None:
    with session_scope(session_factory) as s:
        enqueue(s, "test.echo", {"x": 1}, run_after=utcnow() + timedelta(hours=1))
    assert worker.run_once() is False


def test_retry_with_backoff_then_success(
    session_factory: sessionmaker[Session], worker: Worker
) -> None:
    with session_scope(session_factory) as s:
        job_id = enqueue(s, "test.flaky", {"succeed_on": 2}).id
    before = utcnow()
    assert worker.run_once()
    job = _job(session_factory, job_id)
    assert job.status == JobStatus.FAILED
    assert "fail 1" in (job.last_error or "")
    assert job.run_after >= before + timedelta(seconds=1)  # backoff_base = 1s in tests
    assert worker.run_once() is False  # not due yet

    _make_due(session_factory, job_id)
    assert worker.run_once()
    job = _job(session_factory, job_id)
    assert job.status == JobStatus.DONE
    assert job.attempts == 2


def test_gives_up_after_max_attempts(
    session_factory: sessionmaker[Session], worker: Worker
) -> None:
    with session_scope(session_factory) as s:
        job_id = enqueue(s, "test.flaky", {"succeed_on": 99}, max_attempts=2).id
    worker.run_once()
    _make_due(session_factory, job_id)
    worker.run_once()
    job = _job(session_factory, job_id)
    assert job.status == JobStatus.DEAD
    assert job.attempts == 2


def test_permanent_error_is_not_retried(
    session_factory: sessionmaker[Session], worker: Worker
) -> None:
    with session_scope(session_factory) as s:
        job_id = enqueue(s, "test.bad_input", {}).id
    worker.run_once()
    job = _job(session_factory, job_id)
    assert job.status == JobStatus.DEAD
    assert job.attempts == 1
    assert "unsupported file" in (job.last_error or "")


def test_unknown_kind_goes_dead(session_factory: sessionmaker[Session], worker: Worker) -> None:
    with session_scope(session_factory) as s:
        job_id = enqueue(s, "nobody.handles.this", {}, queue="cpu").id
    worker.run_once()
    assert _job(session_factory, job_id).status == JobStatus.DEAD


def test_handler_kind_cannot_be_registered_twice() -> None:
    with pytest.raises(ValueError, match="already registered"):
        handler("test.echo")(lambda ctx, p: None)
