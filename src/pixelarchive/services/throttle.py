"""Counting tries, to slow down guessing (ADR 0028).

Kept in the web process, not the database: guessing must stay cheap to refuse, and the app runs
as one process. A restart forgets the counts.
"""

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

MAX_KEYS = 50_000  # memory stays bounded when someone tries endless names


@dataclass(frozen=True)
class Limit:
    key: str
    most: int  # tries in the window


@dataclass(frozen=True)
class Ticket:
    at: float
    keys: tuple[str, ...]
    reached: tuple[str, ...]  # keys for which this was the last try


class Throttle:
    def __init__(self, window: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.window = window
        self._clock = clock  # monotonic: setting the computer's clock changes nothing
        self._tries: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        return [t for t in self._tries.get(key, ()) if now - t < self.window]

    def full(self, limit: Limit) -> bool:
        with self._lock:
            return len(self._recent(limit.key, self._clock())) >= limit.most

    def take(self, limits: Sequence[Limit]) -> Ticket | None:
        """Count one try against every limit, or None (and count nothing) when one is full.
        Call it before checking the password, so tries sent together are all counted."""
        with self._lock:
            now = self._clock()
            recent = {x.key: self._recent(x.key, now) for x in limits}
            if any(len(recent[x.key]) >= x.most for x in limits):
                return None
            if len(self._tries) >= MAX_KEYS:
                self._shrink(now)
            for key, tries in recent.items():
                self._tries[key] = [*tries, now]
            reached = tuple(x.key for x in limits if len(self._tries[x.key]) >= x.most)
            return Ticket(now, tuple(recent), reached)

    def give_back(self, ticket: Ticket) -> None:
        """The password was right: that try does not count."""
        with self._lock:
            for key in ticket.keys:
                tries = self._tries.get(key, [])
                if ticket.at in tries:
                    tries.remove(ticket.at)

    def forget(self, key: str) -> None:
        with self._lock:
            self._tries.pop(key, None)

    def _shrink(self, now: float) -> None:
        live = {k: r for k in self._tries if (r := self._recent(k, now))}
        newest = sorted(live, key=lambda k: live[k][-1])[-MAX_KEYS // 2 :]
        self._tries = {k: live[k] for k in newest}
