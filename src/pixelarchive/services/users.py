"""Accounts and passwords (Argon2id)."""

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


def create_user(
    s: Session, email: str, password: str, *, name: str, role: Role, actor: str
) -> User:
    email = email.strip().lower()
    if "@" not in email:
        raise ValueError(N_("Enter a valid email address."))
    if len(password) < MIN_PASSWORD:
        raise ValueError(N_("Use at least 10 characters."))
    if s.scalar(select(User).where(User.email == email)):
        raise ValueError(N_("That email is already registered."))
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


def set_password(s: Session, email: str, password: str, *, actor: str) -> User:
    user = s.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        raise ValueError(N_("No account with that email."))
    if len(password) < MIN_PASSWORD:
        raise ValueError(N_("Use at least 10 characters."))
    user.password_hash = _hasher.hash(password)
    audit.record(s, actor=actor, action="user.password", entity="user", entity_id=user.id)
    return user


def list_users(s: Session) -> list[User]:
    return list(s.scalars(select(User).order_by(User.created_at)))
