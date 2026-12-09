"""API keys for the REST API and the MCP server.

A key acts as its owner, limited to its scopes. What a request may do is the smaller of the
two: a `write` key owned by someone who has since become a Viewer can only read. The secret is
shown once; only its SHA-256 hash is kept (keys are 256-bit random, so a slow hash adds
nothing and would slow every request).
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.db.models import ApiKey, Role, User
from pixelarchive.i18n import N_
from pixelarchive.services import audit
from pixelarchive.timeutil import utcnow

PREFIX = "pa_"
SCOPES = ("read", "write", "admin")
# The role each scope needs; a key never does more than its owner may.
SCOPE_ROLE = {"read": Role.VIEWER, "write": Role.CONTRIBUTOR, "admin": Role.ADMIN}
ROLE_RANK = {Role.VIEWER: 0, Role.CONTRIBUTOR: 1, Role.CURATOR: 2, Role.ADMIN: 3}
MAX_NAME = 200
TOUCH_EVERY = timedelta(minutes=5)  # how often last_used_at is written


@dataclass(frozen=True)
class Caller:
    """Who is calling the API, and what they may do."""

    user: User
    key: ApiKey

    @property
    def actor(self) -> str:
        return f"user:{self.user.id}"

    def can(self, scope: str) -> bool:
        return scope in effective_scopes(self.user, self.key.scopes)

    def at_least(self, role: Role) -> bool:
        return _rank(self.user) >= ROLE_RANK[role]


def _rank(user: User) -> int:
    return ROLE_RANK.get(Role(user.role), 0)


def allowed_scopes(user: User) -> list[str]:
    """Scopes this user may put on a key."""
    return [sc for sc in SCOPES if _rank(user) >= ROLE_RANK[SCOPE_ROLE[sc]]]


def effective_scopes(user: User, scopes: list[str]) -> set[str]:
    """Scopes a key really has now: wider scopes include narrower ones (admin ⊃ write ⊃ read),
    and the owner's current role caps them."""
    granted: set[str] = set()
    for sc in scopes:
        if sc in SCOPES:
            granted.update(SCOPES[: SCOPES.index(sc) + 1])
    return granted & set(allowed_scopes(user))


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def create_key(
    s: Session,
    user: User,
    name: str,
    scopes: list[str],
    *,
    actor: str,
    expires_days: int | None = None,
) -> tuple[ApiKey, str]:
    """Create a key; returns it with its secret, which is never shown again."""
    name = " ".join(name.split())[:MAX_NAME]
    if not name:
        raise ValueError(N_("Give the key a name."))
    wanted = [sc for sc in SCOPES if sc in scopes]
    if not wanted:
        raise ValueError(N_("Choose at least one scope."))
    if not set(wanted) <= set(allowed_scopes(user)):
        raise ValueError(N_("Your role does not allow that scope."))
    if expires_days is not None and not 1 <= expires_days <= 3650:
        raise ValueError(N_("Expiry must be between 1 and 3650 days."))
    secret = PREFIX + secrets.token_urlsafe(32)
    key = ApiKey(
        user_id=user.id,
        name=name,
        prefix=secret[:10],
        secret_hash=_hash(secret),
        scopes=wanted,
        expires_at=utcnow() + timedelta(days=expires_days) if expires_days else None,
    )
    s.add(key)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="api_key.create",
        entity="api_key",
        entity_id=key.id,
        after={"name": name, "scopes": wanted, "owner": str(user.id), "prefix": key.prefix},
    )
    return key, secret


def authenticate(s: Session, secret: str) -> Caller | None:
    """The caller for a secret, or None when it is unknown, revoked, expired or its owner is
    disabled. Notes when the key was last used (at most every few minutes, not audited)."""
    if not secret.startswith(PREFIX):
        return None
    key = s.scalar(select(ApiKey).where(ApiKey.secret_hash == _hash(secret)))
    now = utcnow()
    if key is None or key.revoked_at is not None:
        return None
    if key.expires_at is not None and key.expires_at <= now:
        return None
    user = s.get(User, key.user_id)
    if user is None or not user.is_active:
        return None
    if key.last_used_at is None or now - key.last_used_at > TOUCH_EVERY:
        key.last_used_at = now
        s.commit()
    return Caller(user=user, key=key)


def list_keys(s: Session, user: User | None = None) -> list[ApiKey]:
    """A user's keys, or every key (for admins) when `user` is None. Newest first."""
    q = select(ApiKey).order_by(ApiKey.created_at.desc())
    if user is not None:
        q = q.where(ApiKey.user_id == user.id)
    return list(s.scalars(q))


def revoke(s: Session, key_id: uuid.UUID, *, by: User | None, actor: str) -> bool:
    """Revoke a key. Owners revoke their own keys; admins revoke anyone's. `by=None` is the
    server's operator (the CLI), who may revoke any key."""
    key = s.get(ApiKey, key_id)
    if key is None or key.revoked_at is not None:
        return False
    if by is not None and key.user_id != by.id and _rank(by) < ROLE_RANK[Role.ADMIN]:
        return False
    key.revoked_at = utcnow()
    audit.record(
        s,
        actor=actor,
        action="api_key.revoke",
        entity="api_key",
        entity_id=key.id,
        before={"name": key.name, "prefix": key.prefix},
    )
    return True


def is_active(key: ApiKey, now: datetime | None = None) -> bool:
    now = now or utcnow()
    return key.revoked_at is None and (key.expires_at is None or key.expires_at > now)
