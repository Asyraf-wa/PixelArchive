"""A worker thread inside `pixelarchive serve`, so lite mode (SQLite, one process) needs no
separate `pixelarchive worker`. Team mode runs workers as their own services instead."""

import threading
from dataclasses import dataclass

import structlog

from pixelarchive.app_state import AppState
from pixelarchive.jobs.worker import Worker

log = structlog.get_logger()
QUEUES = ["cpu", "io"]


@dataclass
class EmbeddedWorker:
    worker: Worker
    thread: threading.Thread

    def stop(self, timeout: float = 30.0) -> None:
        self.worker.stop()
        self.thread.join(timeout)
        if self.thread.is_alive():
            log.warning("embedded_worker.still_running", timeout=timeout)
            return
        self.worker.close()


def start_embedded_worker(state: AppState) -> EmbeddedWorker:
    from pixelarchive.services.maintenance import schedule

    # Lite mode has no other worker, so it also runs the models (slowly, on the CPU).
    queues = [*QUEUES, state.settings.analysis.queue] if state.settings.analysis.enabled else QUEUES
    worker = Worker(
        state.session_factory,
        state.settings,
        queues=queues,
        worker_id="embedded",
        maintenance=lambda: schedule(state.session_factory),
    )
    thread = threading.Thread(target=worker.run_forever, name="pixelarchive-worker", daemon=True)
    thread.start()
    log.info("embedded_worker.start", queues=queues)
    return EmbeddedWorker(worker, thread)
