from fastapi.testclient import TestClient

from pixelarchive import __version__
from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState


def test_health(app_state: AppState) -> None:
    with TestClient(create_app(app_state)) as client:
        r = client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["version"] == __version__
    assert body["jobs_queued"] == 0


def test_home_redirects_and_static(app_state: AppState) -> None:
    with TestClient(create_app(app_state)) as client:
        page = client.get("/", follow_redirects=False)
        css = client.get("/static/ctp/css/tokens.css")
    assert page.status_code == 303
    assert page.headers["location"] == "/photos"
    assert css.status_code == 200
    assert "--primary" in css.text


def test_openapi_available(app_state: AppState) -> None:
    with TestClient(create_app(app_state)) as client:
        assert client.get("/api/openapi.json").json()["info"]["title"] == "PixelArchive"


def test_embedded_worker_runs_jobs_in_serve(app_state: AppState) -> None:
    import time

    from pixelarchive.db.engine import session_scope
    from pixelarchive.db.models import Job, JobStatus
    from pixelarchive.jobs import enqueue

    app_state.settings.worker.embedded = "on"
    with session_scope(app_state.session_factory) as s:
        job = enqueue(s, "system.ping", {}, queue="io")
        job_id = job.id
    with TestClient(create_app(app_state)):
        deadline = time.monotonic() + 10
        status = None
        while time.monotonic() < deadline:
            with app_state.session_factory() as s:
                status = s.get(Job, job_id).status  # type: ignore[union-attr]
            if status == JobStatus.DONE:
                break
            time.sleep(0.05)
    assert status == JobStatus.DONE
