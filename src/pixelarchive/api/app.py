from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route

from pixelarchive import __version__
from pixelarchive.api import health
from pixelarchive.api.v1 import routes as api_v1
from pixelarchive.app_state import AppState
from pixelarchive.i18n import LOCALES, current_locale, pick_locale
from pixelarchive.i18n import gettext as _
from pixelarchive.jobs.embedded import start_embedded_worker
from pixelarchive.logs import configure_logging
from pixelarchive.web import accounts as web_accounts
from pixelarchive.web import chat as web_chat
from pixelarchive.web import collections as web_collections
from pixelarchive.web import compare as web_compare
from pixelarchive.web import concepts as web_concepts
from pixelarchive.web import curate as web_curate
from pixelarchive.web import events as web_events
from pixelarchive.web import fixity as web_fixity
from pixelarchive.web import integrations as web_integrations
from pixelarchive.web import media as web_media
from pixelarchive.web import people as web_people
from pixelarchive.web import routes as web_routes
from pixelarchive.web import shares as web_shares
from pixelarchive.web import watch as web_watch
from pixelarchive.web.auth import LoginRequired
from pixelarchive.web.render import render, set_display_timezone

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
SESSION_DAYS = 14

SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


MCP_PATH = "/mcp"


def _mcp_endpoint(state: AppState) -> Any:
    """The MCP HTTP endpoint, or None when the `mcp` extra is not installed."""
    try:
        from pixelarchive.mcp.server import HttpEndpoint
    except ImportError:
        return None
    return HttpEndpoint(state)


def create_app(state: AppState | None = None) -> FastAPI:
    state = state or AppState.from_env()
    settings = state.settings
    configure_logging(settings.log_level, json=settings.log_json)
    set_display_timezone(settings.media.default_timezone)

    mcp = _mcp_endpoint(state)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        embedded = start_embedded_worker(state) if settings.embedded_worker else None
        try:
            if mcp is None:
                yield
            else:
                async with mcp.manager.run():
                    yield
        finally:
            if embedded is not None:
                embedded.stop()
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

    @app.middleware("http")
    async def locale_and_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        query = request.query_params.get("lang")
        locale = pick_locale(
            query, request.cookies.get("lang"), request.headers.get("accept-language")
        )
        token = current_locale.set(locale)
        try:
            response = await call_next(request)
        finally:
            current_locale.reset(token)
        if query in LOCALES:
            response.set_cookie("lang", locale, max_age=365 * 86400, samesite="lax")
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    @app.exception_handler(LoginRequired)
    async def to_login(request: Request, exc: LoginRequired) -> Response:
        target = "/login?next=" + quote(request.url.path, safe="/")
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def html_errors(request: Request, exc: StarletteHTTPException) -> Response:
        # Pages get the CTP error page; the API, media and htmx calls keep JSON.
        wants_html = "text/html" in request.headers.get("accept", "")
        api_like = request.url.path.startswith(("/api/", "/media/", "/static/"))
        if not wants_html or api_like or request.headers.get("hx-request"):
            return await http_exception_handler(request, exc)
        headings = {404: _("Page not found"), 403: _("Not allowed")}
        ctx = {
            "code": exc.status_code,
            "heading": headings.get(exc.status_code, _("Something went wrong")),
            "message": _(str(exc.detail))
            if exc.status_code != 404
            else _("The page you are looking for does not exist or has been moved."),
        }
        return render(request, "error.html", ctx, status_code=exc.status_code)

    # Added after the http middleware so it runs first and request.session exists everywhere.
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key.get_secret_value(),
        session_cookie="pixelarchive_session",
        max_age=SESSION_DAYS * 86400,
        same_site="lax",
        https_only=settings.secure_cookies,
    )
    app.include_router(health.router, prefix="/api/v1")
    app.include_router(api_v1.router)
    app.include_router(web_integrations.router)
    app.include_router(web_curate.router)
    app.include_router(web_concepts.router)
    app.include_router(web_chat.router)
    app.include_router(web_events.router)
    app.include_router(web_people.router)
    app.include_router(web_collections.router)
    app.include_router(web_accounts.router)
    app.include_router(web_shares.router)
    app.include_router(web_fixity.router)
    app.include_router(web_watch.router)
    app.include_router(web_compare.router)
    if mcp is not None:
        app.router.routes.append(Route(MCP_PATH, endpoint=mcp, methods=["GET", "POST", "DELETE"]))
    app.include_router(web_routes.router)
    app.include_router(web_media.router)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    return app
