"""Signing in with a password, with a limit on wrong ones (ADR 0028).

Three counts, each over ten minutes: per account and address, per account from anywhere, and per
address over all accounts. A browser that signed in to the account before has a count of its own
instead, so someone guessing cannot keep the owner out, not even from behind the same proxy.
"""

import hashlib
import hmac
import ipaddress
import secrets
import uuid

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import User
from pixelarchive.i18n import N_
from pixelarchive.services import audit, users
from pixelarchive.services.throttle import Limit, Throttle

log = structlog.get_logger(__name__)

WINDOW = 600.0
PER_PLACE = 10  # one account, tried from one address or one known browser
PER_ACCOUNT = 50  # one account, tried from many addresses
PER_ADDRESS = 100  # many accounts, tried from one address (perhaps a shared one)
TOO_MANY = N_("Too many wrong passwords. Wait ten minutes and try again.")

tries = Throttle(WINDOW)


class TooManyTries(ValueError):
    def __init__(self) -> None:
        super().__init__(TOO_MANY)


def _place(address: str) -> str:
    """An IPv6 connection owns a whole /64, so that counts as one address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv4Address):
        return str(ip)
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network((ip, 64), strict=False))


# ---- known browsers ----------------------------------------------------------------------------


def _signature(settings: Settings, user_id: uuid.UUID, nonce: str) -> str:
    key = settings.secret_key.get_secret_value().encode()
    return hmac.new(key, f"device:{user_id.hex}:{nonce}".encode(), hashlib.sha256).hexdigest()


def device_token(settings: Settings, user: User) -> str:
    """For a cookie, given after signing in. It lets nobody in: it only earns its own count."""
    nonce = secrets.token_hex(16)
    return f"{user.id.hex}.{nonce}.{_signature(settings, user.id, nonce)}"


def _known_device(settings: Settings, raw: str | None, user: User | None) -> str | None:
    """The browser's own number when it signed in to this account before."""
    parts = (raw or "").split(".")
    if user is None or len(parts) != 3 or parts[0] != user.id.hex:
        return None
    if not hmac.compare_digest(_signature(settings, user.id, parts[1]).encode(), parts[2].encode()):
        return None
    return parts[1]


# ---- signing in --------------------------------------------------------------------------------


def sign_in(
    s: Session,
    settings: Settings,
    email: str,
    password: str,
    *,
    address: str,
    device: str | None = None,
) -> User | None:
    """The user, or None when the address or password is wrong. Raises TooManyTries, for unknown
    accounts too, so the limit does not tell which exist. The caller commits either way."""
    email = email.strip().lower()
    account = s.scalar(select(User).where(User.email == email))
    who = hashlib.sha256(email.encode()).hexdigest()
    place = _place(address)
    known = _known_device(settings, device, account)
    if known is not None:
        own = Limit(f"device:{known}", PER_PLACE)
        limits = [own]
    else:
        own = Limit(f"pair:{who}:{place}", PER_PLACE)
        limits = [
            own,
            Limit(f"account:{who}", PER_ACCOUNT),
            Limit(f"address:{place}", PER_ADDRESS),
        ]
    ticket = tries.take(limits)
    if ticket is None:
        raise TooManyTries
    user = users.authenticate(s, email, password)
    if user is not None:
        tries.give_back(ticket)
        tries.forget(own.key)
        return user
    log.warning("login.failed", address=address)
    for key in ticket.reached:
        _record_limit(s, key.partition(":")[0], account, address)
    return None


def _record_limit(s: Session, kind: str, account: User | None, address: str) -> None:
    """One row each time a limit is reached, not per try. The text typed is left out when it is
    no account: people sometimes type their password there."""
    of_account = account is not None and kind != "address"
    audit.record(
        s,
        actor=audit.SYSTEM,
        action="login.limited",
        entity="user" if of_account else "login",
        entity_id=account.id if account is not None and of_account else None,
        after={"limit": kind, "minutes": int(WINDOW // 60)},
        ip=address[:45],
    )


def change_password(s: Session, user: User, current: str, new: str) -> None:
    """`users.change_password`, but whoever finds an open browser cannot guess the old one."""
    ticket = tries.take([Limit(f"change:{user.id.hex}", PER_PLACE)])
    if ticket is None:
        raise TooManyTries
    users.change_password(s, user, current, new)
    tries.forget(ticket.keys[0])
