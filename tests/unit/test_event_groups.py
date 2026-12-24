"""Cutting a timeline into groups (services/events.py), without a database."""

import uuid
from datetime import UTC, datetime, timedelta

from pixelarchive.config import EventSettings
from pixelarchive.services.events import Shot, distance_km, split

T0 = datetime(2025, 8, 31, 9, 0, tzinfo=UTC)
KL = (3.1579, 101.7116)
KL_NEAR = (3.1600, 101.7300)  # about 2 km away
PENANG = (5.4141, 100.3288)


def _shot(hours: float, place: tuple[float, float] | None = None) -> Shot:
    lat, lon = place or (None, None)
    return Shot(uuid.uuid4(), T0 + timedelta(hours=hours), lat, lon)


def _sizes(shots: list[Shot]) -> list[int]:
    return [len(g.shots) for g in split(shots, EventSettings())]


def test_distance() -> None:
    assert 290 < distance_km(*KL, *PENANG) < 300
    assert distance_km(*KL, *KL) == 0


def test_a_long_pause_starts_a_new_group() -> None:
    assert _sizes([_shot(0), _shot(2.9), _shot(5.8)]) == [3]  # the gap counts from the last photo
    assert _sizes([_shot(0), _shot(3), _shot(6.1)]) == [2, 1]


def test_far_places_are_apart_even_when_photos_alternate() -> None:
    shots = [_shot(i * 0.1, KL if i % 2 else PENANG) for i in range(8)]
    assert _sizes(shots) == [4, 4]
    assert _sizes([_shot(0, KL), _shot(1, KL_NEAR)]) == [2]


def test_photos_without_a_place_join_the_latest_group() -> None:
    shots = [_shot(0, KL), _shot(0.5, PENANG), _shot(0.6)]
    groups = split(shots, EventSettings())
    assert [g.ids for g in groups] == [[shots[0].id], [shots[1].id, shots[2].id]]


def test_order_of_input_does_not_matter() -> None:
    shots = [_shot(h) for h in (0, 1, 2, 9, 10)]
    a, b = split(shots, EventSettings()), split(shots[::-1], EventSettings())
    assert [g.ids for g in a] == [g.ids for g in b]
    assert split([], EventSettings()) == []
