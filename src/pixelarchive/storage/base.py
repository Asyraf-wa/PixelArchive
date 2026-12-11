"""Storage protocol. Keys are content-addressed: files never change once written."""

import hashlib
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

_CHUNK = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SUFFIX_RE = re.compile(r"^[a-z0-9_.-]{0,40}$")


class StorageError(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def cas_key(sha256: str, suffix: str = "") -> str:
    """'ab/cd/abcd…<suffix>'. The two-level fan-out keeps directories small on local disks.

    `suffix` names a rendition, e.g. '.jxl' or '.thumb_s-384q50.avif'.
    """
    sha256 = sha256.lower()
    if not _SHA256_RE.match(sha256):
        raise ValueError(f"not a sha256 hex digest: {sha256!r}")
    if not _SUFFIX_RE.match(suffix):
        raise ValueError(f"bad key suffix: {suffix!r}")
    return f"{sha256[:2]}/{sha256[2:4]}/{sha256}{suffix}"


@runtime_checkable
class Storage(Protocol):
    def put_file(self, key: str, src: Path) -> int:
        """Copy `src` to `key` atomically. Returns bytes written."""
        ...

    def put_bytes(self, key: str, data: bytes) -> int: ...

    def open(self, key: str) -> BinaryIO: ...

    def exists(self, key: str) -> bool: ...

    def size(self, key: str) -> int: ...

    def delete(self, key: str) -> None:
        """Remove a key. Only the compression/trash/purge flow may call this for originals."""
        ...

    def iter_keys(self, prefix: str = "") -> Iterator[str]: ...


def materialize(storage: Storage, key: str, dest_dir: Path, name: str) -> Path:
    """A local path holding the file for `key`: the stored file itself on local storage
    (do not modify it), otherwise a downloaded copy in `dest_dir`."""
    local_path = getattr(storage, "local_path", None)
    if callable(local_path):
        path: Path = local_path(key)
        if not path.is_file():
            raise StorageError(f"missing key: {key}")
        return path
    dest = dest_dir / name
    with storage.open(key) as src, dest.open("wb") as out:
        shutil.copyfileobj(src, out, _CHUNK)
    return dest
