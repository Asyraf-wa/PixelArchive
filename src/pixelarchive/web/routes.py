"""Server-rendered pages (Jinja2 + HTMX, see docs/DESIGN.md).

Routes only parse input, call a service and render (AGENTS.md); logic lives in `services/`.
"""

import shutil
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Asset,
    AssetStatus,
    Collection,
    FileRole,
    Role,
    User,
)
from pixelarchive.i18n import N_, current_locale, ngettext
from pixelarchive.i18n import gettext as _
from pixelarchive.media.pixels import thumbnail_pixels
from pixelarchive.services import albums as albums_service
from pixelarchive.services import (
    analysis,
    annotations,
    backup,
    duplicates,
    invites,
    job_admin,
    library,
    logins,
    mail,
    sensitive,
    users,
)
from pixelarchive.services import assets as assets_service
from pixelarchive.services import concepts as concepts_service
from pixelarchive.services import events as events_service
from pixelarchive.services import filters as filters_service
from pixelarchive.services import quality as quality_service
from pixelarchive.services import shares as shares_service
from pixelarchive.services import trash as trash_service
from pixelarchive.services.collections import MAX_EDGES, default_policy
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor, IngestResult
from pixelarchive.services.search import hybrid
from pixelarchive.services.stats import archive_stats, example_sizes
from pixelarchive.web import auth
from pixelarchive.web.auth import UserDep, verify_csrf
from pixelarchive.web.render import render

log = structlog.get_logger()
router = APIRouter(include_in_schema=False)

Csrf = Depends(verify_csrf)
Contributor = Annotated[User, Depends(auth.require(Role.CONTRIBUTOR))]
Curator = Annotated[User, Depends(auth.require(Role.CURATOR))]
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]


def _redirect(url: str, request: Request | None = None) -> Response:
    if request is not None and request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _safe_next(target: str | None) -> str:
    # Only local paths: never redirect to another site after login.
    # Browsers read "/\\host" like "//host", so a backslash is refused too.
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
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
    state: StateDep,
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/photos",
) -> Response:
    ctx = {"next": _safe_next(next), "email": email}
    try:
        user = logins.sign_in(
            s,
            state.settings,
            email,
            password,
            address=auth.client_address(request),
            device=request.cookies.get(auth.DEVICE_COOKIE),
        )
    except logins.TooManyTries as e:
        r = render(request, "auth/login.html", {**ctx, "error": _(str(e))}, status_code=429)
        r.headers["Retry-After"] = str(int(logins.WINDOW))
        return r
    s.commit()  # a password rehash, or a limit reached
    if user is None:
        ctx["error"] = _("Wrong email or password.")
        return render(request, "auth/login.html", ctx, status_code=401)
    auth.sign_in(request, user)
    auth.flash(request, _("Welcome back, %(name)s!", name=user.display_name.split()[0]))
    done = _redirect(_safe_next(next))
    auth.remember_device(done, state.settings, user)
    return done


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


def _filters(request: Request, s: SessionDep, user: User) -> Filters:
    f = Filters.from_query(request.query_params)
    if not albums_service.check_filters(s, user, f):
        raise HTTPException(404, "Album not found")  # same answer as a missing album
    return f


@router.get("/photos", response_class=HTMLResponse)
def photos(request: Request, s: SessionDep, user: UserDep, cursor: str | None = None) -> Response:
    f = _filters(request, s, user)
    page = library.page(s, cursor, f)
    ctx: dict[str, Any] = {
        "page": page,
        "groups": _by_month(page.assets),
        "f": f,
        # Selection only helps users who can act on it (add to album, trash).
        "selectable": auth.has_role(user, Role.CONTRIBUTOR) and not f.trash,
    }
    if request.headers.get("hx-request") and cursor:
        return render(request, "photos/_page.html", ctx, user=user)
    st = archive_stats(s)
    facets = filters_service.facets(s)
    album = albums_service.get_visible(s, user, f.album) if f.album else None
    if album is not None and album.smart:
        return _redirect(albums_service.smart_url(album))
    smart = _smart_album(s, request, user)
    shown = album or smart
    ctx.update(
        album=album,
        smart=smart,
        album_can_edit=album is not None and albums_service.can_edit(s, user, album),
        album_can_manage=shown is not None and albums_service.can_manage(user, shown),
        albums=_manual_albums(s, user),
        ai_modules=[
            m
            for m in analysis.MODULES
            if analysis.installed(request.app.state.pixelarchive.settings, m)
        ],
        concepts=concepts_service.list_all(s) if auth.has_role(user, Role.CURATOR) else [],
        move_collections=(
            list(s.scalars(select(Collection).order_by(Collection.name)))
            if auth.has_role(user, Role.ADMIN)
            else []
        ),
        default_policy=default_policy(s, request.app.state.pixelarchive.settings),
        total=library.count(s, f),
        pending=st.assets_by_status.get("ingesting", 0),
        failed=st.assets_by_status.get("failed", 0),
        facets=facets,
        collection_names={str(cid): name for cid, name, _ in facets.collections},
        person_name=_person_name(s, f),
        **_event_ctx(request, s, f),
    )
    return render(request, "photos/index.html", ctx, s=s, user=user)


def _viewer_faces(s: SessionDep, asset_id: uuid.UUID) -> list[dict[str, Any]]:
    """Faces in the photo for the viewer: box in %, and who it is if anyone knows."""
    from pixelarchive.services import people

    out = []
    for face, person in people.faces_in(s, asset_id):
        x, y, w, h = (round(v * 100, 2) for v in face.bbox)
        out.append({"face": face, "person": person, "x": x, "y": y, "w": w, "h": h})
    return out


def _people_names(s: SessionDep) -> list[str]:
    from pixelarchive.services import filters as filters_service

    return [name for _, name, _ in filters_service.named_people(s)]


def _event_ctx(request: Request, s: SessionDep, f: Filters) -> dict[str, Any]:
    """What the grid shows above the photos of an event."""
    event = events_service.get(s, f.event) if f.event else None
    if event is None:
        return {"event": None}
    settings, lang = request.app.state.pixelarchive.settings, current_locale.get()
    return {
        "event": events_service.rows_for(s, settings, [event], lang)[0],
        "event_summary": events_service.summary(s, event, lang),
        "event_others": events_service.rows_for(
            s, settings, events_service.neighbours(s, event), lang
        ),
    }


def _viewer_event(request: Request, s: SessionDep, asset_id: uuid.UUID) -> Any:
    event = events_service.event_of(s, asset_id)
    if event is None:
        return None
    settings = request.app.state.pixelarchive.settings
    return events_service.rows_for(s, settings, [event], current_locale.get())[0]


def _person_name(s: SessionDep, f: Filters) -> str | None:
    from pixelarchive.services import people

    p = people.get(s, f.person) if f.person else None
    return p.name if p is not None else None


def _by_month(assets: list[Asset]) -> list[tuple[str, list[Asset]]]:
    groups: list[tuple[str, list[Asset]]] = []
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
    f = _filters(request, s, user)
    if asset.status == AssetStatus.TRASHED and not f.trash:
        f = replace(f, trash=True)  # browse among trashed photos when viewing one
    newer, older = library.neighbours(s, asset, f)
    files = sorted((x for x in asset.files if x.trashed_at is None), key=lambda x: x.role)
    ctx = {
        "asset": asset,
        "meta": asset.meta,
        "files": files,
        "original_rebuilt": trash_service.rebuildable(asset) is not None,
        "newer": newer,
        "older": older,
        "f": f,
        "history": library.history(s, asset.id),
        "collection": s.get(Collection, asset.collection_id) if asset.collection_id else None,
        "has_access": asset.file(FileRole.ACCESS) is not None,
        "event": _viewer_event(request, s, asset.id),
        "in_albums": albums_service.albums_of(s, asset.id, user),
        "albums": _manual_albums(s, user),
        "notes": (notes := annotations.for_asset(s, asset.id, current_locale.get())),
        "faces": (faces := _viewer_faces(s, asset.id)),
        "people_names": _people_names(s) if faces else [],
        "sensitive_labels": sensitive.LABELS,
        "id_card": sensitive.is_card([b.label for b in notes.text]),
        "quality": (q := quality_service.current(s, [asset.id]).get(asset.id)),
        "quality_level": quality_service.label(q.score) if q else None,
    }
    return render(request, "photos/viewer.html", ctx, s=s, user=user)


def _ready_asset(s: SessionDep, asset_id: uuid.UUID) -> Asset:
    asset = s.get(Asset, asset_id)
    if asset is None or asset.status != AssetStatus.READY:
        raise HTTPException(404, "Photo not found")
    return asset


@router.post("/photos/{asset_id}/caption", dependencies=[Csrf])
async def photo_caption(
    request: Request, s: SessionDep, user: Contributor, asset_id: uuid.UUID
) -> Response:
    asset = _ready_asset(s, asset_id)
    form = await request.form()
    try:
        annotations.set_caption(
            s,
            asset.id,
            kind=str(form.get("kind") or "short"),
            lang=current_locale.get(),
            text=str(form.get("text") or ""),
            actor=auth.actor(user),
        )
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form, f"/photos/{asset.id}"), request)
    s.commit()
    auth.flash(request, _("Caption saved."))
    return _redirect(_back(form, f"/photos/{asset.id}"), request)


@router.post("/photos/{asset_id}/tags", dependencies=[Csrf])
async def photo_tag_add(
    request: Request, s: SessionDep, user: Contributor, asset_id: uuid.UUID
) -> Response:
    asset = _ready_asset(s, asset_id)
    form = await request.form()
    try:
        added = annotations.add_tag(
            s, asset.id, str(form.get("name") or ""), actor=auth.actor(user)
        )
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form, f"/photos/{asset.id}"), request)
    s.commit()
    if not added:
        auth.flash(request, _("The photo already has that tag."), "info")
    return _redirect(_back(form, f"/photos/{asset.id}"), request)


@router.post("/photos/{asset_id}/tags/remove", dependencies=[Csrf])
async def photo_tag_remove(
    request: Request, s: SessionDep, user: Contributor, asset_id: uuid.UUID
) -> Response:
    asset = _ready_asset(s, asset_id)
    form = await request.form()
    try:
        annotations.remove_tag(s, asset.id, str(form.get("name") or ""), actor=auth.actor(user))
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
    s.commit()
    return _redirect(_back(form, f"/photos/{asset.id}"), request)


@router.post("/photos/{asset_id}/restore", dependencies=[Csrf])
def restore(request: Request, s: SessionDep, user: Curator, asset_id: uuid.UUID) -> Response:
    if assets_service.restore_asset(s, asset_id, actor=auth.actor(user)):
        s.commit()
        auth.flash(request, _("Photo restored to the library."))
    return _redirect(f"/photos/{asset_id}", request)


@router.get("/timeline", response_class=HTMLResponse)
def timeline(request: Request, s: SessionDep, user: UserDep) -> Response:
    f = _filters(request, s, user)
    months = library.months(s, f)
    years: list[tuple[str, list[library.Month]]] = []
    for m in months:
        if not years or years[-1][0] != m.key[:4]:
            years.append((m.key[:4], []))
        years[-1][1].append(m)
    ctx = {"years": years, "f": f, "total": sum(m.count for m in months)}
    return render(request, "photos/timeline.html", ctx, s=s, user=user)


@router.get("/map", response_class=HTMLResponse)
def map_page(request: Request, s: SessionDep, state: StateDep, user: UserDep) -> Response:
    f = _filters(request, s, user)
    ctx = {"f": f, "map": state.settings.map, "with_gps": library.count(s, replace(f, gps=True))}
    return render(request, "photos/map.html", ctx, s=s, user=user)


@router.get("/map/points.json")
def map_points(request: Request, s: SessionDep, user: UserDep) -> JSONResponse:
    points = library.map_points(s, _filters(request, s, user).without("bbox"))
    return JSONResponse({"points": points, "limit": library.MAP_POINTS_MAX})


async def _ids(request: Request) -> tuple[list[uuid.UUID], Any]:
    form = await request.form()
    try:
        ids = [uuid.UUID(str(v)) for v in form.getlist("ids")]
    except ValueError as e:
        raise HTTPException(422, "Bad photo id") from e
    return ids, form


def _back(form: Any, fallback: str = "/photos") -> str:
    target = str(form.get("next") or "")
    return _safe_next(target) if target else fallback


@router.post("/photos/trash", dependencies=[Csrf])
async def photos_trash(request: Request, s: SessionDep, user: Curator) -> Response:
    ids, form = await _ids(request)
    n = assets_service.trash_assets(s, ids, actor=auth.actor(user), reason="removed in the web UI")
    s.commit()
    auth.flash(
        request,
        ngettext("%(num)s photo moved to the trash.", "%(num)s photos moved to the trash.", n),
    )
    return _redirect(_back(form), request)


# ---------- Albums ----------


@router.get("/albums", response_class=HTMLResponse)
def albums_page(request: Request, s: SessionDep, user: UserDep) -> Response:
    ctx = {"albums": albums_service.list_albums(s, user=user)}
    return render(request, "albums/index.html", ctx, s=s, user=user)


@router.post("/albums", dependencies=[Csrf])
def albums_create(
    request: Request,
    s: SessionDep,
    user: Contributor,
    name: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    visibility: Annotated[str, Form()] = "library",
) -> Response:
    try:
        album = albums_service.create_album(
            s,
            name,
            description=description,
            actor=auth.actor(user),
            user_id=user.id,
            visibility=visibility,
        )
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect("/albums", request)
    s.commit()
    auth.flash(request, _("Album created. Select photos in the grid to add them."))
    return _redirect(f"/photos?album={album.id}", request)


@router.get("/albums/{album_id}")
def album_page(s: SessionDep, user: UserDep, album_id: uuid.UUID) -> Response:
    album = _album(s, user, album_id)
    if album.smart:
        return _redirect(albums_service.smart_url(album))
    return _redirect(f"/photos?album={album_id}")


@router.post("/albums/smart", dependencies=[Csrf])
async def albums_create_smart(request: Request, s: SessionDep, user: Contributor) -> Response:
    form = await request.form()
    # The search's filters come as one query string, parsed like any page's filters.
    rules = Filters.from_query(dict(parse_qsl(str(form.get("rules") or "").lstrip("?"))))
    try:
        album = albums_service.create_smart_album(
            s,
            str(form.get("name") or ""),
            query=str(form.get("q") or ""),
            filters=rules,
            actor=auth.actor(user),
            user_id=user.id,
            visibility=str(form.get("visibility") or "library"),
        )
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form, "/albums"), request)
    s.commit()
    auth.flash(request, _("Smart album saved. It updates itself as photos are added."))
    return _redirect(albums_service.smart_url(album), request)


def _manual_albums(s: SessionDep, user: User) -> list[albums_service.AlbumSummary]:
    """Albums a person can add photos to (only shown to contributors)."""
    if not auth.has_role(user, Role.CONTRIBUTOR):
        return []
    return albums_service.list_albums(s, user=user, manual_only=True, editable=True)


def _smart_album(s: SessionDep, request: Request, user: User) -> Any:
    """The smart album this page was opened from (`?smart=<id>`), if any."""
    raw = request.query_params.get("smart")
    try:
        album = albums_service.get_visible(s, user, uuid.UUID(raw)) if raw else None
    except ValueError:
        return None
    return album if album is not None and album.smart else None


def _album(s: SessionDep, user: User, album_id: uuid.UUID, need: str = "view") -> Any:
    """The album if `user` may `need` it ("view", "edit" or "manage"); 404 when it is hidden."""
    album = albums_service.get_visible(s, user, album_id)
    if album is None:
        raise HTTPException(404, "Album not found")
    if need == "edit" and not albums_service.can_edit(s, user, album):
        raise HTTPException(403, "You cannot change this album.")
    if need == "manage" and not albums_service.can_manage(user, album):
        raise HTTPException(403, "Only the album's owner or an admin can do this.")
    return album


@router.post("/albums/{album_id}/edit", dependencies=[Csrf])
def albums_edit(
    request: Request,
    s: SessionDep,
    user: Contributor,
    album_id: uuid.UUID,
    name: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
) -> Response:
    album = _album(s, user, album_id, "edit")
    try:
        albums_service.update_album(
            s, album, name=name, description=description, actor=auth.actor(user)
        )
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(f"/photos?album={album_id}", request)
    s.commit()
    auth.flash(request, _("Album saved."))
    return _redirect(f"/photos?album={album_id}", request)


@router.post("/albums/{album_id}/delete", dependencies=[Csrf])
def albums_delete(
    request: Request, s: SessionDep, user: Contributor, album_id: uuid.UUID
) -> Response:
    albums_service.delete_album(s, _album(s, user, album_id, "manage"), actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Album deleted. Its photos are still in the library."))
    return _redirect("/albums", request)


@router.get("/albums/{album_id}/sharing", response_class=HTMLResponse)
def album_sharing(
    request: Request, s: SessionDep, user: Contributor, album_id: uuid.UUID
) -> Response:
    album = _album(s, user, album_id, "manage")
    owner = users.get_user(s, album.created_by) if album.created_by else None
    ctx = {
        "album": album,
        "owner": owner,
        "shares": albums_service.shares(s, album),
        "links": [
            {"link": x, "state": shares_service.state(x), "url": f"{request.base_url}s/{x.token}"}
            for x in shares_service.list_links(s, album_id=album.id)
        ],
        "back": albums_service.smart_url(album) if album.smart else f"/photos?album={album.id}",
    }
    return render(request, "albums/sharing.html", ctx, s=s, user=user)


@router.post("/albums/{album_id}/visibility", dependencies=[Csrf])
def album_visibility(
    request: Request,
    s: SessionDep,
    user: Contributor,
    album_id: uuid.UUID,
    visibility: Annotated[str, Form()] = "",
) -> Response:
    album = _album(s, user, album_id, "manage")
    try:
        changed = albums_service.set_visibility(s, album, visibility, actor=auth.actor(user))
    except ValueError as e:
        auth.flash(request, _(str(e)), "warning")
        return _redirect(f"/albums/{album_id}/sharing", request)
    s.commit()
    if changed:
        auth.flash(
            request,
            _("Only you, admins and the people below can see this album now.")
            if album.restricted
            else _("Everyone who can sign in can see this album now."),
        )
    return _redirect(f"/albums/{album_id}/sharing", request)


@router.post("/albums/{album_id}/share", dependencies=[Csrf])
def album_share(
    request: Request,
    s: SessionDep,
    user: Contributor,
    album_id: uuid.UUID,
    email: Annotated[str, Form()] = "",
    level: Annotated[str, Form()] = "view",
) -> Response:
    album = _album(s, user, album_id, "manage")
    try:
        target = albums_service.share_by_email(s, album, email, level, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(f"/albums/{album_id}/sharing", request)
    s.commit()
    auth.flash(request, _("Shared with %(email)s.", email=target.email))
    return _redirect(f"/albums/{album_id}/sharing", request)


@router.post("/albums/{album_id}/unshare", dependencies=[Csrf])
def album_unshare(
    request: Request,
    s: SessionDep,
    user: Contributor,
    album_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Form()],
) -> Response:
    album = _album(s, user, album_id, "manage")
    if albums_service.unshare(s, album, user_id, actor=auth.actor(user)):
        s.commit()
        auth.flash(request, _("Access removed."))
    return _redirect(f"/albums/{album_id}/sharing", request)


@router.post("/albums/add", dependencies=[Csrf])
async def albums_add(request: Request, s: SessionDep, user: Contributor) -> Response:
    ids, form = await _ids(request)
    new_name = str(form.get("new_album") or "").strip()
    try:
        if new_name:
            album = albums_service.create_album(
                s, new_name, actor=auth.actor(user), user_id=user.id
            )
        else:
            album = _album(s, user, uuid.UUID(str(form.get("album") or "")), "edit")
    except ValueError:
        auth.flash(request, _("Choose an album or type a name for a new one."), "warning")
        return _redirect(_back(form), request)
    try:
        n = albums_service.add_assets(s, album, ids, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form), request)
    s.commit()
    auth.flash(
        request,
        ngettext(
            "%(num)s photo added to %(album)s.",
            "%(num)s photos added to %(album)s.",
            n,
            album=album.name,
        ),
    )
    return _redirect(_back(form), request)


@router.post("/albums/{album_id}/remove", dependencies=[Csrf])
async def albums_remove(
    request: Request, s: SessionDep, user: Contributor, album_id: uuid.UUID
) -> Response:
    ids, form = await _ids(request)
    n = albums_service.remove_assets(
        s, _album(s, user, album_id, "edit"), ids, actor=auth.actor(user)
    )
    s.commit()
    auth.flash(
        request,
        ngettext(
            "%(num)s photo removed from the album.", "%(num)s photos removed from the album.", n
        ),
    )
    return _redirect(_back(form, f"/photos?album={album_id}"), request)


# ---------- Search ----------

SEARCH_PAGE = 60
MAX_SEARCH_IMAGE = 30 * 1024 * 1024


def _search_ctx(
    request: Request, f: Filters, res: hybrid.Results | None, offset: int, **extra: Any
) -> dict[str, Any]:
    next_url = None
    if res is not None and res.total > offset + SEARCH_PAGE:
        params = {k: v for k, v in request.query_params.items() if k != "offset"}
        next_url = "/search?" + urlencode({**params, "offset": offset + SEARCH_PAGE})
    return {
        "f": f,
        "q": request.query_params.get("q", "").strip(),
        "res": res,
        "next_url": next_url,
        "person_name": None,
        **extra,
    }


@router.get("/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: UserDep,
    q: str = "",
    like: uuid.UUID | None = None,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
) -> Response:
    f = _filters(request, s, user)
    q = q.strip()[:300]
    res: hybrid.Results | None = None
    like_asset = None
    not_ready = False
    if like is not None:
        like_asset = library.get_asset(s, like)
        if like_asset is None:
            raise HTTPException(404, "Photo not found")
        res = hybrid.similar(s, state.settings, like, f, offset=offset, limit=SEARCH_PAGE)
        not_ready = res is None
    elif q:
        res = hybrid.search(s, state.settings, q, f, offset=offset, limit=SEARCH_PAGE)
    ctx = _search_ctx(
        request,
        f,
        res,
        offset,
        person_name=_person_name(s, f),
        like=like_asset,
        not_ready=not_ready,
        smart=(smart := _smart_album(s, request, user)),
        album_can_manage=smart is not None and albums_service.can_manage(user, smart),
    )
    return render(request, "search/index.html", ctx, s=s, user=user)


@router.post("/search/image", dependencies=[Csrf])
def search_image(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: UserDep,
    image: UploadFile,
) -> Response:
    """Search with a picture. The upload is only read in memory, never stored."""
    data = image.file.read(MAX_SEARCH_IMAGE + 1)
    error = None
    res = None
    if len(data) > MAX_SEARCH_IMAGE:
        error = _("That picture is too large to search with (30 MB at most).")
    else:
        try:
            pixels = thumbnail_pixels(data)
        except ValueError:
            error = _("That file is not a picture this archive can read.")
        else:
            res = hybrid.by_image(s, state.settings, pixels, limit=SEARCH_PAGE)
            if res is None:
                error = _("Searching with a picture needs the AI module (the ai extra).")
    ctx = _search_ctx(request, Filters(), res, 0, by_image=True, error=error)
    return render(
        request, "search/index.html", ctx, s=s, user=user, status_code=422 if error else 200
    )


# ---------- Curate ----------


@router.get("/duplicates", response_class=HTMLResponse)
def duplicates_page(request: Request, s: SessionDep, state: StateDep, user: UserDep) -> Response:
    groups = duplicates.review_groups(s, model=analysis.embed_model(state.settings))
    return render(request, "curate/duplicates.html", {"groups": groups}, s=s, user=user)


@router.post("/duplicates/decide", dependencies=[Csrf])
async def duplicates_decide(
    request: Request, s: SessionDep, state: StateDep, user: Curator
) -> Response:
    form = await request.form()
    try:
        ids = [uuid.UUID(str(v)) for v in form.getlist("ids")]
        keep = [uuid.UUID(str(v)) for v in form.getlist("keep")]
        if form.get("keep_all"):
            keep = ids
    except ValueError as e:
        raise HTTPException(422, "Bad photo id") from e
    try:
        n = duplicates.decide(
            s, ids, keep=keep, actor=auth.actor(user), model=analysis.embed_model(state.settings)
        )
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect("/duplicates", request)
    s.commit()
    if n:
        auth.flash(
            request,
            ngettext("%(num)s photo moved to the trash.", "%(num)s photos moved to the trash.", n),
        )
    else:
        auth.flash(request, _("Kept all photos in this group."))
    return _redirect("/duplicates", request)


# ---------- Upload ----------


@router.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request, s: SessionDep, user: Contributor) -> Response:
    cols = list(s.scalars(select(Collection).order_by(Collection.name)))
    ctx = {
        "collections": cols,
        "albums": _manual_albums(s, user),
        "default_policy": default_policy(s, request.app.state.pixelarchive.settings),
    }
    return render(request, "upload/index.html", ctx, s=s, user=user)


@router.post("/upload", dependencies=[Csrf])
def upload(
    request: Request,
    state: StateDep,
    user: Contributor,
    files: list[UploadFile],
    collection: Annotated[str, Form()] = "",
    album: Annotated[str, Form()] = "",
    new_album: Annotated[str, Form()] = "",
) -> Response:
    collection_id = _parse_collection(state, collection)
    # Check the album before storing anything, so a bad choice wastes no upload.
    with session_scope(state.session_factory) as s:
        try:
            target = albums_service.upload_album(s, user, album, new_album)
        except ValueError as e:
            refused = {"results": [], "album_error": _(str(e))}
            return render(request, "upload/_results.html", refused, user=user)
    ingestor = Ingestor(state.session_factory, state.storage, state.settings)
    results: list[IngestResult] = []
    for up in files:
        if not up.filename:  # a file input left empty (e.g. the camera button) sends a blank part
            continue
        results.append(_ingest_upload(ingestor, state.settings.work_dir, up, collection_id, user))
    ctx: dict[str, Any] = {"results": results}
    if target is not None:
        ids = [r.asset_id for r in results if r.asset_id and r.status in ("new", "duplicate")]
        with session_scope(state.session_factory) as s:
            added = albums_service.add_uploaded(s, user, target, ids, actor=auth.actor(user))
            if added is not None:
                ctx["album"] = added[0]
                ctx["album_message"] = ngettext(
                    "%(num)s photo added to %(album)s.",
                    "%(num)s photos added to %(album)s.",
                    added[1],
                    album=added[0].name,
                )
            # The picker comes back with the album chosen, so the next batch goes there too
            # (and a new album is not made twice).
            ctx["albums"] = _manual_albums(s, user)
            ctx["album_chosen"] = str(added[0].id) if added else album
    return render(request, "upload/_results.html", ctx, user=user)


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
def storage(request: Request, s: SessionDep, state: StateDep, user: UserDep) -> Response:
    st = archive_stats(s, with_collections=True, default=default_policy(s, state.settings))
    from pixelarchive.services import renditions

    ctx = {
        "st": st,
        "sizes": example_sizes(),
        "max_edges": MAX_EDGES,
        "stale": renditions.stale(s, state.settings.media),
        "media": state.settings.media,
        "backup": backup.status(s),
        "backup_cfg": state.settings.backup,
    }
    return render(request, "system/storage.html", ctx, s=s, user=user)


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


# ---------- Account and users ----------


@router.get("/account", response_class=HTMLResponse)
def account(request: Request, s: SessionDep, user: UserDep) -> Response:
    return render(request, "system/account.html", {}, s=s, user=user)


@router.post("/account/password", dependencies=[Csrf])
def account_password(
    request: Request,
    s: SessionDep,
    user: UserDep,
    current: Annotated[str, Form()] = "",
    new: Annotated[str, Form()] = "",
    confirm: Annotated[str, Form()] = "",
) -> Response:
    try:
        if new != confirm:
            raise ValueError(N_("The new passwords do not match."))
        logins.change_password(s, user, current, new)
    except ValueError as e:
        s.rollback()
        ctx = {"error": _(str(e))}
        return render(request, "system/account.html", ctx, s=s, user=user, status_code=422)
    s.commit()
    auth.sign_in(request, user)  # this browser stays, the others are signed out
    auth.flash(request, _("Password changed. You are signed out everywhere else."))
    return _redirect("/account", request)


def _users_context(request: Request, s: SessionDep) -> dict[str, Any]:
    settings = request.app.state.pixelarchive.settings
    base = str(request.base_url)
    rows = [
        {"invite": i, "usable": invites.usable(s, i), "url": invites.link(settings, i, base)}
        for i in invites.list_open(s)
    ]
    return {
        "users": users.list_users(s),
        "roles": list(Role),
        "invites": rows,
        "invite_days": invites.EXPIRES_DAYS,
        "mail_on": mail.enabled(settings),
    }


@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request, s: SessionDep, user: Admin) -> Response:
    ctx = _users_context(request, s)
    return render(request, "system/users.html", ctx, s=s, user=user)


@router.post("/users", dependencies=[Csrf])
def users_create(
    request: Request,
    s: SessionDep,
    user: Admin,
    name: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = Role.VIEWER,
) -> Response:
    try:
        new = users.create_user(
            s, email, password, name=name, role=_role(role), actor=auth.actor(user)
        )
    except ValueError as e:
        s.rollback()
        ctx = {
            **_users_context(request, s),
            "error": _(str(e)),
            "form": {"name": name, "email": email, "role": role},
        }
        return render(request, "system/users.html", ctx, s=s, user=user, status_code=422)
    s.commit()
    auth.flash(
        request,
        _(
            "Account created for %(email)s. Give them the password in person or by phone.",
            email=new.email,
        ),
    )
    return _redirect("/users", request)


def _role(raw: str) -> Role:
    try:
        return Role(raw)
    except ValueError as e:
        raise HTTPException(422, "Unknown role") from e


def _target(s: SessionDep, user_id: uuid.UUID) -> User:
    target = users.find_user(s, user_id)
    if target is None:
        raise HTTPException(404, "User not found")
    return target


@router.post("/users/{user_id}/role", dependencies=[Csrf])
def users_role(
    request: Request,
    s: SessionDep,
    user: Admin,
    user_id: uuid.UUID,
    role: Annotated[str, Form()] = "",
) -> Response:
    new_role = _role(role)
    try:
        users.set_role(s, _target(s, user_id), new_role, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect("/users", request)
    s.commit()
    auth.flash(request, _("Role changed."))
    return _redirect("/users", request)


@router.post("/users/{user_id}/active", dependencies=[Csrf])
def users_active(
    request: Request,
    s: SessionDep,
    user: Admin,
    user_id: uuid.UUID,
    active: Annotated[bool, Form()] = False,
) -> Response:
    try:
        users.set_active(s, _target(s, user_id), active, actor=auth.actor(user), by=user)
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect("/users", request)
    s.commit()
    auth.flash(request, _("Account reactivated.") if active else _("Account deactivated."))
    return _redirect("/users", request)
