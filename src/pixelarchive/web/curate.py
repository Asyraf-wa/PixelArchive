"""Curator tools: audit log, bulk tag and re-run AI, exports, re-index control."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from sqlalchemy import select

from pixelarchive.analysis.base import AnalyzerUnavailable
from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Collection, Export, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.i18n import ngettext
from pixelarchive.services import albums as albums_service
from pixelarchive.services import (
    analysis,
    annotations,
    audit_log,
    collections,
    exports,
    model_trial,
    reindex,
)
from pixelarchive.services.filters import Filters
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _back, _ids, _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Contributor = Annotated[User, Depends(auth.require(Role.CONTRIBUTOR))]
Curator = Annotated[User, Depends(auth.require(Role.CURATOR))]
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]


# ---------- audit log ----------


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, s: SessionDep, user: Admin, cursor: str | None = None) -> Response:
    f = audit_log.AuditFilters.from_query(request.query_params)
    page = audit_log.page(s, f, cursor)
    ctx: dict[str, Any] = {
        "page": page,
        "af": f,
        "names": audit_log.actor_names(s),
        "qs": f.to_query(),
    }
    if request.headers.get("hx-request") and cursor:
        return render(request, "system/_audit_rows.html", ctx, s=s, user=user)
    ctx["actions"] = audit_log.actions(s)
    return render(request, "system/audit.html", ctx, s=s, user=user)


@router.get("/audit.csv")
def audit_csv(request: Request, s: SessionDep, user: Admin) -> Response:
    f = audit_log.AuditFilters.from_query(request.query_params)
    return StreamingResponse(
        audit_log.csv_lines(s, f),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="pixelarchive-audit.csv"'},
    )


# ---------- bulk: tags and AI ----------


@router.post("/photos/tags/bulk", dependencies=[Csrf])
async def bulk_tag(request: Request, s: SessionDep, user: Contributor) -> Response:
    ids, form = await _ids(request)
    name = str(form.get("tag") or "")
    added = 0
    try:
        for i in ids:
            added += annotations.add_tag(s, i, name, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form), request)
    s.commit()
    auth.flash(
        request,
        ngettext("Tag added to %(num)s photo.", "Tag added to %(num)s photos.", added)
        if added
        else _("The selected photos already have that tag."),
        "success" if added else "info",
    )
    return _redirect(_back(form), request)


@router.post("/photos/tags/bulk-remove", dependencies=[Csrf])
async def bulk_untag(request: Request, s: SessionDep, user: Contributor) -> Response:
    ids, form = await _ids(request)
    name = str(form.get("tag") or "")
    removed = 0
    try:
        for i in ids:
            removed += annotations.remove_tag(s, i, name, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form), request)
    s.commit()
    auth.flash(
        request,
        ngettext("Tag removed from %(num)s photo.", "Tag removed from %(num)s photos.", removed)
        if removed
        else _("None of the selected photos has that tag."),
        "success" if removed else "info",
    )
    return _redirect(_back(form), request)


@router.post("/photos/collection", dependencies=[Csrf], response_model=None)
async def bulk_collection(request: Request, s: SessionDep, user: Admin) -> Response:
    """Move the selected photos to a collection, so its compression policy applies. A policy
    that deletes original pixels gets its own confirmation page first."""
    ids, form = await _ids(request)
    raw = str(form.get("collection") or "")
    target: Collection | None = None
    if raw != "none":
        try:
            target = s.get(Collection, uuid.UUID(raw))
        except ValueError:
            target = None
        if target is None:
            auth.flash(request, _("Choose a collection."), "warning")
            return _redirect(_back(form), request)
    confirmed = form.get("confirmed") == "1"
    settings = request.app.state.pixelarchive.settings
    try:
        n = collections.move_assets(
            s, ids, target, settings=settings, confirmed=confirmed, actor=auth.actor(user)
        )
    except ValueError:
        s.rollback()
        ctx = {
            "ids": ids,
            "target": target or collections.default_policy(s, settings),
            "next": _back(form),
            "trash_days": settings.compression.trash_days,
        }
        return render(request, "photos/move_confirm.html", ctx, s=s, user=user)
    s.commit()
    where = target.name if target else _("no collection")
    if n:
        auth.flash(
            request,
            ngettext(
                "%(num)s photo moved to %(where)s; it follows that policy now.",
                "%(num)s photos moved to %(where)s; they follow that policy now.",
                n,
                where=where,
            ),
        )
    else:
        auth.flash(request, _("The selected photos are already there."), "info")
    return _redirect(_back(form), request)


@router.post("/photos/reanalyze", dependencies=[Csrf])
async def bulk_reanalyze(
    request: Request, s: SessionDep, state: StateDep, user: Curator
) -> Response:
    ids, form = await _ids(request)
    module = str(form.get("module") or "")
    try:
        p = reindex.plan(s, state.settings, module, asset_ids=ids, which="all")
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form), request)
    reindex.start(s, state.settings, p, actor=auth.actor(user))
    s.commit()
    auth.flash(
        request,
        ngettext(
            "AI queued again for %(num)s photo.", "AI queued again for %(num)s photos.", p.to_run
        ),
    )
    return _redirect(_back(form), request)


# ---------- exports ----------


def _export_ctx(s: SessionDep, user: User, **extra: Any) -> dict[str, Any]:
    mine = None if auth.has_role(user, Role.ADMIN) else user
    return {"exports": exports.list_exports(s, mine), "keep_days": exports.KEEP_DAYS, **extra}


def _own_export(s: SessionDep, user: User, export_id: uuid.UUID) -> Export:
    e = s.get(Export, export_id)
    if e is None or (e.created_by != user.id and not auth.has_role(user, Role.ADMIN)):
        raise HTTPException(404, "Export not found")
    return e


@router.get("/exports", response_class=HTMLResponse)
def exports_page(request: Request, s: SessionDep, user: Contributor) -> Response:
    return render(request, "curate/exports.html", _export_ctx(s, user), s=s, user=user)


@router.post("/exports", dependencies=[Csrf])
async def exports_create(
    request: Request, s: SessionDep, state: StateDep, user: Contributor
) -> Response:
    ids, form = await _ids(request)
    album_id = str(form.get("album_id") or "")
    if not ids and album_id:
        try:
            album = albums_service.get_visible(s, user, uuid.UUID(album_id))
        except ValueError:
            album = None
        if album is None:
            raise HTTPException(404, "Album not found")
        ids = albums_service.photo_ids(s, state.settings, album, limit=exports.MAX_ASSETS)
    # The full form sends "options"; the bulk bar's quick export uses the defaults.
    full = form.get("options") == "1"
    name = str(form.get("name") or "") or _("Export")
    try:
        e = exports.create_export(
            s,
            ids,
            name=name,
            files=str(form.get("files") or "original"),
            xmp=form.get("xmp") == "1" if full else True,
            bagit=form.get("bagit") == "1" if full else True,
            hide_ids=form.get("hide_ids") == "1" if full else True,
            blur_faces=form.get("blur_faces") == "1",
            actor=auth.actor(user),
            user=user,
        )
    except ValueError as err:
        s.rollback()
        auth.flash(request, _(str(err)), "warning")
        return _redirect(_back(form), request)
    s.commit()
    auth.flash(
        request,
        ngettext(
            "Export of %(num)s photo started. It appears here when ready.",
            "Export of %(num)s photos started. It appears here when ready.",
            e.count,
        ),
    )
    return _redirect("/exports", request)


@router.get("/exports/{export_id}/download")
def exports_download(
    s: SessionDep, state: StateDep, user: Contributor, export_id: uuid.UUID
) -> Response:
    e = _own_export(s, user, export_id)
    path = exports.zip_path(state.settings, e.id)
    if e.status != "ready" or not path.exists():
        raise HTTPException(404, "Export not ready")
    filename = f"{e.name}.zip"
    return FileResponse(path, media_type="application/zip", filename=filename)


@router.post("/exports/{export_id}/delete", dependencies=[Csrf])
def exports_delete(
    request: Request, s: SessionDep, state: StateDep, user: Contributor, export_id: uuid.UUID
) -> Response:
    e = _own_export(s, user, export_id)
    exports.delete_export(s, state.settings, e, actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Export deleted. The photos in the library are not affected."))
    return _redirect("/exports", request)


# ---------- re-index ----------


def _reindex_ctx(s: SessionDep, state: StateDep, user: User, **extra: Any) -> dict[str, Any]:
    modules = []
    for m in analysis.MODULES:
        try:
            a = analysis.make_analyzer(state.settings, m)
            modules.append((m, a.model, analysis.version(state.settings, a)))
        except AnalyzerUnavailable:  # extra not installed: not offered
            continue
    return {
        "modules": modules,
        "albums": albums_service.list_albums(s, user=user, manual_only=True),
        "collections": list(s.scalars(select(Collection).order_by(Collection.name))),
        "search_max": reindex.SEARCH_SCOPE,
        "trial_modules": model_trial.MODULES,
        "trial_samples": model_trial.SAMPLES,
        **extra,
    }


# The fields the form shows itself; any other filter (camera, place, ...) comes from a link on
# the Photos or Search page and is carried along as a hidden field.
SCOPE_FIELDS = {"album", "collection", "from", "to"}


def _scope(s: SessionDep, user: User, params: Any) -> tuple[Filters, str]:
    """The filters and search text that choose the photos, from a query string or a form."""
    f = Filters.from_query({k: str(params.get(k) or "") for k in params})
    if f.trash:
        f = Filters.from_query({**f.to_query(), "trash": ""})  # never re-run AI on the trash
    if not albums_service.check_filters(s, user, f):
        raise HTTPException(404, "Album not found")
    return f, " ".join(str(params.get("q") or "").split())[:500]


def _which(raw: object) -> reindex.Which:
    return "all" if raw == "all" else "outdated"


@router.get("/reindex", response_class=HTMLResponse)
def reindex_page(request: Request, s: SessionDep, state: StateDep, user: Curator) -> Response:
    params = request.query_params
    f, q = _scope(s, user, params)
    module = params.get("module") or None
    which = _which(params.get("which"))
    form = {"module": module, "which": which, "q": q}
    extra = {k: v for k, v in f.to_query().items() if k not in SCOPE_FIELDS}
    ctx = _reindex_ctx(s, state, user, form=form, f=f, extra_filters=extra)
    if module:
        try:
            ctx["plan"] = reindex.plan(s, state.settings, module, filters=f, which=which, query=q)
        except ValueError as e:
            ctx["error"] = _(str(e))
    return render(request, "system/reindex.html", ctx, s=s, user=user)


@router.post("/reindex", dependencies=[Csrf])
async def reindex_start(
    request: Request, s: SessionDep, state: StateDep, user: Curator
) -> Response:
    form = await request.form()
    f, q = _scope(s, user, form)
    try:
        p = reindex.plan(
            s,
            state.settings,
            str(form.get("module") or ""),
            filters=f,
            which=_which(form.get("which")),
            query=q,
        )
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect("/reindex", request)
    jobs = reindex.start(s, state.settings, p, actor=auth.actor(user))
    s.commit()
    auth.flash(
        request,
        ngettext(
            "%(num)s photo queued for analysis. Follow it under Jobs.",
            "%(num)s photos queued for analysis. Follow it under Jobs.",
            p.to_run,
        )
        if jobs
        else _("Nothing to do: every photo in scope is up to date."),
        "success" if jobs else "info",
    )
    return _redirect("/jobs" if jobs else "/reindex", request)


@router.post("/reindex/trial", dependencies=[Csrf])
async def reindex_trial(
    request: Request, s: SessionDep, state: StateDep, user: Curator
) -> Response:
    """Run the configured model on a few photos of the scope, to compare before re-indexing."""
    form = await request.form()
    f, q = _scope(s, user, form)
    try:
        p = reindex.plan(
            s,
            state.settings,
            str(form.get("module") or ""),
            filters=f,
            which=_which(form.get("which")),
            query=q,
        )
        job_id = model_trial.start(s, state.settings, p, actor=auth.actor(user))
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect("/reindex", request)
    s.commit()
    return _redirect(f"/reindex/trial/{job_id}", request)


@router.get("/reindex/trial/{job_id}", response_class=HTMLResponse)
def reindex_trial_page(
    request: Request, s: SessionDep, user: Curator, job_id: uuid.UUID
) -> Response:
    v = model_trial.view(s, job_id)
    if v is None:
        raise HTTPException(404, "Trial not found")
    template = "system/_trial.html" if request.headers.get("hx-request") else "system/trial.html"
    return render(request, template, {"v": v}, s=s, user=user)
