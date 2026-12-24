"""Collection policy in the web UI (admins): how each collection is compressed and whether
originals are kept, and applying a changed policy to photos already there (ADR 0014)."""

import uuid
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.app_state import AppState
from pixelarchive.db.models import Asset, Collection, CompressionMode, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.i18n import ngettext
from pixelarchive.services import collections as collections_service
from pixelarchive.services import compare, renditions, stats, trial
from pixelarchive.services.collections import Policy
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]
DEFAULT = "default"
MODES = [m.value for m in CompressionMode]


def _policy(s: SessionDep, state: AppState, key: str) -> Policy:
    """The collection with this id, or for "default" the policy of photos in none."""
    if key == DEFAULT:
        return collections_service.default_policy(s, state.settings)
    try:
        c = s.get(Collection, uuid.UUID(key))
    except ValueError:
        c = None
    if c is None:
        raise HTTPException(404, "Collection not found")
    return c


def _url(c: Policy) -> str:
    return f"/storage/collections/{c.id or DEFAULT}"


def _threshold(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return -1.0  # out of range: the service explains


def _max_edge(raw: Any) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return -1  # not offered: the service explains


def _applied(request: Request, n: int) -> None:
    auth.flash(
        request,
        ngettext(
            "Saved. %(num)s photo will follow the new policy shortly.",
            "Saved. %(num)s photos will follow the new policy shortly.",
            n,
        ),
    )


@router.get("/storage/collections/{key}", response_class=HTMLResponse)
def collection_page(
    request: Request, s: SessionDep, state: StateDep, user: Admin, key: str
) -> Response:
    c = _policy(s, state, key)
    ctx = {
        "c": c,
        "sizes": stats.example_sizes(),
        "trash_days": state.settings.compression.trash_days,
        "photos": s.scalar(select(func.count()).where(Asset.collection_id == c.id)) or 0,
        "projections": stats.projections(
            s,
            c.id,
            mode=c.compression_mode,
            remove_originals=c.remove_originals,
            max_edge=c.max_edge,
        ),
        "max_edges": collections_service.MAX_EDGES,
    }
    return render(request, "system/collection.html", ctx, s=s, user=user)


@router.post("/storage/collections/{key}", dependencies=[Csrf])
async def collection_save(
    request: Request, s: SessionDep, state: StateDep, user: Admin, key: str
) -> Response:
    c = _policy(s, state, key)
    form = await request.form()
    try:
        if isinstance(c, Collection):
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
                max_edge=_max_edge(form.get("max_edge")),
            )
        else:
            changed = collections_service.set_default_policy(
                s,
                state.settings,
                mode=str(form.get("mode") or ""),
                remove_originals=form.get("remove_originals") == "1",
                quality_threshold=_threshold(form.get("quality_threshold")),
                max_edge=_max_edge(form.get("max_edge")),
                confirmed=form.get("confirm") == "1",
                actor=auth.actor(user),
            )
    except ValueError as err:
        s.rollback()
        auth.flash(request, _(str(err)), "warning")
        return _redirect(_url(c), request)
    s.flush()
    target = c if isinstance(c, Collection) else None
    n = 0
    # Unchanged is fine for the default: it may have been set from the command line.
    if (changed or target is None) and form.get("apply") == "1":
        n = collections_service.apply_policy(s, target, actor=auth.actor(user))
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
    edge = _max_edge(form.get("max_edge"))
    name = " ".join(str(form.get("name") or "").split())[:200]
    try:
        if not name:
            raise ValueError(_("Give the collection a name."))
        if mode not in MODES:
            raise ValueError(_("Choose a compression mode."))
        if collections_service.deletes_pixels(mode, remove) and form.get("confirm") != "1":
            # Shrinking with originals removed is covered too: it needs a lossy mode.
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
            max_edge=edge,
        )
    except ValueError as err:
        s.rollback()
        auth.flash(request, _(str(err)), "warning")
        return _redirect("/storage", request)
    s.commit()
    auth.flash(request, _("Collection created: choose it when you upload."))
    return _redirect(_url(c), request)


def _free_slug(s: SessionDep, slug: str) -> str:
    from sqlalchemy import select

    taken = set(s.scalars(select(Collection.slug).where(Collection.slug.startswith(slug))))
    candidate, n = slug, 1
    while candidate in taken:
        n += 1
        candidate = f"{slug}-{n}"
    return candidate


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


# ---------- preview a policy on sample photos (ADR 0018) ----------


def _trial_params(request: Request) -> tuple[str, int | None, float | None]:
    q = request.query_params
    mode = q.get("mode", "")
    if mode not in MODES:
        raise HTTPException(422, "Unknown compression mode")
    edge = _max_edge(q.get("max_edge"))
    if edge is not None and edge not in collections_service.MAX_EDGES:
        raise HTTPException(422, "Unknown size")
    threshold = _threshold(q.get("quality_threshold"))
    if threshold is not None and not 0 <= threshold <= 100:
        threshold = None
    if mode == CompressionMode.ARCHIVAL:
        edge, threshold = None, None
    return mode, edge, threshold


def _trial_qs(mode: str, edge: int | None, threshold: float | None) -> str:
    return urlencode(
        {
            "mode": mode,
            "max_edge": edge or "",
            "quality_threshold": f"{threshold:g}" if threshold is not None else "",
        }
    )


def _sample(s: SessionDep, c: Policy, asset_id: uuid.UUID) -> Asset:
    asset = s.get(Asset, asset_id)
    if asset is None or asset.collection_id != c.id or not trial.has_source(asset):
        raise HTTPException(404, "Photo not found")
    return asset


def _original_url(c: Policy, a: Asset, qs: str) -> str:
    if (a.format or "").lower() in trial.VIEWABLE:
        return f"/media/{a.id}/original"
    return f"{_url(c)}/preview/{a.id}/original?{qs}"


@router.get("/storage/collections/{key}/preview", response_class=HTMLResponse)
def preview_page(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: Admin,
    key: str,
    sample: int = 0,
) -> Response:
    c = _policy(s, state, key)
    mode, edge, threshold = _trial_params(request)
    qs = _trial_qs(mode, edge, threshold)
    found = trial.samples(s, c.id)
    ctx: dict[str, Any] = {
        "trial": {
            "collection": c,
            "mode": mode,
            "max_edge": edge,
            "samples": found,
            "sample": min(max(sample, 0), max(len(found) - 1, 0)),
            "qs": qs,
        },
        "photos": [],
        "dropped": False,
        "same_shape": True,
        "max": compare.MAX,
    }
    if found:
        a = found[ctx["trial"]["sample"]]
        base = f"{_url(c)}/preview/{a.id}"
        photos = [
            compare.Photo(a, _original_url(c, a, qs), None, _("Original"), f"/photos/{a.id}"),
            compare.Photo(
                a, f"{base}/proposed?{qs}", None, _("With this policy"), f"/photos/{a.id}"
            ),
        ]
        ctx.update(
            photos=photos,
            photos_json=compare.photos_json(photos),
            measures_url=f"{_url(c)}/preview/summary?{qs}",
        )
    return render(request, "photos/compare.html", ctx, s=s, user=user)


@router.get("/storage/collections/{key}/preview/summary", response_class=HTMLResponse)
def preview_summary(
    request: Request, s: SessionDep, state: StateDep, user: Admin, key: str
) -> Response:
    c = _policy(s, state, key)
    mode, edge, threshold = _trial_params(request)
    rows = []
    for a in trial.samples(s, c.id):
        try:
            result, _folder = trial.run_trial(
                state.storage, state.settings, a, mode=mode, max_edge=edge, threshold=threshold
            )
        except ValueError:
            continue
        rows.append((a, result))
    before, after = trial.describe([r for _a, r in rows])
    ctx = {"rows": rows, "before": before, "after": after, "mode": mode, "max_edge": edge}
    return render(request, "system/_preview_summary.html", ctx, s=s, user=user)


@router.get("/storage/collections/{key}/preview/{asset_id}/{which}")
def preview_image(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: Admin,
    key: str,
    asset_id: uuid.UUID,
    which: str,
) -> Response:
    if which not in ("original", "proposed"):
        raise HTTPException(404)
    c = _policy(s, state, key)
    a = _sample(s, c, asset_id)
    mode, edge, threshold = _trial_params(request)
    try:
        _result, folder = trial.run_trial(
            state.storage, state.settings, a, mode=mode, max_edge=edge, threshold=threshold
        )
    except ValueError as e:
        raise HTTPException(404, "The original cannot be read") from e
    path = trial.proposed_png(folder) if which == "proposed" else None
    path = path or trial.original_png(folder)
    if path is None:  # left as it is, in a format the browser shows: the original itself
        return RedirectResponse(f"/media/{a.id}/original", status_code=307)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private"})
