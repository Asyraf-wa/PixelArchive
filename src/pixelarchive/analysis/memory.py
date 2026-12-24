"""How many photos a model may take at once in the memory there is (ADR 0025).

A model given too many photos does not fail politely: Linux kills the worker. So before each
batch we ask how much memory is free (the container's limit counts too) and what the model
needs per photo. No heavy imports here: the CLI uses this as well.
"""

import gc
import sys
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

MB = 1024 * 1024
RESERVE = 256 * MB  # left alone: the job itself, exiftool, other programs
CGROUP = Path("/sys/fs/cgroup")
MEMINFO = Path("/proc/meminfo")


@dataclass(frozen=True)
class Need:
    """Megabytes, measured on a CPU with 1024 px photos (ADR 0025)."""

    loaded: int  # what the model keeps once it has run
    first: int  # part of `loaded` that only appears at the first photo
    photo: int  # more for each photo in a batch


NEEDS = {
    "embed.siglip2": Need(loaded=990, first=360, photo=15),
    "detect.rtdetr": Need(loaded=480, first=130, photo=105),
    "caption.florence2": Need(loaded=880, first=450, photo=300),
}
TORCH = 250  # loaded once, but counted in every model above


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):  # not there, or "max": no limit
        return None


def _fields(path: Path) -> dict[str, int]:
    """`name value` lines of /proc/meminfo or memory.stat."""
    try:
        rows = [line.replace(":", "").split() for line in path.read_text().splitlines()]
    except OSError:
        return {}
    return {r[0]: int(r[1]) for r in rows if len(r) >= 2 and r[1].isdigit()}


def _cgroup() -> tuple[int, int] | None:
    """(limit, free) of the container, or None without a limit. Version 2, then 1."""
    for limit_file, used_file, stat, cache in (
        (
            CGROUP / "memory.max",
            CGROUP / "memory.current",
            CGROUP / "memory.stat",
            "inactive_file",
        ),
        (
            CGROUP / "memory/memory.limit_in_bytes",
            CGROUP / "memory/memory.usage_in_bytes",
            CGROUP / "memory/memory.stat",
            "total_inactive_file",
        ),
    ):
        limit, used = _read_int(limit_file), _read_int(used_file)
        if limit is None or used is None or limit >= 1 << 60:  # v1 writes a huge number
            continue
        # Cached files are given back when memory runs short.
        return limit, max(0, limit - used + _fields(stat).get(cache, 0))
    return None


def available() -> int | None:
    """Bytes that can still be used, or None when the system does not say (not Linux)."""
    kb = _fields(MEMINFO).get("MemAvailable")
    group = _cgroup()
    known = [
        v for v in (kb * 1024 if kb is not None else None, group and group[1]) if v is not None
    ]
    return min(known) if known else None


def total() -> int | None:
    """Bytes there are in all: the machine's, or the container's limit when lower."""
    kb = _fields(MEMINFO).get("MemTotal")
    group = _cgroup()
    known = [
        v for v in (kb * 1024 if kb is not None else None, group and group[0]) if v is not None
    ]
    return min(known) if known else None


def batch_size(name: str, most: int, *, free: int | None) -> int:
    """How many photos to give analyzer `name` at once: 1 to `most`."""
    need = NEEDS.get(name)
    if need is None or free is None:
        return most
    room = free - RESERVE - need.first * MB
    return max(1, min(most, room // (need.photo * MB)))


def required(names: list[str]) -> int:
    """Bytes a worker needs to run these analyzers one photo at a time. It keeps them all
    loaded. 0 when none of them is a big model or torch is not installed."""
    needs = [NEEDS[n] for n in names if n in NEEDS]
    if not needs or find_spec("torch") is None:
        return 0
    models = sum(n.loaded for n in needs) - TORCH * (len(needs) - 1)
    return (models + max(n.photo for n in needs)) * MB + RESERVE


def is_out_of_memory(e: BaseException) -> bool:
    """numpy and Python raise MemoryError; torch its own error, or a RuntimeError on a CPU."""
    if isinstance(e, MemoryError) or type(e).__name__ == "OutOfMemoryError":
        return True
    text = str(e).lower()
    return isinstance(e, RuntimeError) and (
        "out of memory" in text or "can't allocate memory" in text or "not enough memory" in text
    )


def release() -> None:
    """Give back what a failed batch held."""
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
