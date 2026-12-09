"""S3-compatible storage (MinIO, Backblaze B2, AWS). Needs the `s3` extra (boto3)."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast

from pixelarchive.storage.base import StorageError


class S3Storage:
    def __init__(
        self,
        bucket: str,
        *,
        prefix: str = "",
        endpoint_url: str | None = None,
        region: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        client: Any = None,
    ) -> None:
        if client is None:
            try:
                import boto3
            except ImportError as e:  # pragma: no cover
                raise StorageError("S3 storage needs: pip install 'pixelarchive[s3]'") from e
            client = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                region_name=region,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
            )
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""

    def _k(self, key: str) -> str:
        if ".." in key.split("/"):
            raise StorageError(f"bad key: {key!r}")
        return self.prefix + key

    def put_file(self, key: str, src: Path) -> int:
        self.client.upload_file(str(src), self.bucket, self._k(key))
        return src.stat().st_size

    def put_bytes(self, key: str, data: bytes) -> int:
        self.client.put_object(Bucket=self.bucket, Key=self._k(key), Body=data)
        return len(data)

    def open(self, key: str) -> BinaryIO:
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=self._k(key))
        except self.client.exceptions.NoSuchKey as e:
            raise StorageError(f"missing key: {key}") from e
        return cast(BinaryIO, obj["Body"])

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._k(key))
        except self.client.exceptions.ClientError:
            return False
        return True

    def size(self, key: str) -> int:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=self._k(key))
        except self.client.exceptions.ClientError as e:
            raise StorageError(f"missing key: {key}") from e
        return int(head["ContentLength"])

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._k(key))

    def iter_keys(self, prefix: str = "") -> Iterator[str]:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self._k(prefix)):
            for item in page.get("Contents", []):
                yield item["Key"][len(self.prefix) :]
