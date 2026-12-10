"""Custom concepts in the web UI: list, create, mark examples, train, preview, apply."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Concept, Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.i18n import ngettext
from pixelarchive.services import analysis, concepts
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _back, _ids, _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Viewer = Annotated[User, Depends(auth.require(Role.VIEWER))]
Curator = Annotated[User, Depends(auth.require(Role.CURATOR))]


def _concept(s: SessionDep, concept_id: uuid.UUID) -> Concept:
    c = concepts.get(s, concept_id)
    if c is None:
        raise HTTPException(404, "Concept not found")
    return c


def _threshold(raw: Any, fallback: float) -> float:
    try:
        return float(raw) if raw not in (None, "") else fallback
    except ValueError:
        return fallback


@router.get("/concepts", response_class=HTMLResponse)
def concepts_page(request: Request, s: SessionDep, state: StateDep, user: Viewer) -> Response:
    ctx = {
        "concepts": concepts.list_all(s),
        "ready": analysis.embed_model(state.settings) is not None,
    }
    return render(request, "curate/concepts.html", ctx, s=s, user=user)


@router.post("/concepts", dependencies=[Csrf])
async def concepts_create(request: Request, s: SessionDep, user: Curator) -> Response:
    ids, form = await _ids(request)
    try:
        c = concepts.create(
            s,
            str(form.get("name") or ""),
            description=str(form.get("description") or ""),
            positives=ids,
            actor=auth.actor(user),
            user=user,
        )
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(_back(form, "/concepts"), request)
    s.commit()
    auth.flash(request, _("Concept created. Mark at least 3 example photos, then train it."))
    return _redirect(f"/concepts/{c.id}", request)


@router.post("/concepts/examples", dependencies=[Csrf])
async def concepts_examples_bulk(request: Request, s: SessionDep, user: Curator) -> Response:
    """From the bulk bar: the selected photos become examples of the chosen concept."""
    ids, form = await _ids(request)
    try:
        c = _concept(s, uuid.UUID(str(form.get("concept") or "")))
    except ValueError:
        auth.flash(request, _("Choose a concept."), "warning")
        return _redirect(_back(form), request)
    return _mark(request, s, user, c, ids, str(form.get("kind") or ""), _back(form))


@router.get("/concepts/{concept_id}", response_class=HTMLResponse)
def concept_page(
    request: Request, s: SessionDep, state: StateDep, user: Viewer, concept_id: uuid.UUID
) -> Response:
    c = _concept(s, concept_id)
    threshold = _threshold(request.query_params.get("threshold"), c.threshold)
    threshold = min(max(threshold, 0.05), 0.99)
    ex = concepts.examples(s, c)
    preview = None
    if c.weights is not None:
        preview = concepts.preview(s, c, threshold)
    shown = {a.id: a for a in concepts.assets(s, [*ex.positives, *ex.negatives])}
    ctx = {
        "c": c,
        "ex": ex,
        "positives": [shown[a] for a in ex.positives if a in shown],
        "negatives": [shown[a] for a in ex.negatives if a in shown],
        "marked": {*c.positives, *c.negatives},
        "preview": preview,
        "threshold": threshold,
        "min_positives": concepts.MIN_POSITIVES,
        "stale": c.model is not None and c.model != analysis.embed_model(state.settings),
    }
    if request.headers.get("hx-request") and request.headers.get("hx-target") == "concept-preview":
        return render(request, "curate/_concept_preview.html", ctx, s=s, user=user)
    return render(request, "curate/concept.html", ctx, s=s, user=user)


def _mark(
    request: Request,
    s: SessionDep,
    user: User,
    c: Concept,
    ids: list[uuid.UUID],
    kind: str,
    back: str,
) -> Response:
    try:
        n = concepts.set_examples(s, c, ids, kind, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(back, request)
    s.commit()
    if kind == "none":
        msg = ngettext("%(num)s example removed.", "%(num)s examples removed.", n)
    elif kind == "negative":
        msg = ngettext(
            "%(num)s photo marked as not “%(name)s”.",
            "%(num)s photos marked as not “%(name)s”.",
            n,
            name=c.name,
        )
    else:
        msg = ngettext(
            "%(num)s photo marked as “%(name)s”.",
            "%(num)s photos marked as “%(name)s”.",
            n,
            name=c.name,
        )
    auth.flash(request, msg if n else _("Nothing changed."), "success" if n else "info")
    return _redirect(back, request)


@router.post("/concepts/{concept_id}/examples", dependencies=[Csrf])
async def concept_examples(
    request: Request, s: SessionDep, user: Curator, concept_id: uuid.UUID
) -> Response:
    ids, form = await _ids(request)
    c = _concept(s, concept_id)
    back = _back(form, f"/concepts/{c.id}")
    return _mark(request, s, user, c, ids, str(form.get("kind") or ""), back)


@router.post("/concepts/{concept_id}/train", dependencies=[Csrf])
async def concept_train(
    request: Request, s: SessionDep, state: StateDep, user: Curator, concept_id: uuid.UUID
) -> Response:
    form = await request.form()
    c = _concept(s, concept_id)
    try:
        if form.get("threshold"):
            concepts.set_threshold(
                s, c, _threshold(form.get("threshold"), c.threshold), actor=auth.actor(user)
            )
        concepts.train(s, state.settings, c, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(f"/concepts/{concept_id}", request)
    s.commit()
    auth.flash(request, _("Trained. Check the preview, then apply it to the library."))
    return _redirect(f"/concepts/{c.id}#preview", request)


@router.post("/concepts/{concept_id}/apply", dependencies=[Csrf])
async def concept_apply(
    request: Request, s: SessionDep, user: Curator, concept_id: uuid.UUID
) -> Response:
    form = await request.form()
    c = _concept(s, concept_id)
    try:
        threshold = _threshold(form.get("threshold"), c.threshold)
        if threshold != c.threshold:
            concepts.set_threshold(s, c, threshold, actor=auth.actor(user))
        concepts.apply(s, c, actor=auth.actor(user))
    except ValueError as e:
        s.rollback()
        auth.flash(request, _(str(e)), "warning")
        return _redirect(f"/concepts/{concept_id}", request)
    s.commit()
    auth.flash(
        request,
        _("Tagging the library with “%(name)s”. Follow it under Jobs.", name=c.name),
    )
    return _redirect(f"/concepts/{c.id}", request)


@router.post("/concepts/{concept_id}/delete", dependencies=[Csrf])
async def concept_delete(
    request: Request, s: SessionDep, user: Curator, concept_id: uuid.UUID
) -> Response:
    c = _concept(s, concept_id)
    name = c.name
    concepts.delete(s, c, actor=auth.actor(user))
    s.commit()
    auth.flash(request, _("Concept “%(name)s” deleted. Its tags no longer show.", name=name))
    return _redirect("/concepts", request)
