"""Batch sizes from free memory (ADR 0025)."""

from pathlib import Path

import pytest

from pixelarchive.analysis import memory

GB = 2**30


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine with 8 GB, 6 GB of it free, and no container limit."""
    (tmp_path / "meminfo").write_text(
        f"MemTotal:       {8 * 2**20} kB\nMemAvailable:   {6 * 2**20} kB\nHugePages_Total:  0\n"
    )
    monkeypatch.setattr(memory, "MEMINFO", tmp_path / "meminfo")
    monkeypatch.setattr(memory, "CGROUP", tmp_path)
    return tmp_path


def _limit(root: Path, limit: str, used: int, cache: int) -> None:
    (root / "memory.max").write_text(f"{limit}\n")
    (root / "memory.current").write_text(f"{used}\n")
    (root / "memory.stat").write_text(f"anon 5\ninactive_file {cache}\n")


def test_machine_and_container_limits(system: Path) -> None:
    assert (memory.available(), memory.total()) == (6 * GB, 8 * GB)
    _limit(system, "max", GB, 0)
    assert (memory.available(), memory.total()) == (6 * GB, 8 * GB)
    _limit(system, str(3 * GB), 2 * GB, GB // 2)  # cached files can be given back
    assert (memory.available(), memory.total()) == (GB + GB // 2, 3 * GB)
    _limit(system, str(3 * GB), 4 * GB, 0)
    assert memory.available() == 0
    _limit(system, str(64 * GB), GB, 0)  # a limit above what the machine has
    assert (memory.available(), memory.total()) == (6 * GB, 8 * GB)


def test_old_cgroups(system: Path) -> None:
    v1 = system / "memory"
    v1.mkdir()
    (v1 / "memory.usage_in_bytes").write_text(str(GB))
    (v1 / "memory.stat").write_text("total_inactive_file 0\n")
    (v1 / "memory.limit_in_bytes").write_text("9223372036854771712\n")  # no limit
    assert memory.available() == 6 * GB
    (v1 / "memory.limit_in_bytes").write_text(str(2 * GB))
    assert memory.available() == GB


def test_unknown_system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "MEMINFO", tmp_path / "none")
    monkeypatch.setattr(memory, "CGROUP", tmp_path / "none")
    assert memory.available() is None
    assert memory.total() is None
    assert memory.batch_size("caption.florence2", 16, free=None) == 16


def test_batch_size() -> None:
    sizes = [memory.batch_size("caption.florence2", 16, free=int(g * GB)) for g in (0, 1, 2, 4, 32)]
    assert sizes == [1, 1, 4, 11, 16]
    assert memory.batch_size("caption.florence2", 2, free=32 * GB) == 2  # the setting is the most
    assert memory.batch_size("embed.siglip2", 16, free=GB) == 16
    assert memory.batch_size("ocr.tesseract", 16, free=0) == 16  # one photo at a time anyway


def test_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "find_spec", lambda _name: object())
    default = memory.required(["embed.siglip2", "detect.rtdetr", "caption.florence2", "x.y"])
    assert 2.2 * GB < default < 2.6 * GB
    assert memory.required(["embed.siglip2"]) < default
    assert memory.required(["quality.basic"]) == 0
    monkeypatch.setattr(memory, "find_spec", lambda _name: None)  # no `ai` extra
    assert memory.required(["embed.siglip2"]) == 0


def test_out_of_memory_errors() -> None:
    class OutOfMemoryError(RuntimeError):
        """Named like torch's."""

    text = (
        "[enforce fail] DefaultCPUAllocator: can't allocate memory: you tried to allocate 9 bytes"
    )
    for e in (MemoryError(), OutOfMemoryError("x"), RuntimeError(text)):
        assert memory.is_out_of_memory(e)
    for other in (RuntimeError("shape mismatch"), ValueError("out of memory")):
        assert not memory.is_out_of_memory(other)
