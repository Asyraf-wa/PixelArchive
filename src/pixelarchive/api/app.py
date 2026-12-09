from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from pixelarchive import __version__
from pixelarchive.api import health
from pixelarchive.app_state import AppState
from pixelarchive.logs import configure_logging
from pixelarchive.web import routes as web_routes

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def create_app(state: AppState | None = None) -> FastAPI:
    state = state or AppState.from_env()
    configure_logging(state.settings.log_level, json=state.settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        state.engine.dispose()

    app = FastAPI(
        title="PixelArchive",
        version=__version__,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.pixelarchive = state
    app.include_router(health.router, prefix="/api/v1")
    app.include_router(web_routes.router)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    return app
