"""Backup and restore of the whole archive: the database and every stored file (ADR 0026).

A backup folder holds:

    pixelarchive-backup.json      says what this folder is and which archive it belongs to
    files/ab/cd/<sha256>.<ext>    every stored file once, named by its own checksum
    snapshots/<time>/             db.jsonl.gz, files.json.gz and manifest.json

Files are shared by all snapshots, so each run copies only what is new. A file is checked while
it is copied: a damaged one never enters the backup, nor replaces a good copy there. The first
backup into a folder is made by hand, which also marks the folder; the daily job refuses an
unmarked one, so it does not fill the system disk when an external drive is not mounted.
"""

import contextlib
import gzip
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import Connection, Engine, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive import __version__
from pixelarchive.config import Settings
from pixelarchive.db import dump
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Asset, Embedding, File, Job, JobStatus, Setting, User
from pixelarchive.i18n import N_
from pixelarchive.jobs import JobContext, PermanentError, enqueue, handler
from pixelarchive.services import audit, mail, resources
from pixelarchive.storage import Storage, StorageError, cas_key, sha256_file
from pixelarchive.timeutil import utcnow

log = structlog.get_logger(__name__)

MARKER = "pixelarchive-backup.json"
FORMAT = 1
DB, FILES, MANIFEST = "db.jsonl.gz", "files.json.gz", "manifest.json"
PARTIAL = ".partial-"
DAMAGED = ".damaged"
LIBRARY_KEY = "backup.library"
STATUS_KEY = "backup.status"
_CHUNK = 1024 * 1024
_EXT = re.compile(r"^\.[a-z0-9]{1,8}$")
# Not sent again from a restored copy, perhaps weeks later or from a test machine.
_SENDS = ("mail.send", "invite.mail", "reset.mail", "webhook.deliver")

Progress = Callable[[int, int], None]  # files done, files in all


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class Item:
    """A stored file: where the archive keeps it, and what it must contain."""

    key: str
    sha256: str
    bytes: int

    @property
    def path(self) -> str:
        ext = Path(self.key).suffix.lower()
        return cas_key(self.sha256, ext if _EXT.match(ext) else "")


@dataclass
class Report:
    snapshot: str = ""
    files: int = 0
    copied: int = 0
    copied_bytes: int = 0
    removed: int = 0  # files no snapshot needs any more
    problems: list[str] = field(default_factory=list)


# ---- the folder --------------------------------------------------------------------------------


def _marker(folder: Path) -> dict[str, Any]:
    try:
        data = json.loads((folder / MARKER).read_text())
    except FileNotFoundError as e:
        raise BackupError(
            f"{folder} is not a backup folder ({MARKER} is missing). Is the drive mounted?"
        ) from e
    except (OSError, ValueError) as e:
        raise BackupError(f"cannot read {folder / MARKER}: {e}") from e
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise BackupError(f"{folder} was written by another version of PixelArchive")
    return data


def _library_id(session_factory: sessionmaker[Session]) -> str:
    """This archive's own id, so two archives never share (and tidy) one folder."""
    with session_scope(session_factory) as s:
        row = s.get(Setting, LIBRARY_KEY)
        if row is None:
            row = Setting(key=LIBRARY_KEY, value=str(uuid.uuid4()))
            s.add(row)
        return str(row.value)


def _prepare(folder: Path, library: str, settings: Settings, *, create: bool) -> None:
    inside = folder.resolve()
    for own in (settings.library_path.resolve(), settings.resolved_storage_path):
        if inside == own or inside.is_relative_to(own) or own.is_relative_to(inside):
            raise BackupError(f"the backup folder must be outside the library ({own})")
    if not (folder / MARKER).exists() and create:
        if folder.exists() and any(p.name != "lost+found" for p in folder.iterdir()):
            raise BackupError(f"{folder} is not empty and is not a backup folder")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_json(folder / MARKER, {"format": FORMAT, "library": library})
    if _marker(folder).get("library") != library:
        raise BackupError(f"{folder} holds the backup of another archive")


def _write_json(path: Path, data: object) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as out:
        json.dump(data, out, indent=1)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """One backup, check or restore at a time per folder."""
    try:
        import fcntl
    except ImportError:  # Windows
        yield
        return
    with (folder / ".lock").open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise BackupError(f"another backup is using {folder}") from e
        except OSError:  # some network drives have no locks
            log.warning("backup.no_lock", folder=str(folder))
        yield


def snapshots(folder: Path) -> list[str]:
    """Finished snapshots, oldest first."""
    root = folder / "snapshots"
    if not root.is_dir():
        return []
    return sorted(p.parent.name for p in root.glob(f"[0-9]*/{MANIFEST}"))


def manifest(folder: Path, name: str) -> dict[str, Any]:
    try:
        data = json.loads((folder / "snapshots" / name / MANIFEST).read_text())
    except (OSError, ValueError) as e:
        raise BackupError(f"cannot read snapshot {name}: {e}") from e
    if not isinstance(data, dict):
        raise BackupError(f"cannot read snapshot {name}")
    return data


def _check_part(folder: Path, name: str, part: str) -> Path:
    """The path of a snapshot's own file, after comparing it with its recorded checksum."""
    path = folder / "snapshots" / name / part
    want = manifest(folder, name).get("sha256", {}).get(part)
    if not path.is_file() or sha256_file(path) != want:
        raise BackupError(f"snapshot {name} is damaged: {part} does not match its checksum")
    return path


def _items(folder: Path, name: str) -> list[Item]:
    with gzip.open(_check_part(folder, name, FILES), "rt", encoding="utf-8") as f:
        return [Item(str(k), str(sha), int(n)) for k, sha, n in json.load(f)]


# ---- back up -----------------------------------------------------------------------------------


@contextlib.contextmanager
def _one_moment(engine: Engine) -> Iterator[Connection]:
    """A connection whose reads all see the same moment, while others go on writing."""
    if engine.dialect.name == "postgresql":
        with (
            engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
            conn.begin(),
        ):
            yield conn
        return
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")  # Python's sqlite3 does not begin one for reads
        try:
            yield conn
        finally:
            conn.rollback()


def _copy(src: Any, dest: Path, sha256: str) -> int | None:
    """Copy a stream to `dest` if it has this checksum. Bytes written, or None."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    tmp = Path(tmp_name)
    try:
        h, n = hashlib.sha256(), 0
        with os.fdopen(fd, "wb") as out:
            for chunk in iter(lambda: src.read(_CHUNK), b""):
                h.update(chunk)
                out.write(chunk)
                n += len(chunk)
            out.flush()
            os.fsync(out.fileno())
        if h.hexdigest() != sha256:
            return None
        os.replace(tmp, dest)
        return n
    finally:
        tmp.unlink(missing_ok=True)


def _has(path: Path, size: int) -> bool:
    try:
        return path.stat().st_size == size
    except OSError:
        return False


def run(
    engine: Engine,
    session_factory: sessionmaker[Session],
    storage: Storage,
    settings: Settings,
    folder: Path,
    *,
    create: bool = True,
    keep: int | None = None,
    progress: Progress | None = None,
) -> Report:
    """Back up into `folder`. Raises BackupError when nothing could be saved; files that could
    not be copied are listed in the report and the snapshot stays usable without them."""
    _prepare(folder, _library_id(session_factory), settings, create=create)
    with _locked(folder):
        root = folder / "snapshots"
        # Password hashes and private photos: for this user only, whatever the folder allows.
        root.mkdir(exist_ok=True, mode=0o700)
        (folder / "files").mkdir(exist_ok=True, mode=0o700)
        for left in root.glob(f"{PARTIAL}*"):  # of a run that was stopped; we hold the lock
            shutil.rmtree(left)
        work = root / f"{PARTIAL}{uuid.uuid4().hex}"
        work.mkdir()
        try:
            return _run(engine, session_factory, storage, settings, folder, work, keep, progress)
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _run(
    engine: Engine,
    session_factory: sessionmaker[Session],
    storage: Storage,
    settings: Settings,
    folder: Path,
    work: Path,
    keep: int | None,
    progress: Progress | None,
) -> Report:
    started = utcnow()
    # The database first: files are never changed, so those it names are still there after.
    with _one_moment(engine) as conn:
        revision = conn.scalar(text("SELECT version_num FROM alembic_version"))
        counts = dump.write(conn, work / DB)
        rows = conn.execute(select(File.storage_key, File.sha256, File.bytes)).all()
    items = sorted({Item(k, sha, n) for k, sha, n in rows}, key=lambda i: (i.key, i.sha256))
    with gzip.open(work / FILES, "wt", encoding="utf-8") as f:
        json.dump([[i.key, i.sha256, i.bytes] for i in items], f)

    todo = [i for i in items if not _has(folder / "files" / i.path, i.bytes)]
    need, free = sum(i.bytes for i in todo), shutil.disk_usage(folder).free
    if need > free:
        raise BackupError(
            f"not enough space in {folder}: {need / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free"
        )
    report = Report(files=len(items))
    for n, item in enumerate(todo):
        if progress is not None:
            progress(n, len(todo))
        problem = _save(storage, item, folder / "files" / item.path, report)
        if problem and _still_wanted(session_factory, item):
            report.problems.append(f"{item.key}: {problem}")
    if progress is not None:
        progress(len(todo), len(todo))

    _write_json(
        work / MANIFEST,
        {
            "format": FORMAT,
            "version": __version__,
            "revision": revision,
            "database": engine.dialect.name,
            "started_at": started.isoformat(),
            "finished_at": utcnow().isoformat(),
            "rows": counts,
            "files": len(items),
            "bytes": sum(i.bytes for i in items),
            "problems": report.problems,
            "sha256": {part: sha256_file(work / part) for part in (DB, FILES)},
        },
    )
    report.snapshot = _name(work.parent, started)
    os.replace(work, work.parent / report.snapshot)
    if not report.problems:  # otherwise older snapshots may hold what this one lacks
        report.removed = _tidy(folder, keep or settings.backup.keep)
    log.info(
        "backup.done",
        snapshot=report.snapshot,
        files=report.files,
        copied=report.copied,
        problems=len(report.problems),
    )
    return report


def _save(storage: Storage, item: Item, dest: Path, report: Report) -> str | None:
    """Copy one file into the backup. What went wrong with the stored file, or None."""
    if _has(dest, item.bytes):  # two photos may share a file
        return None
    try:
        src = storage.open(item.key)
    except (StorageError, OSError) as e:
        return f"cannot be read ({e})"
    with contextlib.closing(src):
        n = _copy(src, dest, item.sha256)
    if n is None:
        return "does not match its checksum"
    report.copied += 1
    report.copied_bytes += n
    return None


def _still_wanted(session_factory: sessionmaker[Session], item: Item) -> bool:
    """False when the file was deleted or replaced while the backup ran: not a problem."""
    q = select(File.id).where(File.storage_key == item.key, File.sha256 == item.sha256).limit(1)
    with session_factory() as s:
        return s.scalar(q) is not None


def _name(root: Path, when: datetime) -> str:
    base = name = when.strftime("%Y%m%dT%H%M%SZ")
    n = 1
    while (root / name).exists():
        n += 1
        name = f"{base}-{n}"
    return name


def _tidy(folder: Path, keep: int) -> int:
    """Drop snapshots beyond the newest `keep`, then files none of the others need."""
    names = snapshots(folder)
    kept = names[-keep:]
    wanted = {i.path for name in kept for i in _items(folder, name)}  # raises before deleting
    for name in names[:-keep]:
        shutil.rmtree(folder / "snapshots" / name)
    removed = 0
    root = folder / "files"
    for path in list(root.rglob("*")):
        if path.is_file() and path.relative_to(root).as_posix() not in wanted:
            path.unlink()
            removed += 1
    return removed


# ---- check -------------------------------------------------------------------------------------


@dataclass
class VerifyReport:
    snapshots: int = 0
    files: int = 0
    problems: list[str] = field(default_factory=list)


def verify(folder: Path, *, progress: Progress | None = None) -> VerifyReport:
    """Read the whole backup again and compare every checksum. A damaged file is renamed to
    `….damaged`, so the next backup copies it afresh."""
    _marker(folder)
    names = snapshots(folder)
    if not names:
        raise BackupError(f"{folder} holds no finished backup")
    report = VerifyReport(snapshots=len(names))
    with _locked(folder):
        items: dict[str, Item] = {}
        for name in names:
            known = set(manifest(folder, name).get("problems", []))
            for part in (DB, FILES):
                try:
                    _check_part(folder, name, part)
                except BackupError as e:
                    report.problems.append(str(e))
                    continue
                if part == FILES:
                    items.update((i.path, i) for i in _items(folder, name))
            report.problems += [f"snapshot {name}: {p}" for p in sorted(known)]
        for n, (rel, item) in enumerate(sorted(items.items())):
            if progress is not None:
                progress(n, len(items))
            path = folder / "files" / rel
            report.files += 1
            if not path.is_file():
                report.problems.append(f"{rel}: missing")
            elif sha256_file(path) != item.sha256:
                path.rename(path.with_name(path.name + DAMAGED))
                report.problems.append(f"{rel}: damaged")
        if progress is not None:
            progress(len(items), len(items))
    return report


# ---- restore -----------------------------------------------------------------------------------


@dataclass
class RestoreReport:
    snapshot: str
    photos: int = 0
    files: int = 0
    problems: list[str] = field(default_factory=list)


def _refuse_unless_empty(engine: Engine) -> None:
    from sqlalchemy import inspect

    names = set(inspect(engine).get_table_names())
    with engine.connect() as conn:
        for model in (User, Asset):
            table = model.__tablename__
            if table in names and conn.scalar(select(func.count()).select_from(text(table))):
                raise BackupError(
                    f"this archive is not empty ({table}). Restore only into a new, empty one"
                )


def _at_revision(url: str, revision: str) -> None:
    """Bring the (empty) database to the revision the backup was made with."""
    from alembic.script import ScriptDirectory
    from alembic.util import CommandError

    from pixelarchive.db import migrate

    try:
        ScriptDirectory.from_config(migrate.alembic_config(url)).get_revision(revision)
    except CommandError as e:
        raise BackupError(
            "the backup comes from a newer PixelArchive; upgrade this one first"
        ) from e
    if migrate.current(url) not in (None, revision):
        migrate.downgrade(url, "base")
    migrate.upgrade(url, revision)


def restore(
    engine: Engine,
    session_factory: sessionmaker[Session],
    storage: Storage,
    settings: Settings,
    folder: Path,
    *,
    snapshot: str | None = None,
    progress: Progress | None = None,
) -> RestoreReport:
    """Fill a new, empty archive from a backup. Files first, then the database in one
    transaction: when it stops halfway the archive is still empty and it can run again."""
    from pixelarchive.db import migrate

    _marker(folder)
    names = snapshots(folder)
    if not names:
        raise BackupError(f"{folder} holds no finished backup")
    name = snapshot or names[-1]
    if name not in names:
        raise BackupError(f"no snapshot {name!r}; there are: {', '.join(names)}")
    _refuse_unless_empty(engine)
    info = manifest(folder, name)
    dump_path = _check_part(folder, name, DB)
    items = _items(folder, name)
    report = RestoreReport(name)
    url = settings.resolved_database_url
    _at_revision(url, str(info["revision"]))
    for n, item in enumerate(items):
        if progress is not None:
            progress(n, len(items))
        problem = _put_back(storage, item, folder / "files" / item.path)
        if problem:
            report.problems.append(f"{item.key}: {problem}")
        else:
            report.files += 1
    if progress is not None:
        progress(len(items), len(items))
    _refuse_unless_empty(engine)  # copying took a while; someone may have used /setup
    with engine.begin() as conn:
        dump.load(conn, dump_path)
    migrate.upgrade(url)
    with session_scope(session_factory) as s:
        report.photos = s.scalar(select(func.count()).select_from(Asset)) or 0
        _after_load(s)
        audit.record(
            s,
            actor="cli",
            action="backup.restored",
            entity="archive",
            after={
                "snapshot": name,
                "photos": report.photos,
                "files": report.files,
                "problems": len(report.problems),
            },
        )
    return report


def _put_back(storage: Storage, item: Item, src: Path) -> str | None:
    if storage.exists(item.key):  # from an earlier try; never overwrite a stored file
        h = hashlib.sha256()
        with contextlib.closing(storage.open(item.key)) as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                h.update(chunk)
        return None if h.hexdigest() == item.sha256 else "another file is already stored there"
    if not src.is_file():
        return "missing from the backup"
    if sha256_file(src) != item.sha256:
        return "damaged in the backup"
    storage.put_file(item.key, src)
    return None


def _after_load(s: Session) -> None:
    """What the dump does not hold: search indexes, and jobs of workers that no longer run."""
    from pixelarchive.services.search import vectors

    if s.get_bind().dialect.name == "sqlite":
        s.execute(text("DELETE FROM search_fts"))
        s.execute(
            text("INSERT INTO search_fts (asset_id, text) SELECT asset_id, text FROM search_docs")
        )
    for model, dim in s.execute(select(Embedding.model, Embedding.dim).distinct()).all():
        vectors.ensure_index(s, model, dim)
    s.execute(
        update(Job)
        .where(Job.status == JobStatus.RUNNING)
        .values(status=JobStatus.QUEUED, locked_by=None)
    )
    s.execute(
        update(Job)
        .where(Job.status.in_([JobStatus.QUEUED, JobStatus.FAILED]), Job.kind.in_(_SENDS))
        .values(status=JobStatus.DEAD, last_error="Not sent: restored from a backup.")
    )


# ---- daily job and its status ------------------------------------------------------------------


@dataclass
class Status:
    """The last attempt and the last success, kept in the `settings` table."""

    finished_at: str | None = None  # last attempt, ISO time
    error: str | None = None  # why it failed; None when it worked
    success_at: str | None = None
    snapshot: str | None = None
    files: int = 0
    problems: int = 0  # files that could not be copied
    folder: str | None = None

    @property
    def success(self) -> datetime | None:
        return datetime.fromisoformat(self.success_at) if self.success_at else None

    @property
    def ok(self) -> bool:
        return self.error is None and not self.problems


def status(s: Session) -> Status:
    row = s.get(Setting, STATUS_KEY)
    if row is None or not isinstance(row.value, dict):
        return Status()
    known = Status.__dataclass_fields__
    return Status(**{k: v for k, v in row.value.items() if k in known})


def warning(s: Session, settings: Settings) -> str | None:
    """What admins should know on every page, or None."""
    if settings.backup.path is None:
        return None
    st = status(s)
    if st.error is not None:
        return N_("The last backup failed.")
    if st.problems:
        return N_("The last backup is missing some files.")
    limit = utcnow() - timedelta(days=settings.backup.warn_days)
    if st.success is None:
        return N_("Automatic backups start after the first one: run pixelarchive backup run.")
    if st.success < limit:
        return N_("The last backup is too old.")
    return None


def record_result(
    s: Session,
    settings: Settings,
    folder: Path,
    *,
    actor: str,
    report: Report | None = None,
    error: str | None = None,
) -> bool:
    """Store how a backup went and email the admins when it starts failing. True if mailed."""
    before = status(s)
    now = utcnow().isoformat()
    st = Status(now, error, before.success_at, before.snapshot, before.files, 0, str(folder))
    if report is not None:
        st.success_at, st.snapshot = now, report.snapshot
        st.files, st.problems = report.files, len(report.problems)
    row = s.get(Setting, STATUS_KEY)
    if row is None:
        s.add(Setting(key=STATUS_KEY, value=asdict(st)))
    else:
        row.value = asdict(st)
    audit.record(
        s,
        actor=actor,
        action="backup.done" if report is not None else "backup.failed",
        entity="archive",
        after=asdict(st),
    )
    if st.ok or not before.ok or not mail.enabled(settings):
        return False
    lines = ["The backup of PixelArchive needs attention.", "", f"Folder: {folder}"]
    if error:
        lines.append(f"It failed: {error}")
    if report is not None:
        lines.append(f"{len(report.problems)} file(s) could not be copied:")
        lines += [f"- {p}" for p in report.problems[:50]]
    lines += ["", f"Last backup that finished: {st.success_at or 'none'}"]
    return mail.queue_mail(
        s,
        mail.recipients(s, settings),
        "[PixelArchive] The backup needs attention",
        "\n".join(lines) + "\n",
    )


def schedule(s: Session, settings: Settings) -> None:
    """Queue the next backup when one is due; called on every maintenance tick."""
    if settings.backup.path is None:
        return
    slot = int(utcnow().timestamp() // (settings.backup.interval_hours * 3600))
    enqueue(
        s,
        "maintenance.backup",
        {},
        dedupe_key=f"maintenance:backup:{settings.backup.interval_hours}h:{slot}",
    )


@handler("maintenance.backup", queue="io")
def backup_job(ctx: JobContext, payload: dict[str, Any]) -> dict[str, Any]:
    folder = ctx.settings.backup.path
    if folder is None:
        return {"skipped": "backup.path is empty"}
    with session_scope(ctx.session_factory) as s:
        first = status(s).success_at is None
    if first and not (folder / MARKER).exists():  # just set up: nothing has failed yet
        return {"skipped": "make the first backup with `pixelarchive backup run`"}
    engine = ctx.session_factory.kw["bind"]
    try:
        report = run(
            engine, ctx.session_factory, resources.storage(ctx), ctx.settings, folder, create=False
        )
    except (BackupError, OSError) as e:  # tried again at the next interval
        with session_scope(ctx.session_factory) as s:
            record_result(s, ctx.settings, folder, actor=audit.SYSTEM, error=str(e))
        raise PermanentError(str(e)) from e
    with session_scope(ctx.session_factory) as s:
        record_result(s, ctx.settings, folder, actor=audit.SYSTEM, report=report)
    return {
        "snapshot": report.snapshot,
        "files": report.files,
        "copied": report.copied,
        "problems": len(report.problems),
    }
