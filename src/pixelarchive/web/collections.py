"""Collection policy in the web UI (admins): how each collection is compressed and whether
originals are kept, and applying a changed policy to photos already there (ADR 0014)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Asset, Collection, CompressionMode, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.i18n import ngettext
from pixelarchive.services import collections as collections_service
from pixelarchive.services import renditions, stats
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]
MODES = [m.value for m in CompressionMode]


def _collection(s: SessionDep, collection_id: uuid.UUID) -> Collection:
    c = s.get(Collection, collection_id)
    if c is None:
        raise HTTPException(404, "Collection not found")
    return c


def _threshold(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return -1.0  # out of range: the service explains


def _applied(request: Request, n: int) -> None:
    auth.flash(
        request,
        ngettext(
            "Saved. %(num)s photo will follow the new policy shortly.",
            "Saved. %(num)s photos will follow the new policy shortly.",
            n,
        ),
    )


@router.get("/storage/collections/{collection_id}", response_class=HTMLResponse)
def collection_page(
    request: Request, s: SessionDep, state: StateDep, user: Admin, collection_id: uuid.UUID
) -> Response:
    c = _collection(s, collection_id)
    ctx = {
        "c": c,
        "modes": MODES,
        "trash_days": state.settings.compression.trash_days,
        "photos": s.scalar(select(func.count()).where(Asset.collection_id == c.id)) or 0,
        "projections": stats.projections(
            s, c.id, mode=c.compression_mode, remove_originals=c.remove_originals
        ),
    }
    return render(request, "system/collection.html", ctx, s=s, user=user)


@router.post("/storage/collections/{collection_id}", dependencies=[Csrf])
async def collection_save(
    request: Request, s: SessionDep, user: Admin, collection_id: uuid.UUID
) -> Response:
    c = _collection(s, collection_id)
    form = await request.form()
    try:
        changed = collections_service.update_policy(
            s,
            c,
            name=str(form.get("name") or ""),
            description=str(form.get("description") or ""),
            mode=str(form.get("mode") or ""),
            remove_originals=form.get("remove_originals") == "1",
            quality_threshold=_threshold(form.get("quality_threshold")),
            confirmed=form.get("confirm") == "1",
            actor=auth.actor(user),
        )
    except ValueError as err:
        s.rollback()
        auth.flash(request, _(str(err)), "warning")
        return _redirect(f"/storage/collections/{c.id}", request)
    n = 0
    if changed and form.get("apply") == "1":
        n = collections_service.apply_policy(s, c, actor=auth.actor(user))
    s.commit()
    if n:
        _applied(request, n)
    else:
        auth.flash(request, _("Saved."))
    return _redirect("/storage", request)


@router.post("/storage/collections", dependencies=[Csrf])
async def collection_create(request: Request, s: SessionDep, user: Admin) -> Response:
    form = await request.form()
    mode = str(form.get("mode") or CompressionMode.ARCHIVAL)
    remove = form.get("remove_originals") == "1"
    name = " ".join(str(form.get("name") or "").split())[:200]
    try:
        if not name:
            raise ValueError(_("Give the collection a name."))
        if mode not in MODES:
            raise ValueError(_("Choose a compression mode."))
        if collections_service.deletes_pixels(mode, remove) and form.get("confirm") != "1":
            raise ValueError(
                _("Confirm that originals in this collection may be deleted for good.")
            )
        c = collections_service.create_collection(
            s,
            name,
            actor=auth.actor(user),
            mode=CompressionMode(mode),
            remove_originals=remove,
            slug=_free_slug(s, collections_service.slugify(name)),
        )
    except ValueError as err:
        s.rollback()
        auth.flash(request, str(err), "warning")
        return _redirect("/storage", request)
    s.commit()
    auth.flash(request, _("Collection created: choose it when you upload."))
    return _redirect(f"/storage/collections/{c.id}", request)


def _free_slug(s: SessionDep, slug: str) -> str:
    from sqlalchemy import select

    taken = set(s.scalars(select(Collection.slug).where(Collection.slug.startswith(slug))))
    candidate, n = slug, 1
    while candidate in taken:
        n += 1
        candidate = f"{slug}-{n}"
    return candidate


@router.post("/storage/default/apply", dependencies=[Csrf])
async def default_apply(request: Request, s: SessionDep, user: Admin) -> Response:
    n = collections_service.apply_policy(s, None, actor=auth.actor(user))
    s.commit()
    _applied(request, n)
    return _redirect("/storage", request)


@router.post("/storage/renditions", dependencies=[Csrf])
async def renditions_refresh(
    request: Request, s: SessionDep, state: StateDep, user: Admin
) -> Response:
    n = renditions.refresh(s, state.settings.media, actor=auth.actor(user))
    s.commit()
    auth.flash(
        request,
        ngettext(
            "%(num)s photo's previews will be rebuilt shortly.",
            "%(num)s photos' previews will be rebuilt shortly.",
            n,
        ),
    )
    return _redirect("/storage", request)
