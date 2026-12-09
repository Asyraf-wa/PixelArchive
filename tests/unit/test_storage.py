import hashlib
from pathlib import Path
from typing import Any

import pytest

from pixelarchive.storage import LocalStorage, StorageError, cas_key, sha256_file
from pixelarchive.storage.s3 import S3Storage

SHA = hashlib.sha256(b"hello").hexdigest()


def test_cas_key_layout() -> None:
    assert cas_key(SHA) == f"{SHA[:2]}/{SHA[2:4]}/{SHA}"
    assert cas_key(SHA, ".thumb_s.avif").endswith(".thumb_s.avif")


@pytest.mark.parametrize("bad", ["xyz", "g" * 64, SHA[:-1]])
def test_cas_key_rejects_non_sha(bad: str) -> None:
    with pytest.raises(ValueError, match="sha256"):
        cas_key(bad)


def test_cas_key_rejects_path_suffix() -> None:
    with pytest.raises(ValueError, match="suffix"):
        cas_key(SHA, "/../../etc")


def test_local_roundtrip(tmp_path: Path) -> None:
    store = LocalStorage(tmp_path / "files")
    src = tmp_path / "a.jpg"
    src.write_bytes(b"hello")
    key = cas_key(sha256_file(src), ".jpg")

    assert store.put_file(key, src) == 5
    assert store.exists(key)
    assert store.size(key) == 5
    with store.open(key) as f:
        assert f.read() == b"hello"
    assert list(store.iter_keys()) == [key]

    store.delete(key)
    assert not store.exists(key)
    store.delete(key)  # idempotent


def test_local_put_bytes_overwrites_atomically(tmp_path: Path) -> None:
    store = LocalStorage(tmp_path)
    store.put_bytes("x/y.bin", b"one")
    store.put_bytes("x/y.bin", b"two")
    with store.open("x/y.bin") as f:
        assert f.read() == b"two"
    assert not list(tmp_path.rglob(".tmp-*"))


@pytest.mark.parametrize("key", ["../outside", "a/../../outside", "/etc/passwd", ""])
def test_local_rejects_escaping_keys(tmp_path: Path, key: str) -> None:
    store = LocalStorage(tmp_path / "root")
    with pytest.raises(StorageError):
        store.put_bytes(key, b"x")


def test_local_missing_key(tmp_path: Path) -> None:
    store = LocalStorage(tmp_path)
    with pytest.raises(StorageError, match="missing"):
        store.open("nope")
    with pytest.raises(StorageError, match="missing"):
        store.size("nope")


class FakeS3:
    """Just enough of the boto3 client for S3Storage."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

        class ClientError(Exception):
            pass

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:
        self.objects[Key] = Body

    def upload_file(self, path: str, bucket: str, key: str) -> None:
        self.objects[key] = Path(path).read_bytes()

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise self.exceptions.ClientError
        return {"ContentLength": len(self.objects[Key])}

    def delete_object(self, Bucket: str, Key: str) -> None:
        self.objects.pop(Key, None)


def test_s3_prefix_and_roundtrip(tmp_path: Path) -> None:
    fake = FakeS3()
    store = S3Storage("bucket", prefix="/pixelarchive/", client=fake)
    store.put_bytes("ab/cd/x", b"data")
    assert list(fake.objects) == ["pixelarchive/ab/cd/x"]
    assert store.exists("ab/cd/x")
    assert store.size("ab/cd/x") == 4
    store.delete("ab/cd/x")
    assert not store.exists("ab/cd/x")
    with pytest.raises(StorageError):
        store.put_bytes("a/../b", b"x")
