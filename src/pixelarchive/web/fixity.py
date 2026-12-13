"""Fixity in the web UI (ADR 0020): which stored files fail their checksum, and checking them
again after restoring from a backup. Admins only: the list names storage paths."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from pixelarchive.api.deps import SessionDep, StateDep
from pixelarchive.db.models import Role, User
from pixelarchive.i18n import gettext as _
from pixelarchive.i18n import ngettext
from pixelarchive.services import fixity, mail
from pixelarchive.web import auth
from pixelarchive.web.auth import verify_csrf
from pixelarchive.web.render import render
from pixelarchive.web.routes import _redirect

router = APIRouter(include_in_schema=False)
Csrf = Depends(verify_csrf)
Admin = Annotated[User, Depends(auth.require(Role.ADMIN))]


@router.get("/storage/fixity", response_class=HTMLResponse)
def fixity_page(request: Request, s: SessionDep, state: StateDep, user: Admin) -> Response:
    ctx = {
        "files": fixity.failures(s),
        "interval": state.settings.fixity.interval_days,
        "mail_on": mail.enabled(state.settings),
        "recipients": mail.recipients(s, state.settings) if mail.enabled(state.settings) else [],
    }
    return render(request, "system/fixity.html", ctx, s=s, user=user)


def _report(request: Request, report: fixity.FixityReport) -> None:
    passed = len(report.recovered)
    failing = report.checked - passed
    if passed and not failing:
        auth.flash(
            request,
            ngettext(
                "%(num)s file matches its checksum again.",
                "%(num)s files match their checksum again.",
                passed,
            ),
        )
    elif passed:
        auth.flash(
            request,
            _("%(ok)s now pass, %(bad)s still fail.", ok=passed, bad=failing),
            "warning",
        )
    else:
        auth.flash(
            request,
            ngettext("%(num)s file still fails.", "%(num)s files still fail.", failing),
            "warning",
        )


@router.post("/storage/fixity/check", dependencies=[Csrf])
async def check_again(request: Request, s: SessionDep, state: StateDep, user: Admin) -> Response:
    """Check every failing file again, or the one named by `file_id`."""
    form = await request.form()
    ids: list[uuid.UUID] | None = None
    if form.get("file_id"):
        try:
            ids = [uuid.UUID(str(form.get("file_id")))]
        except ValueError as e:
            raise HTTPException(422, "Bad file id") from e
    report = fixity.recheck(s, state.storage, ids)
    fixity.notify(
        s, state.settings, report.newly_failed, report.recovered, key=f"web-{uuid.uuid4()}"
    )
    s.commit()
    if report.checked:
        _report(request, report)
    return _redirect("/storage/fixity", request)
