from pixelarchive.config import Settings
from pixelarchive.storage.base import Storage, StorageError
from pixelarchive.storage.local import LocalStorage


def storage_from_settings(settings: Settings) -> Storage:
    cfg = settings.storage
    if cfg.backend == "local":
        return LocalStorage(settings.resolved_storage_path)
    if cfg.backend == "s3":
        if not cfg.bucket:
            raise StorageError("storage.bucket is required for the s3 backend")
        from pixelarchive.storage.s3 import S3Storage

        return S3Storage(
            cfg.bucket,
            prefix=cfg.prefix,
            endpoint_url=cfg.endpoint_url,
            region=cfg.region,
            access_key_id=cfg.access_key_id,
            secret_access_key=(
                cfg.secret_access_key.get_secret_value() if cfg.secret_access_key else None
            ),
        )
    raise StorageError(f"unknown storage backend: {cfg.backend}")  # pragma: no cover
