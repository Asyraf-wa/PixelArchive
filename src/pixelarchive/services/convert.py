"""A photo as JPEG or WebP, made on request from the best file we have (ADR 0023)."""

import tempfile
from pathlib import Path

from pixelarchive.config import Settings
from pixelarchive.db.models import Asset, FileRole
from pixelarchive.media import convert
from pixelarchive.media.tools import MediaError
from pixelarchive.services import trash
from pixelarchive.storage.base import Storage, materialize, sha256_file


def as_format(store: Storage, settings: Settings, asset: Asset, fmt: str) -> convert.Converted:
    """Full size, with metadata. An original that already has this format is returned byte
    for byte. Raises MediaError when the photo cannot be converted (RAW, animations)."""
    with tempfile.TemporaryDirectory(prefix="pa-convert-") as tmp:
        work = Path(tmp)
        f = asset.file(FileRole.ORIGINAL)
        if f is None and trash.rebuildable(asset) is not None:
            src = trash.rebuild_into(store, settings, asset, work)  # checked there
        else:
            f = f or asset.file(FileRole.ARCHIVAL)
            if f is None:
                raise MediaError("no stored file")
            src = materialize(store, f.storage_key, work, "source" + Path(f.storage_key).suffix)
            if sha256_file(src) != f.sha256:
                raise MediaError(f"checksum mismatch: {asset.id} {f.role}")
        if asset.format == fmt and (f is None or f.role == FileRole.ORIGINAL):
            return convert.Converted(src.read_bytes(), fmt)
        return convert.convert(src, fmt)
