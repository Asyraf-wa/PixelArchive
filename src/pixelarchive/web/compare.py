"""Compare two to four photos (ADR 0017): a before/after slider, side by side with synced
zoom, and a table of quality measures. Read only: nothing here changes state."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.services import compare
from pixelarchive.web.auth import UserDep
from pixelarchive.web.render import render

router = APIRouter(include_in_schema=False)
Ids = Annotated[list[str], Query()]


@router.get("/compare", response_class=HTMLResponse)
def compare_page(
    request: Request,
    s: SessionDep,
    user: UserDep,
    ids: Ids = [],  # noqa: B006
) -> Response:
    wanted = compare.parse_ids(ids)
    assets = compare.load(s, wanted)
    photos = compare.photos(assets)
    ctx = {
        "photos": photos,
        "photos_json": [
            {
                "access": f"/media/{p.asset.id}/access",
                "full": f"/media/{p.asset.id}/{p.full_role}" if p.full_role else None,
            }
            for p in photos
        ],
        "dropped": len(wanted) > len(assets),
        "same_shape": compare.same_shape(assets),
        "ids_qs": "&".join(f"ids={a.id}" for a in assets),
        "max": compare.MAX,
    }
    return render(request, "photos/compare.html", ctx, s=s, user=user)


@router.get("/compare/measures", response_class=HTMLResponse)
def compare_measures(
    request: Request,
    s: SessionDep,
    state: StateDep,
    user: UserDep,
    ids: Ids = [],  # noqa: B006
) -> Response:
    assets = compare.load(s, compare.parse_ids(ids))
    found = compare.measures(s, state.storage, state.settings, assets)
    ctx = {
        "photos": compare.photos(assets),
        "rows": compare.rows(found),
        "measured_now": any(m.measured_now for m in found),
    }
    return render(request, "photos/_compare_measures.html", ctx, s=s, user=user)
