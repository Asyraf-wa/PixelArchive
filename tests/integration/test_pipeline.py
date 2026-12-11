"""End to end on SQLite and PostgreSQL: ingest → process → compress → trash → purge → restore."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Asset,
    AssetStatus,
    AuditLog,
    CompressionMode,
    FileRole,
    Job,
    JobStatus,
    OriginalState,
)
from pixelarchive.jobs import Worker
from pixelarchive.services.collections import create_collection
from pixelarchive.services.duplicates import near_duplicate_groups
from pixelarchive.services.fixity import check_due
from pixelarchive.services.ingest import Ingestor, iter_image_files
from pixelarchive.services.trash import purge_due, restore
from pixelarchive.storage import LocalStorage, sha256_file
from tests.fixtures.images import CAMERA_TAGS, jpeg, picture, save


@pytest.fixture
def storage(settings: Settings) -> LocalStorage:
    return LocalStorage(settings.resolved_storage_path)


@pytest.fixture
def ingestor(
    session_factory: sessionmaker[Session], storage: LocalStorage, settings: Settings
) -> Ingestor:
    return Ingestor(session_factory, storage, settings)


@pytest.fixture
def worker(session_factory: sessionmaker[Session], settings: Settings) -> Worker:
    w = Worker(session_factory, settings, queues=["cpu", "io"], worker_id="test")
    yield w  # type: ignore[misc]
    w.close()


def _asset(sf: sessionmaker[Session], asset_id: object) -> Asset:
    with sf() as s:
        a = s.get(Asset, asset_id, options=[selectinload(Asset.files), selectinload(Asset.meta)])
        assert a is not None
        return a


def test_iter_image_files(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / ".hidden").mkdir()
    for name in ("a.JPG", "sub/b.png", ".hidden/c.jpg", "notes.txt", ".d.jpg", "sub/e.CR3"):
        (tmp_path / name).write_bytes(b"x")
    found = [p.relative_to(tmp_path).as_posix() for p in iter_image_files([tmp_path])]
    assert found == ["a.JPG", "sub/b.png", "sub/e.CR3"]
    assert [p.name for p in iter_image_files([tmp_path], recursive=False)] == ["a.JPG"]


def test_ingest_process_compress(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    storage: LocalStorage,
) -> None:
    src = jpeg(tmp_path / "launch.jpg", tags=CAMERA_TAGS)
    r = ingestor.ingest_file(src, actor="test")
    assert r.status == "new"
    assert r.asset_id is not None

    assert worker.run_until_idle() == 3  # process, compress, search refresh (cpu + io queues)
    with session_scope(session_factory) as s:
        queued = s.scalars(select(Job.kind).where(Job.queue == "gpu")).all()
    assert queued == ["analysis.run"] * 4  # embed, detect, caption, ocr wait for the model queue
    a = _asset(session_factory, r.asset_id)
    assert a.status == AssetStatus.READY
    assert a.taken_at == datetime(2024, 3, 12, 6, 5, 33, tzinfo=UTC)
    assert a.taken_at_source == "Composite:SubSecDateTimeOriginal"
    assert a.phash is not None
    assert a.meta is not None
    assert a.meta.camera_model == "EOS R6"
    assert a.meta.gps_lat == pytest.approx(3.139)
    roles = {f.role for f in a.files}
    assert roles == {"original", "archival", "thumb_s", "thumb_m", "access", "xmp"}
    assert a.meta.city == "Kuala Lumpur"
    archival = a.file(FileRole.ARCHIVAL)
    assert archival is not None
    assert archival.exactness == "bytes"
    assert archival.bytes < a.bytes_original
    # No collection: the library default removes originals the archival file rebuilds exactly
    # (ADR 0014); they wait in trash first.
    assert a.original_state == OriginalState.TRASH
    for f in a.files:
        assert storage.exists(f.storage_key)
        assert sha256_file(storage.local_path(f.storage_key)) == f.sha256

    with session_factory() as s:
        actions = set(s.scalars(select(AuditLog.action)))
    assert {"asset.ingest", "asset.compress"} <= actions


def test_duplicates_and_skips(tmp_path: Path, ingestor: Ingestor) -> None:
    src = jpeg(tmp_path / "a.jpg")
    copy = tmp_path / "copy.jpg"
    copy.write_bytes(src.read_bytes())
    junk = tmp_path / "junk.jpg"
    junk.write_bytes(b"nope")
    first = ingestor.ingest_file(src)
    again = ingestor.ingest_file(copy)
    assert (first.status, again.status) == ("new", "duplicate")
    assert again.asset_id == first.asset_id
    assert ingestor.ingest_file(junk).status == "skipped"


def test_remove_originals_trash_purge_restore(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    storage: LocalStorage,
    settings: Settings,
) -> None:
    with session_scope(session_factory) as s:
        cid = create_collection(s, "Events 2024", actor="test", remove_originals=True).id
    src = jpeg(tmp_path / "event.jpg", tags=CAMERA_TAGS)
    asset_id = ingestor.ingest_file(src, collection_id=cid).asset_id
    worker.run_until_idle()

    a = _asset(session_factory, asset_id)
    assert a.original_state == OriginalState.TRASH
    original = next(f for f in a.files if f.role == FileRole.ORIGINAL)
    assert original.trashed_at is not None
    assert storage.exists(original.storage_key)  # still on disk during retention

    # Not due yet: nothing is deleted.
    with session_scope(session_factory) as s:
        assert purge_due(s, storage, settings).purged == 0
    later = datetime.now(UTC) + timedelta(days=settings.compression.trash_days + 1)
    with session_scope(session_factory) as s:
        report = purge_due(s, storage, settings, now=later)
    assert report.purged == 1
    assert not storage.exists(original.storage_key)
    a = _asset(session_factory, asset_id)
    assert a.original_state == OriginalState.RECONSTRUCTIBLE
    assert a.file(FileRole.ORIGINAL) is None

    with session_scope(session_factory) as s:
        msg = restore(s, storage, settings, a.id, actor="test")
    assert "byte-exact" in msg
    a = _asset(session_factory, asset_id)
    restored = a.file(FileRole.ORIGINAL)
    assert restored is not None
    assert sha256_file(storage.local_path(restored.storage_key)) == sha256_file(src)
    assert a.original_state == OriginalState.KEPT


def test_purge_refuses_when_archival_is_damaged(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    storage: LocalStorage,
    settings: Settings,
) -> None:
    with session_scope(session_factory) as s:
        cid = create_collection(s, "X", actor="test", remove_originals=True).id
    asset_id = ingestor.ingest_file(jpeg(tmp_path / "x.jpg"), collection_id=cid).asset_id
    worker.run_until_idle()
    a = _asset(session_factory, asset_id)
    archival = a.file(FileRole.ARCHIVAL)
    assert archival is not None
    storage.local_path(archival.storage_key).write_bytes(b"bit rot")
    with session_scope(session_factory) as s:
        report = purge_due(s, storage, settings, ignore_retention=True)
    assert report.purged == 0
    assert report.blocked
    original = next(
        f for f in _asset(session_factory, asset_id).files if f.role == FileRole.ORIGINAL
    )
    assert storage.exists(original.storage_key)


def test_restore_from_trash(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    storage: LocalStorage,
    settings: Settings,
) -> None:
    with session_scope(session_factory) as s:
        cid = create_collection(s, "Y", actor="test", remove_originals=True).id
    asset_id = ingestor.ingest_file(jpeg(tmp_path / "y.jpg"), collection_id=cid).asset_id
    worker.run_until_idle()
    with session_scope(session_factory) as s:
        assert restore(s, storage, settings, asset_id, actor="test") == "restored from trash"  # type: ignore[arg-type]
    a = _asset(session_factory, asset_id)
    assert a.original_state == OriginalState.KEPT
    assert a.file(FileRole.ORIGINAL) is not None


def test_balanced_collection_never_trashes_on_rejection(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    settings: Settings,
) -> None:
    settings.compression.balanced_threshold = 101  # impossible: every encode is rejected
    with session_scope(session_factory) as s:
        cid = create_collection(
            s, "Strict", actor="test", mode=CompressionMode.BALANCED, remove_originals=True
        ).id
    asset_id = ingestor.ingest_file(save(picture(), tmp_path / "s.png"), collection_id=cid).asset_id
    worker.run_until_idle()
    a = _asset(session_factory, asset_id)
    assert a.original_state == OriginalState.KEPT
    assert a.file(FileRole.ARCHIVAL) is None
    original = a.file(FileRole.ORIGINAL)
    assert original is not None
    assert original.details is not None
    assert original.details["compression"]["outcome"] == "rejected"


def test_fixity_detects_corruption(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    storage: LocalStorage,
    settings: Settings,
) -> None:
    asset_id = ingestor.ingest_file(jpeg(tmp_path / "f.jpg")).asset_id
    worker.run_until_idle()
    with session_scope(session_factory) as s:
        report = check_due(s, storage, settings)
    assert report.checked == 6  # original, archival, three renditions, XMP sidecar
    assert report.failed == []
    with session_scope(session_factory) as s:
        assert check_due(s, storage, settings).checked == 0  # all recently verified

    thumb = _asset(session_factory, asset_id).file(FileRole.THUMB_S)
    assert thumb is not None
    storage.local_path(thumb.storage_key).write_bytes(b"corrupt")
    with session_scope(session_factory) as s:
        report = check_due(s, storage, settings, check_all=True)
    assert len(report.failed) == 1
    with session_factory() as s:
        assert s.scalar(select(AuditLog).where(AuditLog.action == "fixity.failed")) is not None


def test_failed_processing_marks_asset(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
    storage: LocalStorage,
) -> None:
    asset_id = ingestor.ingest_file(jpeg(tmp_path / "t.jpg")).asset_id
    a = _asset(session_factory, asset_id)
    original = a.file(FileRole.ORIGINAL)
    assert original is not None
    storage.local_path(original.storage_key).write_bytes(b"truncated")
    worker.run_until_idle()
    a = _asset(session_factory, asset_id)
    assert a.status == AssetStatus.FAILED
    assert a.error
    with session_factory() as s:
        job = s.scalar(select(Job).where(Job.kind == "asset.process"))
        assert job is not None
        assert job.status == JobStatus.DEAD  # permanent: not retried


def test_near_duplicate_groups(
    tmp_path: Path,
    ingestor: Ingestor,
    worker: Worker,
    session_factory: sessionmaker[Session],
) -> None:
    base = picture(seed=0.2)
    ingestor.ingest_file(save(base, tmp_path / "big.jpg", Q=92))
    ingestor.ingest_file(save(base.resize(0.5), tmp_path / "small.jpg", Q=70))
    ingestor.ingest_file(save(picture(seed=0.8).flip("vertical"), tmp_path / "other.jpg"))
    worker.run_until_idle()
    with session_factory() as s:
        groups = near_duplicate_groups(s)
        assert len(groups) == 1
        names = {s.get(Asset, i).original_filename for i in groups[0]}  # type: ignore[union-attr]
    assert names == {"big.jpg", "small.jpg"}
