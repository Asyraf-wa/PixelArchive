"""Serving stored files (renditions for the grid and viewer, originals for download).

Files are content-addressed, so a URL's bytes never change: the browser may cache them forever.
"""

import mimetypes
import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.app_state import AppState
from pixelarchive.db.models import Asset, FileRole
from pixelarchive.storage.local import LocalStorage
from pixelarchive.web.auth import UserDep

router = APIRouter(include_in_schema=False)

ROLES = {r.value for r in FileRole}
TYPES = {
    "avif": "image/avif",
    "jxl": "image/jxl",
    "heic": "image/heic",
    "heif": "image/heif",
    "webp": "image/webp",
}


def _content_type(fmt: str, key: str) -> str:
    return TYPES.get(fmt.lower()) or mimetypes.guess_type(key)[0] or "application/octet-stream"


@router.get("/media/{asset_id}/{role}")
def media(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: UserDep,
    asset_id: uuid.UUID,
    role: str,
    download: Annotated[bool, Query()] = False,
) -> Response:
    if role not in ROLES:
        raise HTTPException(404)
    asset = s.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404)
    return serve_file(request, state, asset, role, download=download)


def serve_file(
    request: Request, state: AppState, asset: Asset, role: str, *, download: bool = False
) -> Response:
    """The stored file `role` of `asset`, cacheable forever (shared with the REST API)."""
    f = asset.file(role) if role in ROLES else None
    if f is None:
        raise HTTPException(404)
    etag = f'"{f.sha256}"'
    headers = {
        "Cache-Control": "private, max-age=31536000, immutable",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    media_type = _content_type(f.format, f.storage_key)
    filename = None
    if download:
        stem = asset.original_filename.rsplit(".", 1)[0] or "image"
        ext = f.storage_key.rsplit(".", 1)[-1]
        filename = asset.original_filename if role == FileRole.ORIGINAL else f"{stem}.{ext}"
    store = state.storage
    if isinstance(store, LocalStorage):
        return FileResponse(
            store.local_path(f.storage_key),
            media_type=media_type,
            headers=headers,
            filename=filename,
            content_disposition_type="attachment",
        )
    if filename:
        headers["Content-Disposition"] = f"attachment; filename*=utf-8''{quote(filename)}"
    return StreamingResponse(store.open(f.storage_key), media_type=media_type, headers=headers)
