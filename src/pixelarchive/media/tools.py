"""Running external tools (cjxl, djxl, exiftool) safely: no shell, timeouts, clear errors."""

import subprocess
from collections.abc import Sequence
from pathlib import Path


class MediaError(Exception):
    """An image could not be processed. Usually permanent for that file."""


class UnsupportedImage(MediaError):
    pass


class ImageTooLarge(MediaError):
    pass


def run(cmd: Sequence[str | Path], *, timeout: float = 600) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = subprocess.run(  # noqa: S603  (fixed argv, no shell)
            [str(c) for c in cmd], capture_output=True, timeout=timeout, check=False
        )
    except FileNotFoundError as e:
        raise MediaError(f"tool not installed: {cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise MediaError(f"{cmd[0]} timed out after {timeout}s") from e
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip().splitlines()
        raise MediaError(f"{Path(str(cmd[0])).name} failed: {err[-1] if err else proc.returncode}")
    return proc
