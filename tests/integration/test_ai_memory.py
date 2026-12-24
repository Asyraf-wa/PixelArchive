"""Fewer photos at once when memory runs out, and jobs of a killed worker (ADR 0025)."""

import os
import socket
import subprocess
import sys
import uuid

import numpy as np
import pytest
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.analysis import memory
from pixelarchive.analysis.base import AnalysisResult, ImageInput
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Job, JobStatus
from pixelarchive.jobs import JobContext, Worker
from pixelarchive.services import analysis


class Hungry:
    """Fails above `most` photos, like a model that runs out of memory."""

    module, provider, model, model_version = "caption", "florence2", "m", "1"
    requires: tuple[str, ...] = ()

    def __init__(self, most: int, error: Exception | None = None) -> None:
        self.most, self.error, self.calls = most, error or MemoryError(), list[int]()

    def load(self, device: str) -> None:
        return None

    def analyze(self, batch: list[ImageInput]) -> list[AnalysisResult]:
        self.calls.append(len(batch))
        if len(batch) > self.most:
            raise self.error
        return [AnalysisResult(extra={"id": i.asset_id}) for i in batch]


def _inputs(n: int) -> list[ImageInput]:
    return [ImageInput(uuid.uuid4(), np.zeros((2, 2, 3), np.uint8)) for _ in range(n)]


def _ctx(app_state: AppState, attempt: int = 1) -> JobContext:
    return JobContext(uuid.uuid4(), attempt, "t", app_state.settings, app_state.session_factory)


@pytest.fixture
def free(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Free memory in GB, as the code will see it."""
    value = [64]
    monkeypatch.setattr(memory, "available", lambda: value[0] * 2**30)
    return value


def test_batches_shrink_until_they_fit(app_state: AppState, free: list[int]) -> None:
    ctx, a, inputs = _ctx(app_state), Hungry(3), _inputs(10)
    results = analysis.analyze_in_parts(ctx, a, inputs)
    assert [r.extra["id"] for r in results] == [i.asset_id for i in inputs]  # all, in order
    assert a.calls == [10, 5, 2, 2, 2, 2, 2]
    a.calls.clear()
    analysis.analyze_in_parts(ctx, a, _inputs(4))
    assert a.calls == [2, 2]  # remembered by this worker


def test_batch_follows_free_memory(app_state: AppState, free: list[int]) -> None:
    free[0] = 2
    a = Hungry(99)
    analysis.analyze_in_parts(_ctx(app_state), a, _inputs(10))
    assert a.calls == [4, 4, 2]
    a = Hungry(99)
    a._device = "cuda:0"  # type: ignore[attr-defined]
    analysis.analyze_in_parts(_ctx(app_state), a, _inputs(10))
    assert a.calls == [10]  # a GPU has its own memory


def test_later_attempts_take_fewer(app_state: AppState, free: list[int]) -> None:
    for attempt, first in ((1, 16), (2, 4), (3, 1), (5, 1)):
        a = Hungry(99)
        analysis.analyze_in_parts(_ctx(app_state, attempt), a, _inputs(16))
        assert a.calls[0] == first


def test_other_errors_and_single_photos_are_raised(app_state: AppState, free: list[int]) -> None:
    a = Hungry(0)
    with pytest.raises(MemoryError):
        analysis.analyze_in_parts(_ctx(app_state), a, _inputs(2))
    assert a.calls == [2, 1]
    a = Hungry(0, ValueError("broken"))
    with pytest.raises(ValueError, match="broken"):
        analysis.analyze_in_parts(_ctx(app_state), a, _inputs(2))
    assert a.calls == [2]


def test_jobs_of_a_killed_worker_come_back(
    session_factory: sessionmaker[Session], app_state: AppState
) -> None:
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    host, me = socket.gethostname(), os.getpid()
    owners = {
        "same id": f"{host}:{me}",  # a restarted container: same name, same process id
        "gone": f"{host}:{gone.pid}",
        "alive": f"{host}:{os.getppid()}",
        "elsewhere": f"other-{host}:{gone.pid}",
        "cli": "cli",
        "last": f"{host}:{gone.pid}",
    }
    ids = {}
    with session_scope(session_factory) as s:
        for name, owner in owners.items():
            attempts = 5 if name == "last" else 1
            job = Job(kind="x", status=JobStatus.RUNNING, locked_by=owner, attempts=attempts)
            s.add(job)
            s.flush()
            ids[name] = job.id
    assert (
        Worker(session_factory, app_state.settings, queues=["io"], worker_id="cli").recover() == 0
    )
    worker = Worker(session_factory, app_state.settings, queues=["io"])
    assert worker.recover() == 3
    assert worker.recover() == 0
    with session_scope(session_factory) as s:
        jobs = {name: s.get(Job, i) for name, i in ids.items()}
        status = {name: j.status for name, j in jobs.items() if j is not None}
        assert status == {
            "same id": JobStatus.QUEUED,
            "gone": JobStatus.QUEUED,
            "alive": JobStatus.RUNNING,
            "elsewhere": JobStatus.RUNNING,
            "cli": JobStatus.RUNNING,
            "last": JobStatus.DEAD,
        }
        last = jobs["last"]
        assert last is not None
        assert "memory" in (last.last_error or "")
