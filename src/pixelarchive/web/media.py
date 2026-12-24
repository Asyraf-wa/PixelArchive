"""Serving stored files (renditions for the grid and viewer, originals for download).

Files are content-addressed, so a URL's bytes never change: the browser may cache them forever.
"""

import mimetypes
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.app_state import AppState
from pixelarchive.db.models import Asset, FileRole
from pixelarchive.media.convert import FORMATS, MEDIA_TYPES
from pixelarchive.media.tools import MediaError
from pixelarchive.services import convert, trash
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


@router.get("/media/{asset_id}/convert/{fmt}")
def media_converted(
    s: SessionDep, state: StateDep, user: UserDep, asset_id: uuid.UUID, fmt: str
) -> Response:
    """Download the photo as JPEG or WebP, for programs that cannot open JPEG XL."""
    asset = s.get(Asset, asset_id)
    if asset is None or fmt not in FORMATS:
        raise HTTPException(404)
    try:
        made = convert.as_format(state.storage, state.settings, asset, fmt)
    except (ValueError, MediaError) as e:
        raise HTTPException(422, "This photo cannot be converted.") from e
    stem = asset.original_filename.rsplit(".", 1)[0] or "image"
    name = quote(f"{stem}.{made.extension}")
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Disposition": f"attachment; filename*=utf-8''{name}",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(made.data, media_type=MEDIA_TYPES[made.format], headers=headers)


def _rebuilt_original(
    request: Request, state: AppState, asset: Asset, *, download: bool
) -> Response:
    """The original JPEG, rebuilt byte for byte from the archival JPEG XL (the original was
    removed once that was proven, ADR 0014). Same bytes, so the same ETag as before."""
    etag = f'"{asset.sha256_original}"'
    headers = {
        "Cache-Control": "private, max-age=31536000, immutable",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    work = Path(tempfile.mkdtemp(prefix="pxa-original-"))
    try:
        path = trash.rebuild_into(state.storage, state.settings, asset, work)
    except (ValueError, MediaError) as e:
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(404, "The original cannot be rebuilt") from e
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers=headers,
        filename=asset.original_filename if download else None,
        content_disposition_type="attachment",
        background=BackgroundTask(shutil.rmtree, work, ignore_errors=True),
    )


def serve_file(
    request: Request, state: AppState, asset: Asset, role: str, *, download: bool = False
) -> Response:
    """The stored file `role` of `asset`, cacheable forever (shared with the REST API)."""
    f = asset.file(role) if role in ROLES else None
    if f is None and role == FileRole.ORIGINAL and trash.rebuildable(asset) is not None:
        return _rebuilt_original(request, state, asset, download=download)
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
