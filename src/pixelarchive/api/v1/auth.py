"""Bearer-key auth for /api/v1. Every route states the scope and the role it needs; a key
does only what both its scopes and its owner's current role allow."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from pixelarchive.api.deps import SessionDep
from pixelarchive.db.models import Role
from pixelarchive.services import api_keys
from pixelarchive.services.api_keys import Caller

bearer = HTTPBearer(auto_error=False, description="An API key: `Authorization: Bearer pa_…`")


def caller(
    request: Request,
    s: SessionDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Caller:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(401, "Missing API key.", headers={"WWW-Authenticate": "Bearer"})
    found = api_keys.authenticate(s, creds.credentials)
    if found is None:
        raise HTTPException(
            401, "Invalid, expired or revoked API key.", headers={"WWW-Authenticate": "Bearer"}
        )
    request.state.caller = found
    return found


def need(scope: str, role: Role = Role.VIEWER) -> Callable[[Caller], Caller]:
    """Dependency: the key needs `scope` and its owner at least `role`."""

    def dep(c: Annotated[Caller, Depends(caller)]) -> Caller:
        if not c.can(scope):
            raise HTTPException(403, f"This key needs the '{scope}' scope.")
        if not c.at_least(role):
            raise HTTPException(403, "Your role does not allow this.")
        return c

    return dep


Reader = Annotated[Caller, Depends(need("read"))]
Writer = Annotated[Caller, Depends(need("write", Role.CONTRIBUTOR))]
CuratorKey = Annotated[Caller, Depends(need("write", Role.CURATOR))]
AdminKey = Annotated[Caller, Depends(need("admin", Role.ADMIN))]
