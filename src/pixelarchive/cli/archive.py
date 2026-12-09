"""Archive commands: ingest, process, collections, compress, fixity, duplicates, trash, show."""

import uuid
from pathlib import Path
from typing import Annotated

import typer
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from pixelarchive.app_state import AppState
from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import (
    Asset,
    AssetStatus,
    Collection,
    CompressionMode,
    File,
    FileRole,
    Job,
)

collections_app = typer.Typer(
    help="Collections and their compression policy.", no_args_is_help=True
)
trash_app = typer.Typer(help="Originals waiting in trash.", no_args_is_help=True)
app.add_typer(collections_app, name="collections")
app.add_typer(trash_app, name="trash")

CLI_ACTOR = "cli"


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"  # pragma: no cover


def _run_jobs(state: AppState) -> int:
    from pixelarchive.jobs import Worker

    w = Worker(state.session_factory, state.settings, queues=["cpu", "io"], worker_id="cli")
    try:
        with console.status("processing…"):
            return w.run_until_idle()
    finally:
        w.close()


@app.command()
def ingest(
    paths: Annotated[list[Path], typer.Argument(help="Files or folders", exists=True)],
    collection: Annotated[
        str | None, typer.Option("--collection", "-c", help="Collection slug")
    ] = None,
    recursive: Annotated[bool, typer.Option(help="Walk sub-folders")] = True,
    process: Annotated[
        bool, typer.Option("--process", "-p", help="Process now in this command (no worker needed)")
    ] = False,
) -> None:
    """Add images to the archive. Exact duplicates are detected and skipped."""
    from pixelarchive.services.collections import get_collection
    from pixelarchive.services.ingest import Ingestor, iter_image_files

    state = _state()
    collection_id = None
    if collection:
        with state.session_factory() as s:
            try:
                collection_id = get_collection(s, collection).id
            except LookupError as e:
                console.print(f"[red]{e}[/]")
                raise typer.Exit(1) from e
    files = list(iter_image_files(paths, recursive=recursive))
    if not files:
        console.print("[yellow]no image files found[/]")
        raise typer.Exit(1)
    ingestor = Ingestor(state.session_factory, state.storage, state.settings)
    counts = {"new": 0, "duplicate": 0, "skipped": 0}
    skipped: list[str] = []
    with Progress(
        TextColumn("ingesting"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as bar:
        task = bar.add_task("ingest", total=len(files))
        for f in files:
            r = ingestor.ingest_file(f, collection_id=collection_id, actor=CLI_ACTOR)
            counts[r.status] += 1
            if r.status == "skipped":
                skipped.append(f"{f}: {r.reason}")
            bar.advance(task)
    console.print(
        f"[green]✓[/] {counts['new']} new · {counts['duplicate']} duplicate · "
        f"{counts['skipped']} skipped"
    )
    for line in skipped[:20]:
        console.print(f"  [yellow]skipped[/] {line}")
    if process:
        n = _run_jobs(state)
        console.print(f"[green]✓[/] processed {n} jobs")
    elif counts["new"]:
        console.print("processing is queued: run [bold]pixelarchive worker[/] (or use --process)")


@app.command("process")
def process_queue() -> None:
    """Run queued jobs in this process until the queue is empty."""
    n = _run_jobs(_state())
    console.print(f"[green]✓[/] processed {n} jobs")


@app.command()
def status() -> None:
    """Archive totals: assets, storage, compression savings, jobs."""
    state = _state()
    with state.session_factory() as s:
        by_status = dict(s.execute(select(Asset.status, func.count()).group_by(Asset.status)).all())
        by_role = {
            r: (n, b or 0)
            for r, n, b in s.execute(
                select(File.role, func.count(), func.sum(File.bytes))
                .where(File.trashed_at.is_(None))
                .group_by(File.role)
            ).all()
        }
        trashed = s.execute(
            select(func.count(), func.sum(File.bytes)).where(File.trashed_at.is_not(None))
        ).one()
        originals_total = s.scalar(select(func.sum(Asset.bytes_original))) or 0
        jobs = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        failed_fixity = (
            s.scalar(select(func.count()).where(File.fixity_failed_at.is_not(None))) or 0
        )
        # What the archive costs now: archival files + originals still kept (not trash).
        archival_bytes = by_role.get(FileRole.ARCHIVAL, (0, 0))[1]
        kept_originals = by_role.get(FileRole.ORIGINAL, (0, 0))[1]
        compressed_originals = (
            s.scalar(
                select(func.sum(Asset.bytes_original)).where(
                    Asset.id.in_(select(File.asset_id).where(File.role == FileRole.ARCHIVAL))
                )
            )
            or 0
        )
    t = Table(show_header=False, box=None)
    t.add_row("assets", " · ".join(f"{k} {v}" for k, v in sorted(by_status.items())) or "0")
    t.add_row("originals ingested", _human(originals_total))
    if compressed_originals:
        saved = compressed_originals - archival_bytes
        t.add_row(
            "compressed",
            f"{_human(compressed_originals)} → {_human(archival_bytes)} "
            f"([green]-{100 * saved / compressed_originals:.1f}%[/])",
        )
    t.add_row("originals kept", _human(kept_originals))
    t.add_row("in trash", f"{trashed[0]} files, {_human(trashed[1] or 0)}")
    for role in (FileRole.THUMB_S, FileRole.THUMB_M, FileRole.ACCESS):
        n, b = by_role.get(role, (0, 0))
        t.add_row(role, f"{n} files, {_human(b)}")
    t.add_row("jobs", " · ".join(f"{k} {v}" for k, v in sorted(jobs.items())) or "none")
    t.add_row("fixity", f"[red]{failed_fixity} failed[/]" if failed_fixity else "[green]ok[/]")
    console.print(t)


@collections_app.command("create")
def collections_create(
    name: str,
    slug: Annotated[str | None, typer.Option(help="Defaults to a slug of the name")] = None,
    mode: Annotated[
        CompressionMode, typer.Option(help="Compression mode")
    ] = CompressionMode.ARCHIVAL,
    remove_originals: Annotated[
        bool, typer.Option(help="Move originals to trash once a verified archival file exists")
    ] = False,
) -> None:
    """Create a collection."""
    from pixelarchive.services.collections import create_collection

    state = _state()
    try:
        with session_scope(state.session_factory) as s:
            c = create_collection(
                s, name, actor=CLI_ACTOR, slug=slug, mode=mode, remove_originals=remove_originals
            )
            console.print(
                f"[green]✓[/] collection [bold]{c.slug}[/] ({c.compression_mode}, "
                f"remove originals: {'yes' if remove_originals else 'no'})"
            )
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1) from e


@collections_app.command("list")
def collections_list() -> None:
    """List collections."""
    state = _state()
    t = Table("slug", "name", "mode", "remove originals", "assets")
    with state.session_factory() as s:
        counts = dict(
            s.execute(select(Asset.collection_id, func.count()).group_by(Asset.collection_id)).all()
        )
        for c in s.scalars(select(Collection).order_by(Collection.name)):
            t.add_row(
                c.slug,
                c.name,
                c.compression_mode,
                "yes" if c.remove_originals else "no",
                str(counts.get(c.id, 0)),
            )
    console.print(t)


@app.command()
def compress(
    retry_rejected: Annotated[
        bool, typer.Option(help="Also re-queue assets whose last attempt was kept/rejected")
    ] = False,
    dry_run: Annotated[bool, typer.Option(help="Only report what would be queued")] = False,
) -> None:
    """Queue compression for ready assets that have no archival file yet."""
    from pixelarchive.jobs import enqueue
    from pixelarchive.services.pipeline import COMPRESS_VERSION, _mode

    state = _state()
    queued, pending_bytes = 0, 0
    with session_scope(state.session_factory) as s:
        assets = s.scalars(
            select(Asset)
            .options(selectinload(Asset.files))
            .where(Asset.status == AssetStatus.READY)
        ).all()
        for a in assets:
            original = a.file(FileRole.ORIGINAL)
            if a.file(FileRole.ARCHIVAL) is not None or original is None:
                continue
            if (original.details or {}).get("compression") and not retry_rejected:
                continue
            queued += 1
            pending_bytes += a.bytes_original
            if not dry_run:
                key = f"{a.id}:compress:{_mode(s, a)}:v{COMPRESS_VERSION}"
                if retry_rejected:
                    key += f":retry:{uuid.uuid4().hex[:8]}"
                enqueue(s, "asset.compress", {"asset_id": str(a.id)}, dedupe_key=key)
        if dry_run:
            s.rollback()
    verb = "would queue" if dry_run else "queued"
    console.print(
        f"{verb} {queued} assets ({_human(pending_bytes)} of originals). "
        "Lossless JPEG→JXL typically saves ~20%."
    )


@app.command()
def fixity(
    check_all: Annotated[
        bool, typer.Option("--all", help="Check every file, not only due ones")
    ] = False,
) -> None:
    """Verify stored files against their SHA-256 now."""
    from pixelarchive.services.fixity import check_due

    state = _state()
    checked, failed = 0, []
    while True:
        with session_scope(state.session_factory) as s:
            r = check_due(s, state.storage, state.settings, check_all=check_all)
        checked += r.checked
        failed += r.failed
        if check_all or r.checked < state.settings.fixity.batch_size:
            break
    if failed:
        console.print(f"[red]✕ {len(failed)} of {checked} files failed[/]")
        for line in failed[:50]:
            console.print(f"  {line}")
        raise typer.Exit(1)
    console.print(f"[green]✓[/] {checked} files verified")


@app.command()
def duplicates(
    distance: Annotated[int, typer.Option(help="Max differing pHash bits (0-64)")] = 10,
) -> None:
    """List groups of near-duplicate images."""
    from pixelarchive.services.duplicates import near_duplicate_groups

    state = _state()
    with state.session_factory() as s:
        groups = near_duplicate_groups(s, max_distance=distance)
        if not groups:
            console.print("no near-duplicates found")
            return
        for i, g in enumerate(groups, 1):
            assets = s.scalars(select(Asset).where(Asset.id.in_(g))).all()
            console.print(f"[bold]group {i}[/] ({len(assets)} images)")
            for a in sorted(assets, key=lambda a: -(a.width or 0) * (a.height or 0)):
                console.print(
                    f"  {a.id}  {a.width}x{a.height}  {_human(a.bytes_original):>9}  "
                    f"{a.original_filename}"
                )


@trash_app.command("list")
def trash_list() -> None:
    """Originals in trash and when they will be purged."""
    from datetime import timedelta

    from pixelarchive.services.trash import trashed_originals

    state = _state()
    days = state.settings.compression.trash_days
    t = Table("asset", "file", "size", "trashed", "purge after")
    with state.session_factory() as s:
        for f in trashed_originals(s):
            a = s.get(Asset, f.asset_id)
            assert f.trashed_at is not None
            t.add_row(
                str(f.asset_id),
                a.original_filename if a else "?",
                _human(f.bytes),
                f.trashed_at.strftime("%Y-%m-%d"),
                (f.trashed_at + timedelta(days=days)).strftime("%Y-%m-%d"),
            )
    console.print(t)


@trash_app.command("restore")
def trash_restore(asset_id: uuid.UUID) -> None:
    """Restore an original from trash (or rebuild a purged JPEG from its lossless JXL)."""
    from pixelarchive.services.trash import restore

    state = _state()
    try:
        with session_scope(state.session_factory) as s:
            msg = restore(s, state.storage, state.settings, asset_id, actor=CLI_ACTOR)
    except (LookupError, ValueError) as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1) from e
    console.print(f"[green]✓[/] {msg}")


@trash_app.command("purge")
def trash_purge(
    now: Annotated[bool, typer.Option("--now", help="Ignore the retention period")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation")] = False,
) -> None:
    """Permanently delete originals whose retention period has passed."""
    from pixelarchive.services.trash import purge_due

    state = _state()
    if now and not yes:
        typer.confirm(
            "Delete ALL originals in trash now, ignoring the retention period?", abort=True
        )
    with session_scope(state.session_factory) as s:
        r = purge_due(s, state.storage, state.settings, actor=CLI_ACTOR, ignore_retention=now)
    console.print(f"[green]✓[/] purged {r.purged} originals, freed {_human(r.bytes_freed)}")
    for b in r.blocked:
        console.print(f"  [red]blocked[/] {b}")


@app.command()
def show(asset_id: uuid.UUID) -> None:
    """Show one asset: metadata, files and processing state."""
    state = _state()
    with state.session_factory() as s:
        a = s.get(Asset, asset_id, options=[selectinload(Asset.files), selectinload(Asset.meta)])
        if a is None:
            console.print("[red]not found[/]")
            raise typer.Exit(1)
        t = Table(show_header=False, box=None)
        for k in (
            "original_filename",
            "status",
            "format",
            "width",
            "height",
            "taken_at",
            "taken_at_source",
            "original_state",
            "error",
        ):
            t.add_row(k, str(getattr(a, k)))
        if a.meta:
            m = a.meta
            t.add_row("camera", " ".join(x for x in (m.camera_make, m.camera_model) if x) or "-")
            t.add_row("gps", f"{m.gps_lat}, {m.gps_lon}" if m.gps_lat is not None else "-")
            for k in (
                "lens",
                "iso",
                "artist",
                "copyright",
                "description",
                "keywords",
                "icc_profile",
            ):
                t.add_row(k, str(getattr(m, k)))
        console.print(t)
        ft = Table("role", "format", "size", "exactness", "quality", "trashed", "key")
        for f in sorted(a.files, key=lambda f: f.role):
            ft.add_row(
                f.role,
                f.format,
                _human(f.bytes),
                f.exactness or "",
                f"{f.quality_score:.1f}" if f.quality_score else "",
                "yes" if f.trashed_at else "",
                f.storage_key,
            )
        console.print(ft)
        comp = next(
            (
                f.details.get("compression")
                for f in a.files
                if f.details and "compression" in f.details
            ),
            None,
        )
        if comp:
            console.print(f"compression: {comp['outcome']} ({comp['reason']})")
