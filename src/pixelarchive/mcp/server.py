"""MCP server: lets AI assistants search and organise the archive.

Two ways in, same tools:
- HTTP at `/mcp` on the web app (`Authorization: Bearer <api key>`), for assistants that
  reach the server over the network;
- stdio (`pixelarchive mcp`), for an assistant on the same machine, with the key in
  `PIXELARCHIVE_API_KEY`.

Every call runs as the key's owner, limited to the key's scopes, through the same services
as the web UI and REST API. Needs the `mcp` extra (official SDK, MIT).
"""

import contextlib
import uuid
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from sqlalchemy.orm import Session

from pixelarchive import __version__
from pixelarchive.api.v1 import schemas as out
from pixelarchive.app_state import AppState
from pixelarchive.db.models import Asset, AssetStatus, Role
from pixelarchive.services import albums as albums_service
from pixelarchive.services import annotations, api_keys, exports, sensitive
from pixelarchive.services import quality as quality_service
from pixelarchive.services.api_keys import Caller
from pixelarchive.services.filters import Filters
from pixelarchive.services.search import hybrid

PATH = "/mcp"
MAX_RESULTS = 50
INSTRUCTIONS = """\
PixelArchive is a photo archive. Use search_assets to find photos by words in English or
Malay (what is in the picture, places, captions, tags, file names, dates); every hit says why
it matched. get_asset gives one photo's details. similar_assets finds photos that look alike.
Tags and albums you add are recorded as the key owner's work and are never undone by AI."""

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


def _bearer(headers: Any) -> str | None:
    raw = (headers or {}).get("authorization") or ""
    scheme, _, token = raw.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def _hit(h: hybrid.Hit) -> dict[str, Any]:
    a = h.asset
    return {
        "id": str(a.id),
        "filename": a.original_filename,
        "taken_at": a.taken_at.isoformat() if a.taken_at else None,
        "score": round(h.score, 4),
        # People's names and ID numbers stay on the server: the assistant behind MCP may be a
        # hosted model (AGENTS.md rule 8, ADRs 0012 and 0013). The photo still matches; names
        # are left out of the reasons and IC or card digits in read text are masked.
        "why": [
            r.kind + (f": {sensitive.mask(r.detail)}" if r.detail else "")
            for r in h.reasons
            if r.kind != "people"
        ],
        "thumbnail_url": out.AssetOut.of(a).thumbnail_url,
    }


def build_server(state: AppState, *, key: str | None = None) -> MCPServer:
    """The MCP server. `key` is the stdio key; over HTTP each request brings its own."""
    server: MCPServer = MCPServer(
        name="pixelarchive",
        title="PixelArchive",
        instructions=INSTRUCTIONS,
        version=__version__,
    )

    def caller(s: Session, ctx: Context | None, scope: str, role: Role = Role.VIEWER) -> Caller:
        secret = key
        if ctx is not None:
            with contextlib.suppress(ValueError):  # ValueError: called outside a request
                secret = _bearer(ctx.headers) or key
        found = api_keys.authenticate(s, secret) if secret else None
        if found is None:
            raise ToolError("Missing, invalid, expired or revoked API key.")
        if not found.can(scope):
            raise ToolError(f"This API key needs the '{scope}' scope.")
        if not found.at_least(role):
            raise ToolError("The key owner's role does not allow this.")
        return found

    def asset_or_error(s: Session, asset_id: str) -> Asset:
        try:
            a = s.get(Asset, uuid.UUID(asset_id))
        except ValueError:
            a = None
        if a is None or a.status != AssetStatus.READY:
            raise ToolError(f"No photo with id {asset_id}.")
        return a

    @server.tool(annotations=READ)
    def search_assets(
        query: str,
        limit: int = 20,
        filters: dict[str, str] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search photos by words (English or Malay): things in the picture, places, captions,
        tags, file names, months. Optional `filters` use the web UI's keys, for example
        {"year": "2024", "country": "Malaysia", "camera": "iPhone 13", "quality": "good"};
        "text": "1" keeps photos with text read in them (signs, documents)."""
        with state.session_factory() as s:
            c = caller(s, ctx, "read")
            f = Filters.from_query(filters or {})
            if not albums_service.check_filters(s, c.user, f):
                raise ToolError("No album with that id.")
            res = hybrid.search(s, state.settings, query, f, limit=max(1, min(limit, MAX_RESULTS)))
            return {"total": res.total, "visual": res.visual, "hits": [_hit(h) for h in res.hits]}

    @server.tool(annotations=READ)
    def get_asset(asset_id: str, lang: str = "en", ctx: Context | None = None) -> dict[str, Any]:
        """One photo: date, camera, place, captions, tags, objects, albums, quality and file
        links. `lang` is "en" or "ms" for tag names and captions. Faces and people are not
        shared over MCP, and IC or card numbers in read text come masked (•)."""
        with state.session_factory() as s:
            c = caller(s, ctx, "read")
            a = asset_or_error(s, asset_id)
            q = quality_service.current(s, [a.id]).get(a.id)
            detail = out.AssetDetail.build(
                a,
                annotations.for_asset(s, a.id, "ms" if lang == "ms" else "en"),
                albums_service.albums_of(s, a.id, c.user),
                round(q.score, 3) if q else None,
            )
            for line in detail.text:
                line.text = sensitive.mask(line.text)
            return detail.model_dump(mode="json")

    @server.tool(annotations=READ)
    def similar_assets(
        asset_id: str, limit: int = 20, ctx: Context | None = None
    ) -> dict[str, Any]:
        """Photos that look like this one (visual similarity)."""
        with state.session_factory() as s:
            caller(s, ctx, "read")
            a = asset_or_error(s, asset_id)
            res = hybrid.similar(s, state.settings, a.id, limit=max(1, min(limit, MAX_RESULTS)))
            if res is None:
                raise ToolError("This photo has not been analysed for visual search yet.")
            return {"total": res.total, "hits": [_hit(h) for h in res.hits]}

    @server.tool(annotations=READ)
    def list_albums(ctx: Context | None = None) -> list[dict[str, Any]]:
        """All albums, with how many photos each has. Smart albums fill themselves from a
        saved search."""
        with state.session_factory() as s:
            c = caller(s, ctx, "read")
            return [
                out.AlbumOut.of(x).model_dump(mode="json")
                for x in albums_service.list_albums(s, user=c.user)
            ]

    @server.tool(annotations=WRITE)
    def add_tags(asset_id: str, tags: list[str], ctx: Context | None = None) -> dict[str, Any]:
        """Add tags to a photo (needs a key with the write scope). Returns the tags that were
        new."""
        with state.session_factory() as s:
            c = caller(s, ctx, "write", Role.CONTRIBUTOR)
            a = asset_or_error(s, asset_id)
            added: list[str] = []
            try:
                for t in tags[:50]:
                    if annotations.add_tag(s, a.id, t, actor=c.actor):
                        added.append(t)
            except ValueError as e:
                s.rollback()
                raise ToolError(str(e)) from e
            s.commit()
            return {"asset_id": str(a.id), "added": added}

    @server.tool(annotations=WRITE)
    def create_album(
        name: str,
        description: str = "",
        asset_ids: list[str] | None = None,
        restricted: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create an album, optionally with photos in it (needs the write scope). A
        `restricted` album is seen only by you, admins and people you share it with."""
        with state.session_factory() as s:
            c = caller(s, ctx, "write", Role.CONTRIBUTOR)
            try:
                ids = [uuid.UUID(x) for x in asset_ids or []]
                album = albums_service.create_album(
                    s,
                    name,
                    description=description,
                    actor=c.actor,
                    user_id=c.user.id,
                    visibility="restricted" if restricted else "library",
                )
                added = albums_service.add_assets(s, album, ids, actor=c.actor) if ids else 0
            except ValueError as e:
                s.rollback()
                raise ToolError(str(e)) from e
            s.commit()
            return {"album_id": str(album.id), "name": album.name, "photos": added}

    @server.tool(annotations=WRITE)
    def start_export(
        name: str,
        asset_ids: list[str] | None = None,
        album_id: str | None = None,
        files: str = "original",
        blur_faces: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Start a zip export of photos (by id, or a whole album) with XMP sidecars, a CSV
        manifest and Dublin Core, packed as a BagIt bag. Needs the write scope. It builds in
        the background; the result has the REST URL to check and download it. Lines holding
        an IC or card number are always blacked out; `blur_faces` pixelates faces too."""
        with state.session_factory() as s:
            c = caller(s, ctx, "write", Role.CONTRIBUTOR)
            try:
                if album_id:
                    album = albums_service.get_visible(s, c.user, uuid.UUID(album_id))
                    if album is None:
                        raise ToolError(f"No album with id {album_id}.")
                    ids = albums_service.photo_ids(
                        s, state.settings, album, limit=exports.MAX_ASSETS
                    )
                else:
                    ids = [uuid.UUID(x) for x in asset_ids or []]
                e = exports.create_export(
                    s,
                    ids,
                    name=name,
                    files=files,
                    blur_faces=blur_faces,
                    actor=c.actor,
                    user=c.user,
                )
            except ValueError as err:
                s.rollback()
                raise ToolError(str(err)) from err
            s.commit()
            return {
                "export_id": str(e.id),
                "status": e.status,
                "photos": e.count,
                "status_url": f"{out.API}/exports/{e.id}",
                "download_url": f"{out.API}/exports/{e.id}/download",
            }

    return server


class HttpEndpoint:
    """ASGI endpoint for `/mcp`: refuses requests without a valid key (401) before they reach
    the MCP transport, then hands them to the SDK's session manager."""

    def __init__(self, state: AppState) -> None:
        self.state = state
        self.server = build_server(state)
        # Stateless JSON: each POST is answered on its own, so it works behind any proxy and
        # needs no sticky sessions. DNS-rebinding checks are off because every request must
        # carry a bearer key, which a rebinding page cannot get.
        self.server.streamable_http_app(
            streamable_http_path=PATH,
            json_response=True,
            stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self.manager = self.server.session_manager

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        secret = _bearer(headers)
        with self.state.session_factory() as s:
            ok = secret is not None and api_keys.authenticate(s, secret) is not None
        if not ok:
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"error":"An API key is required: Authorization: Bearer pa_..."}',
                }
            )
            return
        await self.manager.handle_request(scope, receive, send)
