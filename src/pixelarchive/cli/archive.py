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
    FileRole,
)
from pixelarchive.services.stats import archive_stats
from pixelarchive.services.stats import human_bytes as _human

collections_app = typer.Typer(
    help="Collections and their compression policy.", no_args_is_help=True
)
albums_app = typer.Typer(help="Albums: hand-picked sets of photos.", no_args_is_help=True)
trash_app = typer.Typer(help="Originals waiting in trash.", no_args_is_help=True)
app.add_typer(collections_app, name="collections")
app.add_typer(trash_app, name="trash")
app.add_typer(albums_app, name="albums")

CLI_ACTOR = "cli"


def _run_jobs(state: AppState) -> int:
    from pixelarchive.jobs import Worker

    queues = ["cpu", "io"]
    if state.settings.analysis.enabled:  # lite mode: run the models here too
        queues.append(state.settings.analysis.queue)
    w = Worker(state.session_factory, state.settings, queues=queues, worker_id="cli")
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
    album: Annotated[
        str | None, typer.Option("--album", "-a", help="Add to this album (created if missing)")
    ] = None,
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
    album_id = None
    if album:
        from pixelarchive.services import albums as albums_service

        with session_scope(state.session_factory) as s:
            found = albums_service.find_album(s, album) or albums_service.create_album(
                s, album, actor=CLI_ACTOR
            )
            album_id = found.id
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
            r = ingestor.ingest_file(
                f, collection_id=collection_id, album_id=album_id, actor=CLI_ACTOR
            )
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
        st = archive_stats(s)
    t = Table(show_header=False, box=None)
    t.add_row(
        "assets", " · ".join(f"{k} {v}" for k, v in sorted(st.assets_by_status.items())) or "0"
    )
    t.add_row("originals ingested", _human(st.originals_ingested_bytes))
    if st.compressed_originals_bytes:
        t.add_row(
            "compressed",
            f"{_human(st.compressed_originals_bytes)} → {_human(st.archival_bytes)} "
            f"([green]-{st.saved_percent:.1f}%[/])",
        )
    t.add_row("originals kept", _human(st.kept_original_bytes))
    t.add_row("in trash", f"{st.trash_files} files, {_human(st.trash_bytes)}")
    for role, (n, b) in st.renditions.items():
        t.add_row(role, f"{n} files, {_human(b)}")
    t.add_row(
        "jobs", " · ".join(f"{k} {v}" for k, v in sorted(st.jobs_by_status.items())) or "none"
    )
    t.add_row(
        "fixity", f"[red]{st.fixity_failures} failed[/]" if st.fixity_failures else "[green]ok[/]"
    )
    console.print(t)


@app.command()
def geocode(
    all_: Annotated[
        bool, typer.Option("--all", help="Redo photos that already have a place")
    ] = False,
) -> None:
    """Fill city, state and country for photos with GPS (offline, GeoNames data)."""
    from pixelarchive.services.places import backfill

    with session_scope(_state().session_factory) as s:
        n = backfill(s, everything=all_)
    console.print(f"[green]✓[/] {n} photos geocoded")


@collections_app.command("create")
def collections_create(
    name: str,
    slug: Annotated[str | None, typer.Option(help="Defaults to a slug of the name")] = None,
    mode: Annotated[
        CompressionMode, typer.Option(help="Compression mode")
    ] = CompressionMode.ARCHIVAL,
    remove_originals: Annotated[
        bool,
        typer.Option(
            help="Move originals to trash once a verified archival file exists (in archival "
            "mode only when it rebuilds them exactly)"
        ),
    ] = True,
    quality_threshold: Annotated[
        float | None,
        typer.Option(min=0, max=100, help="Minimum SSIMULACRA2 for lossy modes (default per mode)"),
    ] = None,
) -> None:
    """Create a collection."""
    from pixelarchive.services.collections import create_collection

    state = _state()
    try:
        with session_scope(state.session_factory) as s:
            c = create_collection(
                s,
                name,
                actor=CLI_ACTOR,
                slug=slug,
                mode=mode,
                remove_originals=remove_originals,
                quality_threshold=quality_threshold,
            )
            console.print(
                f"[green]✓[/] collection [bold]{c.slug}[/] ({c.compression_mode}, "
                f"remove originals: {'yes' if remove_originals else 'no'})"
            )
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1) from e


@collections_app.command("default")
def collections_default(
    mode: Annotated[
        CompressionMode | None, typer.Option(help="Compression mode; leave out to only show it")
    ] = None,
    remove_originals: Annotated[
        bool, typer.Option(help="Move originals to trash once a verified copy exists")
    ] = True,
    max_edge: Annotated[
        int | None, typer.Option(help="Longest side in px (4000, 3000 or 2048), lossy modes only")
    ] = None,
    quality_threshold: Annotated[
        float | None, typer.Option(min=0, max=100, help="Minimum SSIMULACRA2 for lossy modes")
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Originals may be deleted for good in lossy modes")
    ] = False,
) -> None:
    """Show or set how photos in no collection are stored. Photos already here change only
    when the policy is applied on the Storage page."""
    from pixelarchive.services.collections import default_policy, set_default_policy

    state = _state()
    try:
        with session_scope(state.session_factory) as s:
            if mode is not None:
                set_default_policy(
                    s,
                    state.settings,
                    mode=mode,
                    remove_originals=remove_originals,
                    quality_threshold=quality_threshold,
                    max_edge=max_edge,
                    confirmed=yes,
                    actor=CLI_ACTOR,
                )
                s.flush()
            p = default_policy(s, state.settings)
    except ValueError as e:
        console.print(f"[red]{e}[/]" + ("" if yes else " (--yes)"))
        raise typer.Exit(1) from e
    size = f", at most {p.max_edge} px" if p.max_edge else ""
    console.print(
        f"default: {p.compression_mode}{size}, "
        f"remove originals: {'yes' if p.remove_originals else 'no'}"
    )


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
    from pixelarchive.services.collections import policy_for
    from pixelarchive.services.pipeline import COMPRESS_VERSION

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
                mode = policy_for(s, state.settings, a.collection_id).compression_mode
                key = f"{a.id}:compress:{mode}:v{COMPRESS_VERSION}"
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


@app.command("renditions")
def renditions_cmd(
    dry_run: Annotated[bool, typer.Option(help="Only report what would be rebuilt")] = False,
) -> None:
    """Rebuild thumbnails and viewing copies made with other size or quality settings."""
    from pixelarchive.services import renditions

    state = _state()
    media = state.settings.media
    with session_scope(state.session_factory) as s:
        n, size = renditions.stale(s, media)
        if dry_run or not n:
            console.print(
                f"{n} photos have renditions made with other settings ({_human(size)}); "
                f"now: viewing copies {media.access} px at Q{media.access_quality}."
            )
            return
        queued = renditions.refresh(s, media, actor="cli")
    console.print(f"queued {queued} photos ({_human(size)} of renditions) for the worker")


@app.command()
def fixity(
    check_all: Annotated[
        bool, typer.Option("--all", help="Check every file, not only due ones")
    ] = False,
) -> None:
    """Verify stored files against their SHA-256 now."""
    import uuid

    from pixelarchive.services import fixity as fixity_service

    state = _state()
    checked, failed = 0, []
    newly: list[fixity_service.Change] = []
    recovered: list[fixity_service.Change] = []
    while True:
        with session_scope(state.session_factory) as s:
            r = fixity_service.check_due(s, state.storage, state.settings, check_all=check_all)
        checked += r.checked
        failed += r.failed
        newly += r.newly_failed
        recovered += r.recovered
        if check_all or r.checked < state.settings.fixity.batch_size:
            break
    with session_scope(state.session_factory) as s:  # same alert email as the daily sweep
        if fixity_service.notify(s, state.settings, newly, recovered, key=f"cli-{uuid.uuid4()}"):
            console.print("alert email queued for the worker")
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
    from pixelarchive.services.analysis import embed_model
    from pixelarchive.services.duplicates import near_duplicate_groups

    state = _state()
    with state.session_factory() as s:
        groups = near_duplicate_groups(s, max_distance=distance, model=embed_model(state.settings))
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
    """Permanently delete trashed originals and trashed photos past the retention period."""
    from pixelarchive.services import assets as assets_service
    from pixelarchive.services.trash import purge_due

    state = _state()
    if now and not yes:
        typer.confirm(
            "Delete ALL originals and photos in trash now, ignoring the retention period?",
            abort=True,
        )
    with session_scope(state.session_factory) as s:
        r = purge_due(s, state.storage, state.settings, actor=CLI_ACTOR, ignore_retention=now)
    with session_scope(state.session_factory) as s:
        a = assets_service.purge_due(s, state.settings, actor=CLI_ACTOR, ignore_retention=now)
    assets_service.delete_files(state.storage, a.storage_keys)
    console.print(f"[green]✓[/] purged {r.purged} originals, freed {_human(r.bytes_freed)}")
    console.print(f"[green]✓[/] purged {a.purged} trashed photos, freed {_human(a.bytes_freed)}")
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


@albums_app.command("list")
def albums_list() -> None:
    """List albums with their photo counts."""
    from pixelarchive.services.albums import list_albums

    with _state().session_factory() as s:
        rows = list_albums(s)
        t = Table("name", "photos", "id")
        for a in rows:
            t.add_row(a.album.name, str(a.count), str(a.album.id))
    console.print(t)


@albums_app.command("create")
def albums_create(
    name: str,
    description: Annotated[str, typer.Option(help="Shown on the album page")] = "",
) -> None:
    """Create an album."""
    from pixelarchive.services.albums import create_album

    with session_scope(_state().session_factory) as s:
        try:
            album = create_album(s, name, description=description, actor=CLI_ACTOR)
        except ValueError as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1) from e
        console.print(f"[green]✓[/] {album.name} ({album.id})")
