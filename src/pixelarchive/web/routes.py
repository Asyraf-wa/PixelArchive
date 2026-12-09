"""Server-rendered pages (Jinja2 + HTMX, see docs/DESIGN.md).

Routes only parse input, call a service and render (AGENTS.md); logic lives in `services/`.
"""

import shutil
import uuid
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Collection, FileRole, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.services import job_admin, library, users
from pixelarchive.services.ingest import Ingestor, IngestResult
from pixelarchive.services.stats import archive_stats
from pixelarchive.web import auth
from pixelarchive.web.auth import UserDep, verify_csrf
from pixelarchive.web.render import render

log = structlog.get_logger()
router = APIRouter(include_in_schema=False)

Csrf = Depends(verify_csrf)
Contributor = Annotated[User, Depends(auth.require(Role.CONTRIBUTOR))]
Curator = Annotated[User, Depends(auth.require(Role.CURATOR))]


def _redirect(url: str, request: Request | None = None) -> Response:
    if request is not None and request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _safe_next(target: str | None) -> str:
    # Only local paths: never redirect to another site after login.
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/photos"


# ---------- Sign in, first-run setup, sign out ----------


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, s: SessionDep, next: str | None = None) -> Response:
    if users.count_users(s) == 0:
        return _redirect("/setup")
    return render(request, "auth/login.html", {"next": _safe_next(next)})


@router.post("/login", dependencies=[Csrf])
def login(
    request: Request,
    s: SessionDep,
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/photos",
) -> Response:
    user = users.authenticate(s, email, password)
    if user is None:
        ctx = {"next": _safe_next(next), "email": email, "error": _("Wrong email or password.")}
        return render(request, "auth/login.html", ctx, status_code=401)
    s.commit()  # a password rehash may have happened
    auth.sign_in(request, user)
    auth.flash(request, _("Welcome back, %(name)s!", name=user.display_name.split()[0]))
    return _redirect(_safe_next(next))


@router.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request, s: SessionDep) -> Response:
    if users.count_users(s) > 0:
        return _redirect("/login")
    return render(request, "auth/setup.html")


@router.post("/setup", dependencies=[Csrf])
def setup(
    request: Request,
    s: SessionDep,
    name: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> Response:
    if users.count_users(s) > 0:
        return _redirect("/login")
    try:
        user = users.create_user(s, email, password, name=name, role=Role.ADMIN, actor="setup")
    except ValueError as e:
        ctx = {"name": name, "email": email, "error": _(str(e))}
        return render(request, "auth/setup.html", ctx, status_code=422)
    s.commit()
    auth.sign_in(request, user)
    auth.flash(request, _("Your archive is ready. Upload your first photos."))
    return _redirect("/upload")


@router.post("/logout", dependencies=[Csrf])
def logout(request: Request) -> Response:
    auth.sign_out(request)
    return _redirect("/login")


# ---------- Library ----------


@router.get("/")
def home() -> Response:
    return _redirect("/photos")


@router.get("/photos", response_class=HTMLResponse)
def photos(request: Request, s: SessionDep, user: UserDep, cursor: str | None = None) -> Response:
    page = library.page(s, cursor)
    ctx = {"page": page, "groups": _by_month(page.assets)}
    if request.headers.get("hx-request") and cursor:
        return render(request, "photos/_page.html", ctx, user=user)
    st = archive_stats(s)
    ctx["total"] = st.assets_by_status.get("ready", 0)
    ctx["pending"] = st.assets_by_status.get("ingesting", 0)
    ctx["failed"] = st.assets_by_status.get("failed", 0)
    return render(request, "photos/index.html", ctx, s=s, user=user)


def _by_month(assets: list) -> list[tuple[str, list]]:  # type: ignore[type-arg]
    groups: list[tuple[str, list]] = []  # type: ignore[type-arg]
    for a in assets:
        key = library.sort_key(a).strftime("%Y-%m")
        if not groups or groups[-1][0] != key:
            groups.append((key, []))
        groups[-1][1].append(a)
    return groups


@router.get("/photos/{asset_id}", response_class=HTMLResponse)
def viewer(request: Request, s: SessionDep, user: UserDep, asset_id: uuid.UUID) -> Response:
    asset = library.get_asset(s, asset_id)
    if asset is None:
        raise HTTPException(404, "Photo not found")
    newer, older = library.neighbours(s, asset)
    files = sorted((f for f in asset.files if f.trashed_at is None), key=lambda f: f.role)
    ctx = {
        "asset": asset,
        "meta": asset.meta,
        "files": files,
        "newer": newer,
        "older": older,
        "history": library.history(s, asset.id),
        "collection": s.get(Collection, asset.collection_id) if asset.collection_id else None,
        "has_access": asset.file(FileRole.ACCESS) is not None,
    }
    return render(request, "photos/viewer.html", ctx, s=s, user=user)


# ---------- Upload ----------


@router.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request, s: SessionDep, user: Contributor) -> Response:
    cols = list(s.scalars(select(Collection).order_by(Collection.name)))
    return render(request, "upload/index.html", {"collections": cols}, s=s, user=user)


@router.post("/upload", dependencies=[Csrf])
def upload(
    request: Request,
    state: StateDep,
    user: Contributor,
    files: list[UploadFile],
    collection: Annotated[str, Form()] = "",
) -> Response:
    collection_id = _parse_collection(state, collection)
    ingestor = Ingestor(state.session_factory, state.storage, state.settings)
    results: list[IngestResult] = []
    for up in files:
        results.append(_ingest_upload(ingestor, state.settings.work_dir, up, collection_id, user))
    return render(request, "upload/_results.html", {"results": results}, user=user)


def _parse_collection(state: StateDep, raw: str) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        cid = uuid.UUID(raw)
    except ValueError as e:
        raise HTTPException(422, "Unknown collection") from e
    with session_scope(state.session_factory) as s:
        if s.get(Collection, cid) is None:
            raise HTTPException(422, "Unknown collection")
    return cid


def _ingest_upload(
    ingestor: Ingestor, work_dir: Path, up: UploadFile, collection_id: uuid.UUID | None, user: User
) -> IngestResult:
    # Keep the uploaded name (it is the asset's original_filename) but never its directories.
    name = Path(up.filename or "upload").name.strip() or "upload"
    tmp = work_dir / "uploads" / uuid.uuid4().hex
    tmp.mkdir(parents=True, exist_ok=True)
    dest = tmp / name
    try:
        with dest.open("wb") as out:
            shutil.copyfileobj(up.file, out, length=1024 * 1024)
        return ingestor.ingest_file(dest, collection_id=collection_id, actor=auth.actor(user))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- System ----------


@router.get("/storage", response_class=HTMLResponse)
def storage(request: Request, s: SessionDep, user: UserDep) -> Response:
    st = archive_stats(s, with_collections=True)
    return render(request, "system/storage.html", {"st": st}, s=s, user=user)


@router.get("/jobs", response_class=HTMLResponse)
def jobs(request: Request, s: SessionDep, user: UserDep, problems: bool = False) -> Response:
    ctx = {
        "jobs": job_admin.recent_jobs(s, problems_only=problems),
        "problems": problems,
        "counts": archive_stats(s).jobs_by_status,
    }
    if request.headers.get("hx-request"):
        return render(request, "system/_jobs.html", ctx, user=user)
    return render(request, "system/jobs.html", ctx, s=s, user=user)


@router.post("/jobs/retry", dependencies=[Csrf])
def jobs_retry(request: Request, s: SessionDep, user: Curator) -> Response:
    n = job_admin.retry(s, job_admin.dead_job_ids(s), actor=auth.actor(user))
    s.commit()
    auth.flash(
        request,
        _("%(n)s jobs queued again.", n=n) if n else _("No failed jobs to retry."),
        "success" if n else "info",
    )
    return _redirect("/jobs?problems=1", request)
