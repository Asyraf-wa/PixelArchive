"""Accounts and passwords (Argon2id)."""

import secrets
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pixelarchive.db.models import Role, User
from pixelarchive.i18n import N_
from pixelarchive.services import audit

_hasher = PasswordHasher()
MIN_PASSWORD = 10


def count_users(s: Session) -> int:
    return int(s.scalar(select(func.count()).select_from(User)) or 0)


def clean_email(s: Session, email: str) -> str:
    """The address as we store it; ValueError when it is not one or is taken."""
    email = email.strip().lower()
    if "@" not in email or any(c.isspace() for c in email):
        raise ValueError(N_("Enter a valid email address."))
    if s.scalar(select(User).where(User.email == email)):
        raise ValueError(N_("That email is already registered."))
    return email


def create_user(
    s: Session, email: str, password: str, *, name: str, role: Role, actor: str
) -> User:
    email = clean_email(s, email)
    if len(password) < MIN_PASSWORD:
        raise ValueError(N_("Use at least 10 characters."))
    user = User(
        email=email,
        display_name=name.strip() or email,
        password_hash=_hasher.hash(password),
        role=role,
    )
    s.add(user)
    s.flush()
    audit.record(
        s,
        actor=actor,
        action="user.create",
        entity="user",
        entity_id=user.id,
        after={"email": email, "role": role},
    )
    return user


def authenticate(s: Session, email: str, password: str) -> User | None:
    user = s.scalar(
        select(User).where(User.email == email.strip().lower(), User.is_active.is_(True))
    )
    if user is None or not user.password_hash:
        _hasher.hash(password)  # same cost whether or not the account exists
        return None
    try:
        _hasher.verify(user.password_hash, password)
    except (VerificationError, InvalidHashError):
        return None
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    return user


def get_user(s: Session, user_id: uuid.UUID) -> User | None:
    user = s.get(User, user_id)
    return user if user and user.is_active else None


def _replace_password(user: User, password: str) -> None:
    """Whoever knew the old password is signed out everywhere (ADR 0024)."""
    user.password_hash = _hasher.hash(password)
    user.session_key = secrets.token_urlsafe(24)


def end_sessions(s: Session, user: User, *, actor: str) -> None:
    """Sign the user out in every browser. API keys keep working: they are listed and revoked
    on their own page."""
    user.session_key = secrets.token_urlsafe(24)
    audit.record(s, actor=actor, action="user.sessions", entity="user", entity_id=user.id)


def set_password(s: Session, email: str, password: str, *, actor: str) -> User:
    user = s.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        raise ValueError(N_("No account with that email."))
    if len(password) < MIN_PASSWORD:
        raise ValueError(N_("Use at least 10 characters."))
    _replace_password(user, password)
    audit.record(s, actor=actor, action="user.password", entity="user", entity_id=user.id)
    return user


def list_users(s: Session) -> list[User]:
    return list(s.scalars(select(User).order_by(User.created_at)))


def _verify(user: User, password: str) -> bool:
    if not user.password_hash:
        return False
    try:
        return bool(_hasher.verify(user.password_hash, password))
    except (VerificationError, InvalidHashError):
        return False


def change_password(s: Session, user: User, current: str, new: str) -> None:
    """A signed-in user changing their own password; the current one is required."""
    if not _verify(user, current):
        raise ValueError(N_("Your current password is not correct."))
    if len(new) < MIN_PASSWORD:
        raise ValueError(N_("Use at least 10 characters."))
    _replace_password(user, new)
    audit.record(
        s, actor=f"user:{user.id}", action="user.password", entity="user", entity_id=user.id
    )


def _active_admins(s: Session) -> int:
    q = select(func.count()).where(User.role == Role.ADMIN, User.is_active.is_(True))
    return int(s.scalar(q) or 0)


def _keeps_an_admin(s: Session, target: User) -> None:
    if target.role == Role.ADMIN and target.is_active and _active_admins(s) <= 1:
        raise ValueError(N_("The archive needs at least one active admin."))


def set_role(s: Session, target: User, role: Role, *, actor: str) -> None:
    if target.role == role:
        return
    if role != Role.ADMIN:
        _keeps_an_admin(s, target)
    before = target.role
    target.role = role
    audit.record(
        s,
        actor=actor,
        action="user.role",
        entity="user",
        entity_id=target.id,
        before={"role": before},
        after={"role": role},
    )


def set_active(s: Session, target: User, active: bool, *, actor: str, by: User) -> None:
    if target.is_active == active:
        return
    if not active:
        if target.id == by.id:
            raise ValueError(N_("You cannot deactivate your own account."))
        _keeps_an_admin(s, target)
    target.is_active = active
    target.session_key = secrets.token_urlsafe(24)  # old sessions stay ended when reactivated
    audit.record(
        s,
        actor=actor,
        action="user.activate" if active else "user.deactivate",
        entity="user",
        entity_id=target.id,
    )


def find_user(s: Session, user_id: uuid.UUID) -> User | None:
    """Any account, active or not (for the admin page)."""
    return s.get(User, user_id)
