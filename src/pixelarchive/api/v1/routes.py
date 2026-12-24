"""REST API v1. Thin: parse input, call a service, shape the output (AGENTS.md)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.api.v1 import schemas as out
from pixelarchive.api.v1.auth import AdminKey, CuratorKey, Reader, Writer
from pixelarchive.db.models import Album, Asset, AssetStatus, Concept, Export, Person, Role, Webhook
from pixelarchive.services import albums as albums_service
from pixelarchive.services import (
    annotations,
    api_keys,
    audit_log,
    chat,
    concepts,
    exports,
    library,
    people,
    reindex,
    webhooks,
)
from pixelarchive.services import assets as assets_service
from pixelarchive.services import events as events_service
from pixelarchive.services import quality as quality_service
from pixelarchive.services.api_keys import Caller
from pixelarchive.services.filters import Filters
from pixelarchive.services.search import hybrid
from pixelarchive.web.media import serve_file

router = APIRouter(prefix="/api/v1")
MAX_LIMIT = 200


def _bad(e: ValueError) -> HTTPException:
    return HTTPException(422, str(e))


def filters(
    s: SessionDep,
    caller: Reader,
    year: Annotated[int | None, Query(ge=1800, le=2200)] = None,
    month: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}$")] = None,
    date_from: Annotated[str | None, Query(alias="from", description="YYYY-MM-DD")] = None,
    date_to: Annotated[str | None, Query(alias="to", description="YYYY-MM-DD")] = None,
    camera: str | None = None,
    orientation: Annotated[str | None, Query(pattern="^(landscape|portrait|square)$")] = None,
    mp: Annotated[float | None, Query(ge=0, description="Minimum megapixels")] = None,
    format: str | None = None,
    collection: uuid.UUID | None = None,
    album: uuid.UUID | None = None,
    gps: Annotated[bool | None, Query(description="Only photos with (or without) GPS")] = None,
    country: str | None = None,
    city: str | None = None,
    bbox: Annotated[str | None, Query(description="south,west,north,east")] = None,
    quality: Annotated[str | None, Query(pattern="^(good|low)$")] = None,
    text: Annotated[bool | None, Query(description="Only photos with (or without) text")] = None,
    person: Annotated[
        uuid.UUID | None, Query(description="Only photos showing this person")
    ] = None,
    event: Annotated[uuid.UUID | None, Query(description="Only photos of this event")] = None,
    trash: Annotated[bool, Query(description="The trash instead of the library (Curator)")] = False,
) -> Filters:
    if trash and not caller.at_least(Role.CURATOR):
        raise HTTPException(403, "Only curators can see the trash.")
    raw: dict[str, Any] = {
        "year": year,
        "month": month,
        "from": date_from,
        "to": date_to,
        "camera": camera,
        "orientation": orientation,
        "mp": mp,
        "format": format,
        "collection": collection,
        "album": album,
        "gps": None if gps is None else ("1" if gps else "0"),
        "country": country,
        "city": city,
        "bbox": bbox,
        "quality": quality,
        "text": None if text is None else ("1" if text else "0"),
        "person": str(person) if person else None,
        "event": event,
        "trash": "1" if trash else None,
    }
    f = Filters.from_query({k: str(v) for k, v in raw.items() if v is not None})
    if not albums_service.check_filters(s, caller.user, f):
        raise HTTPException(404, "Album not found.")
    return f


def _asset(s: SessionDep, asset_id: uuid.UUID, caller: Caller, *, ready: bool = False) -> Asset:
    """The photo, if this caller may see it: library photos for everyone, trashed ones for
    curators (unless `ready`, for actions that only make sense on library photos)."""
    a = s.get(Asset, asset_id)
    visible = a is not None and (
        a.status == AssetStatus.READY
        or (not ready and a.status == AssetStatus.TRASHED and caller.at_least(Role.CURATOR))
    )
    if a is None or not visible:
        raise HTTPException(404, "Photo not found.")
    return a


# ---------- me & keys ----------


@router.get("/me", response_model=out.Me, tags=["account"])
def me(caller: Reader) -> out.Me:
    u = caller.user
    return out.Me(
        id=u.id,
        email=u.email,
        name=u.display_name,
        role=u.role,
        key=caller.key.prefix,
        scopes=sorted(api_keys.effective_scopes(u, caller.key.scopes), key=api_keys.SCOPES.index),
    )


@router.get("/keys", response_model=list[out.KeyOut], tags=["account"])
def keys(s: SessionDep, caller: Reader) -> list[out.KeyOut]:
    """Your API keys (secrets are never shown again)."""
    return [out.KeyOut.of(k) for k in api_keys.list_keys(s, caller.user)]


@router.delete("/keys/{key_id}", status_code=204, tags=["account"])
def revoke_key(s: SessionDep, caller: Reader, key_id: uuid.UUID) -> Response:
    if not api_keys.revoke(s, key_id, by=caller.user, actor=caller.actor):
        raise HTTPException(404, "Key not found.")
    s.commit()
    return Response(status_code=204)


# ---------- assets ----------


@router.get("/assets", response_model=out.AssetPage, tags=["assets"])
def list_assets(
    s: SessionDep,
    caller: Reader,
    f: Annotated[Filters, Depends(filters)],
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 60,
) -> out.AssetPage:
    """Photos, newest first. Pass `next_cursor` back as `cursor` for the next page."""
    page = library.page(s, cursor, f, size=limit)
    return out.AssetPage(
        items=[out.AssetOut.of(a) for a in page.assets],
        total=library.count(s, f),
        next_cursor=page.next_cursor,
    )


@router.get("/assets/{asset_id}", response_model=out.AssetDetail, tags=["assets"])
def get_asset(
    s: SessionDep,
    caller: Reader,
    asset_id: uuid.UUID,
    lang: Annotated[str, Query(pattern="^(en|ms)$")] = "en",
) -> out.AssetDetail:
    """A photo with its metadata, files, captions, tags, objects, albums and quality."""
    a = _asset(s, asset_id, caller)
    q = quality_service.current(s, [a.id]).get(a.id)
    faces = [
        out.FaceRef(
            box=tuple(round(v * 100, 2) for v in f.bbox),
            person_id=p.id if p else None,
            name=p.name if p else None,
        )
        for f, p in people.faces_in(s, a.id)
    ]
    return out.AssetDetail.build(
        a,
        annotations.for_asset(s, a.id, lang),
        albums_service.albums_of(s, a.id, caller.user),
        round(q.score, 3) if q else None,
        faces,
    )


@router.get("/assets/{asset_id}/media/{role}", tags=["assets"])
def asset_media(
    request: Request,
    s: SessionDep,
    state: StateDep,
    caller: Reader,
    asset_id: uuid.UUID,
    role: str,
    download: bool = False,
) -> Response:
    """A stored file: `thumb_s`, `thumb_m`, `access` (viewer size), `original`, `archival`
    (JPEG XL), `derivative` or `xmp` (metadata sidecar). Add `download=true` for a file name."""
    return serve_file(request, state, _asset(s, asset_id, caller), role, download=download)


@router.get("/assets/{asset_id}/similar", response_model=out.SearchOut, tags=["search"])
def similar(
    s: SessionDep,
    state: StateDep,
    caller: Reader,
    asset_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> out.SearchOut:
    """Photos that look like this one."""
    a = _asset(s, asset_id, caller, ready=True)
    res = hybrid.similar(s, state.settings, a.id, offset=offset, limit=limit)
    if res is None:
        raise HTTPException(409, "This photo has no embedding yet (visual search off or pending).")
    return out.SearchOut(items=[out.HitOut.of(h) for h in res.hits], total=res.total, visual=True)


@router.post("/assets/{asset_id}/tags", response_model=out.Changed, tags=["assets"])
def add_tag(s: SessionDep, caller: Writer, asset_id: uuid.UUID, body: out.TagIn) -> out.Changed:
    """Add a tag (stored as a person's tag; AI never removes it)."""
    a = _asset(s, asset_id, caller, ready=True)
    try:
        changed = annotations.add_tag(s, a.id, body.name, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.Changed(changed=changed)


@router.delete("/assets/{asset_id}/tags/{name}", response_model=out.Changed, tags=["assets"])
def remove_tag(s: SessionDep, caller: Writer, asset_id: uuid.UUID, name: str) -> out.Changed:
    """Remove a tag. An AI tag is hidden (a person's "no"), not deleted."""
    a = _asset(s, asset_id, caller, ready=True)
    try:
        changed = annotations.remove_tag(s, a.id, name, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.Changed(changed=changed)


@router.put("/assets/{asset_id}/caption", response_model=out.Changed, tags=["assets"])
def set_caption(
    s: SessionDep, caller: Writer, asset_id: uuid.UUID, body: out.CaptionIn
) -> out.Changed:
    """Write a caption (wins over the AI caption). Empty text removes yours."""
    a = _asset(s, asset_id, caller, ready=True)
    try:
        annotations.set_caption(
            s, a.id, kind=body.kind, lang=body.lang, text=body.text, actor=caller.actor
        )
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.Changed(changed=True)


@router.post("/assets/trash", response_model=out.Count, tags=["assets"])
def trash(s: SessionDep, caller: CuratorKey, body: out.AssetIds) -> out.Count:
    """Move photos to the trash (Curator). They can be restored until the trash is emptied."""
    n = assets_service.trash_assets(s, body.ids, actor=caller.actor, reason="removed via API")
    s.commit()
    return out.Count(count=n)


@router.post("/assets/{asset_id}/restore", response_model=out.Changed, tags=["assets"])
def restore(s: SessionDep, caller: CuratorKey, asset_id: uuid.UUID) -> out.Changed:
    changed = assets_service.restore_asset(s, asset_id, actor=caller.actor)
    s.commit()
    return out.Changed(changed=changed)


# ---------- search ----------


@router.get("/search", response_model=out.SearchOut, tags=["search"])
def search(
    s: SessionDep,
    state: StateDep,
    caller: Reader,
    f: Annotated[Filters, Depends(filters)],
    q: Annotated[str, Query(min_length=1, max_length=500, description="Words, English or Malay")],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> out.SearchOut:
    """Hybrid search: words (file name, captions, tags, places, …) plus visual similarity.
    Every hit says why it matched."""
    res = hybrid.search(s, state.settings, q, f, offset=offset, limit=limit)
    return out.SearchOut(
        items=[out.HitOut.of(h) for h in res.hits], total=res.total, visual=res.visual
    )


@router.post(
    "/chat",
    response_model=out.ChatOut,
    tags=["search"],
    responses={404: {"description": "Chat is not set up"}, 502: {"description": "Model error"}},
)
def chat_ask(s: SessionDep, state: StateDep, caller: Reader, body: out.ChatIn) -> out.ChatOut:
    """Ask in plain words (ADR 0011). A language model turns the question into search words
    and filters; the search runs here. Only the question leaves the server."""
    if not chat.enabled(state.settings):
        raise HTTPException(404, "Chat is not set up on this server.")
    turns = [chat.Turn(t.question, t.arguments) for t in body.history]
    try:
        a = chat.answer(s, state.settings, body.question, turns)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except chat.ChatError as e:
        raise HTTPException(502, str(e)) from e
    it = a.interpretation
    return out.ChatOut(
        explanation=it.explanation,
        query=it.query,
        filters=it.filters.to_query(),
        unmatched=it.unmatched,
        arguments=it.arguments,
        link=it.link,
        items=[out.AssetOut.of(x) for x in a.assets],
        total=a.total,
    )


# ---------- people (ADR 0012: names and boxes only; no face vectors or crops) ----------


def _person(s: SessionDep, person_id: uuid.UUID) -> Person:
    p = people.get(s, person_id)
    if p is None:
        raise HTTPException(404, "Person not found.")
    return p


def _person_out(s: SessionDep, p: Person) -> out.PersonOut:
    rows = {r.person.id: r for r in people.list_people(s, hidden=p.hidden)}
    r = rows.get(p.id)
    return out.PersonOut(
        id=p.id,
        name=p.name,
        hidden=p.hidden,
        photos=r.photos if r else 0,
        faces=r.faces if r else 0,
    )


@router.get("/people", response_model=list[out.PersonOut], tags=["people"])
def list_people(
    s: SessionDep, caller: Reader, hidden: Annotated[bool, Query()] = False
) -> list[out.PersonOut]:
    """People found by the faces module, named first. Photos of one person:
    `GET /assets?person={id}`."""
    return [
        out.PersonOut(
            id=r.person.id,
            name=r.person.name,
            hidden=r.person.hidden,
            photos=r.photos,
            faces=r.faces,
        )
        for r in people.list_people(s, hidden=hidden)
    ]


@router.get("/people/{person_id}", response_model=out.PersonOut, tags=["people"])
def get_person(s: SessionDep, caller: Reader, person_id: uuid.UUID) -> out.PersonOut:
    return _person_out(s, _person(s, person_id))


@router.patch("/people/{person_id}", response_model=out.PersonOut, tags=["people"])
def update_person(
    s: SessionDep, caller: Writer, person_id: uuid.UUID, body: out.PersonIn
) -> out.PersonOut:
    """Name a person (empty string clears it) or hide them from People and search."""
    p = _person(s, person_id)
    if body.name is not None:
        people.rename(s, p, body.name, actor=caller.actor)
    if body.hidden is not None:
        people.set_hidden(s, p, body.hidden, actor=caller.actor)
    s.commit()
    return _person_out(s, p)


@router.post("/people/{person_id}/merge", response_model=out.PersonOut, tags=["people"])
def merge_people(
    s: SessionDep, caller: Writer, person_id: uuid.UUID, body: out.MergeIn
) -> out.PersonOut:
    """Move every face of `people` into this person and remove them."""
    p = _person(s, person_id)
    others = [o for pid in body.people if (o := people.get(s, pid)) is not None]
    try:
        people.merge(s, p, others, actor=caller.actor)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    s.commit()
    return _person_out(s, p)


# ---------- events ----------


@router.get("/events", response_model=list[out.EventOut], tags=["events"])
def list_events(
    s: SessionDep,
    state: StateDep,
    caller: Reader,
    page: Annotated[int, Query(ge=1, description="60 events a page")] = 1,
    hidden: Annotated[bool, Query()] = False,
) -> list[out.EventOut]:
    """Photos grouped by time and place, newest first. Photos of one event:
    `GET /assets?event={id}`."""
    rows = events_service.list_events(s, state.settings, "en", hidden=hidden, page=page)
    return [
        out.EventOut(
            id=r.event.id,
            title=r.title,
            name=r.event.name,
            description=r.event.description,
            starts_at=r.event.starts_at,
            ends_at=r.event.ends_at,
            city=r.event.city,
            country=r.event.country,
            topics=r.topics,
            photos=r.photos,
            hidden=r.event.hidden,
        )
        for r in rows
    ]


# ---------- albums ----------


def _album(s: SessionDep, caller: Caller, album_id: uuid.UUID, need: str = "view") -> Album:
    """The album if the caller may `need` it; 404 when it is hidden from them (ADR 0010)."""
    album = albums_service.get_visible(s, caller.user, album_id)
    if album is None:
        raise HTTPException(404, "Album not found.")
    if need == "edit" and not albums_service.can_edit(s, caller.user, album):
        raise HTTPException(403, "You cannot change this album.")
    if need == "manage" and not albums_service.can_manage(caller.user, album):
        raise HTTPException(403, "Only the album's owner or an admin can do this.")
    return album


@router.get("/albums", response_model=list[out.AlbumOut], tags=["albums"])
def list_albums(s: SessionDep, caller: Reader) -> list[out.AlbumOut]:
    return [out.AlbumOut.of(a) for a in albums_service.list_albums(s, user=caller.user)]


@router.get("/albums/{album_id}", response_model=out.AlbumOut, tags=["albums"])
def get_album(s: SessionDep, caller: Reader, album_id: uuid.UUID) -> out.AlbumOut:
    """An album. List its photos with `GET /assets?album=<id>` (manual albums) or, for smart
    albums, with their `query` and `filters`."""
    return _summary(s, _album(s, caller, album_id))


def _summary(s: SessionDep, album: Album) -> out.AlbumOut:
    summary = next(x for x in albums_service.list_albums(s) if x.album.id == album.id)
    return out.AlbumOut.of(summary)


def _sharing(s: SessionDep, album: Album) -> out.SharingOut:
    return out.SharingOut(
        visibility="restricted" if album.restricted else "library",
        owner_id=album.created_by,
        shares=[
            out.ShareOut(user_id=x.user.id, email=x.user.email, level=x.level)
            for x in albums_service.shares(s, album)
        ],
    )


@router.get("/albums/{album_id}/sharing", response_model=out.SharingOut, tags=["albums"])
def album_sharing(s: SessionDep, caller: Writer, album_id: uuid.UUID) -> out.SharingOut:
    """Who can see the album. Owner or admin only."""
    return _sharing(s, _album(s, caller, album_id, "manage"))


@router.put("/albums/{album_id}/visibility", response_model=out.SharingOut, tags=["albums"])
def album_visibility(
    s: SessionDep, caller: Writer, album_id: uuid.UUID, body: out.VisibilityIn
) -> out.SharingOut:
    album = _album(s, caller, album_id, "manage")
    albums_service.set_visibility(s, album, body.visibility, actor=caller.actor)
    s.commit()
    return _sharing(s, album)


@router.post("/albums/{album_id}/shares", response_model=out.SharingOut, tags=["albums"])
def album_share(
    s: SessionDep, caller: Writer, album_id: uuid.UUID, body: out.ShareIn
) -> out.SharingOut:
    """Share a (restricted) album with someone who has an account, to view or to edit."""
    album = _album(s, caller, album_id, "manage")
    try:
        albums_service.share_by_email(s, album, body.email, body.level, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return _sharing(s, album)


@router.delete(
    "/albums/{album_id}/shares/{user_id}", response_model=out.SharingOut, tags=["albums"]
)
def album_unshare(
    s: SessionDep, caller: Writer, album_id: uuid.UUID, user_id: uuid.UUID
) -> out.SharingOut:
    album = _album(s, caller, album_id, "manage")
    albums_service.unshare(s, album, user_id, actor=caller.actor)
    s.commit()
    return _sharing(s, album)


@router.post("/albums", response_model=out.AlbumOut, status_code=201, tags=["albums"])
def create_album(s: SessionDep, caller: Writer, body: out.AlbumIn) -> out.AlbumOut:
    try:
        album = albums_service.create_album(
            s,
            body.name,
            description=body.description,
            actor=caller.actor,
            user_id=caller.user.id,
            visibility=body.visibility,
        )
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return _summary(s, album)


@router.post("/albums/smart", response_model=out.AlbumOut, status_code=201, tags=["albums"])
def create_smart_album(s: SessionDep, caller: Writer, body: out.SmartAlbumIn) -> out.AlbumOut:
    """An album that fills itself from search words and/or filters."""
    try:
        album = albums_service.create_smart_album(
            s,
            body.name,
            query=body.query,
            filters=Filters.from_query(body.filters),
            actor=caller.actor,
            user_id=caller.user.id,
        )
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return _summary(s, album)


@router.post("/albums/{album_id}/assets", response_model=out.Count, tags=["albums"])
def album_add(s: SessionDep, caller: Writer, album_id: uuid.UUID, body: out.AssetIds) -> out.Count:
    """Add photos to a manual album. Returns how many were new to it."""
    try:
        album = _album(s, caller, album_id, "edit")
        n = albums_service.add_assets(s, album, body.ids, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.Count(count=n)


@router.post("/albums/{album_id}/assets/remove", response_model=out.Count, tags=["albums"])
def album_remove(
    s: SessionDep, caller: Writer, album_id: uuid.UUID, body: out.AssetIds
) -> out.Count:
    try:
        album = _album(s, caller, album_id, "edit")
        n = albums_service.remove_assets(s, album, body.ids, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.Count(count=n)


# ---------- exports ----------


def _export(s: SessionDep, caller: Caller, export_id: uuid.UUID) -> Export:
    e = s.get(Export, export_id)
    if e is None or (e.created_by != caller.user.id and not caller.at_least(Role.ADMIN)):
        raise HTTPException(404, "Export not found.")
    return e


@router.post("/exports", response_model=out.ExportOut, status_code=202, tags=["exports"])
def create_export(
    s: SessionDep, state: StateDep, caller: Writer, body: out.ExportIn
) -> out.ExportOut:
    """Zip photos with XMP sidecars, a CSV manifest and Dublin Core (BagIt by default).
    Built in the background: poll `GET /exports/{id}` until `status` is `ready`."""
    ids = list(body.asset_ids)
    if body.album_id is not None:
        album = _album(s, caller, body.album_id)
        ids = albums_service.photo_ids(s, state.settings, album, limit=exports.MAX_ASSETS)
    try:
        e = exports.create_export(
            s,
            ids,
            name=body.name,
            files=body.files,
            xmp=body.xmp,
            bagit=body.bagit,
            hide_ids=body.hide_ids,
            blur_faces=body.blur_faces,
            actor=caller.actor,
            user=caller.user,
        )
    except ValueError as err:
        raise _bad(err) from err
    s.commit()
    return out.ExportOut.of(e)


@router.get("/exports", response_model=list[out.ExportOut], tags=["exports"])
def list_exports(s: SessionDep, caller: Reader) -> list[out.ExportOut]:
    """Your exports (all of them for admins), newest first."""
    mine = None if caller.at_least(Role.ADMIN) else caller.user
    return [out.ExportOut.of(e) for e in exports.list_exports(s, mine)]


@router.get("/exports/{export_id}", response_model=out.ExportOut, tags=["exports"])
def get_export(s: SessionDep, caller: Reader, export_id: uuid.UUID) -> out.ExportOut:
    return out.ExportOut.of(_export(s, caller, export_id))


@router.get("/exports/{export_id}/download", tags=["exports"])
def download_export(
    s: SessionDep, state: StateDep, caller: Reader, export_id: uuid.UUID
) -> Response:
    e = _export(s, caller, export_id)
    path = exports.zip_path(state.settings, e.id)
    if e.status != "ready" or not path.exists():
        raise HTTPException(409, "The export is not ready.")
    return FileResponse(path, media_type="application/zip", filename=f"{e.name}.zip")


# ---------- re-index ----------


@router.post("/reindex", response_model=out.ReindexOut, tags=["ai"])
def reindex_run(
    s: SessionDep, state: StateDep, caller: CuratorKey, body: out.ReindexIn
) -> out.ReindexOut:
    """Re-run an AI module on the library, an album or chosen photos. `dry_run` (default)
    only counts and estimates. Results stay append-only; people's edits are kept."""
    if body.album_id:
        _album(s, caller, body.album_id)
    f = Filters(album=body.album_id) if body.album_id else Filters()
    try:
        p = reindex.plan(
            s, state.settings, body.module, filters=f, asset_ids=body.asset_ids, which=body.which
        )
    except ValueError as e:
        raise _bad(e) from e
    jobs = 0 if body.dry_run else reindex.start(s, state.settings, p, actor=caller.actor)
    s.commit()
    return out.ReindexOut(
        module=p.module,
        model=p.model,
        version=p.version,
        which=p.which,
        in_scope=p.in_scope,
        current=p.current,
        to_run=p.to_run,
        estimated_seconds=p.estimated_seconds,
        estimate_measured=p.measured,
        jobs=jobs,
    )


# ---------- custom concepts ----------


def _concept(s: SessionDep, concept_id: uuid.UUID) -> Concept:
    c = concepts.get(s, concept_id)
    if c is None:
        raise HTTPException(404, "Concept not found.")
    return c


def _preview(s: SessionDep, c: Concept) -> out.ConceptPreviewOut:
    p = concepts.preview(s, c)

    def brief(items: list[tuple[Asset, float]]) -> list[dict[str, Any]]:
        return [
            {"id": str(a.id), "filename": a.original_filename, "score": round(v, 4)}
            for a, v in items
        ]

    return out.ConceptPreviewOut(
        threshold=c.threshold,
        matches=p.matches,
        scored=p.scored,
        top=brief(p.top),
        unsure=brief(p.unsure),
    )


@router.get("/concepts", response_model=list[out.ConceptOut], tags=["concepts"])
def concepts_list(s: SessionDep, caller: Reader) -> list[out.ConceptOut]:
    return [out.ConceptOut.of(c) for c in concepts.list_all(s)]


@router.get("/concepts/{concept_id}", response_model=out.ConceptOut, tags=["concepts"])
def concept_get(s: SessionDep, caller: Reader, concept_id: uuid.UUID) -> out.ConceptOut:
    c = _concept(s, concept_id)
    return out.ConceptOut.of(c, _preview(s, c) if c.weights is not None else None)


@router.post("/concepts", response_model=out.ConceptOut, status_code=201, tags=["concepts"])
def concept_create(s: SessionDep, caller: CuratorKey, body: out.ConceptIn) -> out.ConceptOut:
    try:
        c = concepts.create(
            s,
            body.name,
            description=body.description,
            positives=body.positives,
            negatives=body.negatives,
            actor=caller.actor,
            user=caller.user,
        )
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.ConceptOut.of(c)


@router.post("/concepts/{concept_id}/examples", response_model=out.ConceptOut, tags=["concepts"])
def concept_examples(
    s: SessionDep, caller: CuratorKey, concept_id: uuid.UUID, body: out.ConceptExamplesIn
) -> out.ConceptOut:
    c = _concept(s, concept_id)
    try:
        concepts.set_examples(s, c, body.ids, body.kind, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.ConceptOut.of(c)


@router.post("/concepts/{concept_id}/train", response_model=out.ConceptOut, tags=["concepts"])
def concept_train(
    s: SessionDep,
    state: StateDep,
    caller: CuratorKey,
    concept_id: uuid.UUID,
    body: out.ConceptTrainIn | None = None,
) -> out.ConceptOut:
    """Fit on the examples and return a preview. The library is not changed until `apply`."""
    c = _concept(s, concept_id)
    try:
        if body is not None and body.threshold is not None:
            concepts.set_threshold(s, c, body.threshold, actor=caller.actor)
        concepts.train(s, state.settings, c, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.ConceptOut.of(c, _preview(s, c))


@router.post(
    "/concepts/{concept_id}/apply", response_model=out.Queued, status_code=202, tags=["concepts"]
)
def concept_apply(s: SessionDep, caller: CuratorKey, concept_id: uuid.UUID) -> out.Queued:
    """Tag the library with the trained concept (a background job; new photos follow)."""
    c = _concept(s, concept_id)
    try:
        job_id = concepts.apply(s, c, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.Queued(job_id=job_id)


@router.delete("/concepts/{concept_id}", response_model=out.Changed, tags=["concepts"])
def concept_delete(s: SessionDep, caller: CuratorKey, concept_id: uuid.UUID) -> out.Changed:
    concepts.delete(s, _concept(s, concept_id), actor=caller.actor)
    s.commit()
    return out.Changed(changed=True)


# ---------- webhooks (admin) ----------


def _hook(s: SessionDep, hook_id: uuid.UUID) -> Webhook:
    hook = s.get(Webhook, hook_id)
    if hook is None:
        raise HTTPException(404, "Webhook not found.")
    return hook


@router.get("/webhooks/events", response_model=list[str], tags=["webhooks"])
def webhook_events(caller: AdminKey) -> list[str]:
    return list(webhooks.EVENTS)


@router.get("/webhooks", response_model=list[out.WebhookOut], tags=["webhooks"])
def list_webhooks(s: SessionDep, caller: AdminKey) -> list[out.WebhookOut]:
    return [out.WebhookOut.of(h) for h in webhooks.list_webhooks(s)]


@router.post("/webhooks", response_model=out.WebhookCreated, status_code=201, tags=["webhooks"])
def create_webhook(s: SessionDep, caller: AdminKey, body: out.WebhookIn) -> out.WebhookCreated:
    """Deliveries are signed: `X-PixelArchive-Signature: sha256=<HMAC-SHA256 of the body>`."""
    try:
        hook = webhooks.create_webhook(s, body.url, body.events, actor=caller.actor)
    except ValueError as e:
        raise _bad(e) from e
    hook.active = body.active
    s.commit()
    return out.WebhookCreated(**out.WebhookOut.of(hook).model_dump(), secret=hook.secret)


@router.put("/webhooks/{hook_id}", response_model=out.WebhookOut, tags=["webhooks"])
def update_webhook(
    s: SessionDep, caller: AdminKey, hook_id: uuid.UUID, body: out.WebhookIn
) -> out.WebhookOut:
    hook = _hook(s, hook_id)
    try:
        webhooks.update_webhook(
            s, hook, url=body.url, events=body.events, active=body.active, actor=caller.actor
        )
    except ValueError as e:
        raise _bad(e) from e
    s.commit()
    return out.WebhookOut.of(hook)


@router.delete("/webhooks/{hook_id}", status_code=204, tags=["webhooks"])
def delete_webhook(s: SessionDep, caller: AdminKey, hook_id: uuid.UUID) -> Response:
    webhooks.delete_webhook(s, _hook(s, hook_id), actor=caller.actor)
    s.commit()
    return Response(status_code=204)


@router.get(
    "/webhooks/{hook_id}/deliveries", response_model=list[out.DeliveryOut], tags=["webhooks"]
)
def webhook_deliveries(
    s: SessionDep,
    caller: AdminKey,
    hook_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
) -> list[out.DeliveryOut]:
    _hook(s, hook_id)
    return [out.DeliveryOut.of(d) for d in webhooks.deliveries(s, hook_id, limit)]


@router.post("/webhooks/{hook_id}/test", response_model=out.DeliveryOut, tags=["webhooks"])
def test_webhook(s: SessionDep, caller: AdminKey, hook_id: uuid.UUID) -> out.DeliveryOut:
    """Queue a `webhook.test` delivery."""
    d = webhooks.send_test(s, _hook(s, hook_id))
    s.commit()
    return out.DeliveryOut.of(d)


# ---------- audit (admin) ----------


@router.get("/audit", tags=["audit"])
def audit_entries(
    request: Request,
    s: SessionDep,
    caller: AdminKey,
    actor: str | None = None,
    action: Annotated[str | None, Query(description='Exact, or a prefix ending in "."')] = None,
    entity: str | None = None,
    entity_id: str | None = None,
    date_from: Annotated[str | None, Query(alias="from", description="YYYY-MM-DD")] = None,
    date_to: Annotated[str | None, Query(alias="to", description="YYYY-MM-DD")] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
) -> dict[str, Any]:
    """Newest first. Pass `next_cursor` back as `cursor` for older entries."""
    f = audit_log.AuditFilters.from_query(request.query_params)
    page = audit_log.page(s, f, cursor, size=limit)
    return {
        "items": [
            {
                "id": str(r.id),
                "at": r.at.isoformat(),
                "actor": r.actor,
                "action": r.action,
                "entity": r.entity,
                "entity_id": r.entity_id,
                "before": r.before,
                "after": r.after,
            }
            for r in page.rows
        ],
        "next_cursor": page.next_cursor,
    }
