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


def test_home_page_and_static(app_state: AppState) -> None:
    with TestClient(create_app(app_state)) as client:
        page = client.get("/")
        css = client.get("/static/css/tokens.css")
    assert page.status_code == 200
    assert "PixelArchive is running" in page.text
    assert css.status_code == 200
    assert "--primary" in css.text


def test_openapi_available(app_state: AppState) -> None:
    with TestClient(create_app(app_state)) as client:
        assert client.get("/api/openapi.json").json()["info"]["title"] == "PixelArchive"
