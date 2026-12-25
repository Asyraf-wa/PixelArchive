"""All photos of a share link as one zip, made while it is being sent (ADR 0029).

Each photo is drawn exactly like the link's single download, one at a time, and thrown away once
sent, so neither memory nor disk grows with the album. Database sessions last one photo: a slow
visitor does not hold a connection.
"""

import tempfile
import threading
import time
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pyvips
import structlog
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, ShareLink
from pixelarchive.services import exports, shares
from pixelarchive.storage.base import Storage

log = structlog.get_logger(__name__)

AT_ONCE = 4  # zips being sent, over all links
PER_LINK = 2  # so one busy link cannot keep the others waiting
SLOT_SECONDS = 2 * 3600.0  # a stalled visitor's place is given away after this
MISSING_NAME = "MISSING.txt"

_places: dict[uuid.UUID, tuple[uuid.UUID, float]] = {}  # zip -> its link, when it began
_places_lock = threading.Lock()


class Busy(Exception):
    """Enough zips are being sent already."""


class LinkEnded(Exception):
    """Turned off or expired while sending."""


def _take_place(link_id: uuid.UUID) -> uuid.UUID:
    now = time.monotonic()
    with _places_lock:
        for key in [k for k, (_, at) in _places.items() if now - at > SLOT_SECONDS]:
            del _places[key]
        same = sum(1 for other, _ in _places.values() if other == link_id)
        if len(_places) >= AT_ONCE or same >= PER_LINK:
            raise Busy
        place = uuid.uuid4()
        _places[place] = (link_id, now)
        return place


class _Outbox:
    """A file zipfile can write to and never seek in; what it wrote is taken out to be sent."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data = b"".join(self._parts)
        self._parts.clear()
        return data


class ShareZip:
    """Iterate to get the zip's bytes; call `close()` whether or not it was read to the end."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        storage: Storage,
        settings: Settings,
        link: ShareLink,
        photos: list[shares.Shown],
        *,
        missing_note: str,
    ) -> None:
        self._factory = session_factory
        self._storage = storage
        self._settings = settings
        self._link_id = link.id
        self._ids = [p.asset.id for p in photos]
        self._note = missing_note
        self._place = _take_place(link.id)
        self._chunks = self._make()

    def __iter__(self) -> Iterator[bytes]:
        return self._chunks

    def close(self) -> None:
        self._chunks.close()  # type: ignore[attr-defined]  # a generator
        with _places_lock:
            _places.pop(self._place, None)

    def _make(self) -> Iterator[bytes]:
        out = _Outbox()
        missing: list[str] = []
        digits = max(3, len(str(len(self._ids))))
        with (
            tempfile.TemporaryDirectory(prefix="pixelarchive-zip-") as tmp,
            zipfile.ZipFile(out, "w") as z,  # type: ignore[call-overload]
        ):
            for n, asset_id in enumerate(self._ids, 1):
                drawn = Path(tmp) / "photo.jpg"
                try:
                    name = self._draw(asset_id, drawn)
                except LinkEnded:
                    # Finish the zip: breaking off would leave one that cannot be opened.
                    missing += [str(i) for i in range(n, len(self._ids) + 1)]
                    break
                if name is None:
                    missing.append(str(n))
                    continue
                arcname = f"{n:0{digits}}-{name}"
                z.writestr(exports.zip_info(arcname, deflate=False), drawn.read_bytes())
                yield out.take()
            if missing:
                text = f"{self._note} {', '.join(missing)}\n"
                z.writestr(exports.zip_info(MISSING_NAME, deflate=True), text)
        yield out.take()
        log.info("share.zip", link=str(self._link_id), photos=len(self._ids), missing=len(missing))

    def _draw(self, asset_id: uuid.UUID, out: Path) -> str | None:
        """Write the photo to `out` and return its file name, or None when it is not to be had
        any more. What the link may show is asked again for every photo: sending takes a while."""
        with session_scope(self._factory) as s:
            link = s.get(ShareLink, self._link_id)
            if link is None or shares.state(link) != "active" or not link.allow_download:
                raise LinkEnded
            asset = s.get(Asset, asset_id)
            if asset is None or not shares.shows(s, self._settings, link, asset_id):
                return None
            try:
                shares.draw_download(s, self._storage, self._settings, link, asset, out)
            except (LookupError, OSError, pyvips.Error) as e:
                log.warning("share.zip_photo_failed", asset=str(asset_id), error=str(e))
                return None
            return exports.safe_name(shares.download_name(asset))
