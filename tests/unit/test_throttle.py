"""Counting tries (ADR 0028)."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import SecretStr

from pixelarchive.config import Settings
from pixelarchive.db.models import User
from pixelarchive.ids import uuid7
from pixelarchive.services import logins, throttle
from pixelarchive.services.throttle import Limit, Throttle


def test_window_and_giving_back() -> None:
    now = [0.0]
    t = Throttle(10, clock=lambda: now[0])
    a, both = Limit("a", 2), [Limit("a", 2), Limit("b", 3)]
    first = t.take(both)
    assert first is not None
    assert first.reached == ()
    second = t.take(both)
    assert second is not None
    assert second.reached == ("a",)
    assert t.take(both) is None
    assert t.full(a)
    assert t.take([Limit("b", 3)]) is not None  # the refused try was not counted for b
    t.give_back(second)
    assert not t.full(a)
    assert t.take([a]) is not None
    now[0] = 10.0
    assert not t.full(a)
    t.forget("a")
    t.forget("never seen")


def test_tries_sent_together_are_all_counted() -> None:
    t = Throttle(60)
    with ThreadPoolExecutor(16) as pool:
        taken = list(pool.map(lambda _: t.take([Limit("a", 10)]), range(200)))
    assert sum(x is not None for x in taken) == 10


def test_memory_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(throttle, "MAX_KEYS", 100)
    t = Throttle(60)
    for n in range(1000):
        t.take([Limit(str(n), 1)])
    assert len(t._tries) <= 100
    assert t.full(Limit("999", 1))  # the newest are kept


def test_known_device() -> None:
    settings = Settings(secret_key=SecretStr("a"))
    ali, siti = User(id=uuid7()), User(id=uuid7())
    raw = logins.device_token(settings, ali)
    assert logins._known_device(settings, raw, ali) == raw.split(".")[1]
    assert logins._known_device(settings, raw, siti) is None
    assert logins._known_device(settings, raw, None) is None
    assert logins._known_device(Settings(secret_key=SecretStr("b")), raw, ali) is None
    for bad in (None, "", "x", raw + "é", raw + ".x", f"{ali.id.hex}.é.é"):
        assert logins._known_device(settings, bad, ali) is None


@pytest.mark.parametrize(
    ("address", "place"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
        ("testclient", "testclient"),
    ],
)
def test_place(address: str, place: str) -> None:
    assert logins._place(address) == place
