"""Watch folder commands (ADR 0016): folders on the server imported automatically."""

import uuid
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import WatchFolder

watch_app = typer.Typer(
    help="Folders on the server imported automatically. Their files are only read.",
    no_args_is_help=True,
)
app.add_typer(watch_app, name="watch")
CLI_ACTOR = "cli"


def _find(s: Session, ref: str) -> WatchFolder:
    try:
        f = s.get(WatchFolder, uuid.UUID(ref))
    except ValueError:
        f = s.scalar(select(WatchFolder).where(WatchFolder.path == str(Path(ref).resolve())))
    if f is None:
        console.print(f"[red]no watch folder {ref}[/]")
        raise typer.Exit(1)
    return f


@watch_app.command("list")
def watch_list() -> None:
    """Watched folders, when they were last scanned and what they imported."""
    from pixelarchive.services import watch

    state = _state()
    with session_scope(state.session_factory) as s:
        table = Table("id", "path", "every", "on", "imported", "last scan", "problem")
        for f in watch.list_folders(s):
            table.add_row(
                str(f.id),
                f.path,
                f"{f.interval_minutes} min",
                "yes" if f.enabled else "no",
                str(f.imported),
                f.last_scan_at.isoformat(timespec="minutes") if f.last_scan_at else "never",
                f.last_error or "",
            )
    console.print(table)
    roots = ", ".join(str(r) for r in state.settings.resolved_watch_roots)
    console.print(f"watch folders must be inside: {roots} (ingest.watch_roots)")


@watch_app.command("add")
def watch_add(
    path: Annotated[Path, typer.Argument(help="Folder on this server")],
    collection: Annotated[
        str | None, typer.Option("--collection", "-c", help="Collection slug")
    ] = None,
    album: Annotated[str | None, typer.Option("--album", "-a", help="Album name or id")] = None,
    recursive: Annotated[bool, typer.Option(help="Also import sub-folders")] = True,
    every: Annotated[int, typer.Option(help="Minutes between scans: 5, 15, 60, 360 or 1440")] = 5,
) -> None:
    """Watch a folder: new images in it are imported on every scan."""
    from pixelarchive.services import albums as albums_service
    from pixelarchive.services import watch
    from pixelarchive.services.collections import get_collection

    state = _state()
    with session_scope(state.session_factory) as s:
        try:
            collection_id = get_collection(s, collection).id if collection else None
            album_id = None
            if album:
                found = albums_service.find_album(s, album)
                if found is None:
                    raise LookupError(f"album {album!r} not found")
                album_id = found.id
            f = watch.create(
                s,
                state.settings,
                str(path.absolute()),
                collection_id=collection_id,
                album_id=album_id,
                recursive=recursive,
                interval_minutes=every,
                actor=CLI_ACTOR,
            )
            watch.request_scan(s, f, now=True)
        except (LookupError, ValueError) as e:
            console.print(f"[red]{e}[/]")
            raise typer.Exit(1) from e
        console.print(f"[green]✓[/] watching {f.path} ({f.id}); first scan queued")


@watch_app.command("remove")
def watch_remove(ref: Annotated[str, typer.Argument(help="Folder id or path")]) -> None:
    """Stop watching. Photos already imported stay; the folder is not touched."""
    from pixelarchive.services import watch

    state = _state()
    with session_scope(state.session_factory) as s:
        f = _find(s, ref)
        path = f.path
        watch.delete(s, f, actor=CLI_ACTOR)
    console.print(f"[green]✓[/] stopped watching {path}")


@watch_app.command("scan")
def watch_scan(
    ref: Annotated[str | None, typer.Argument(help="Folder id or path; all when left out")] = None,
    process: Annotated[
        bool, typer.Option("--process", "-p", help="Scan and process now (no worker needed)")
    ] = False,
) -> None:
    """Look for new files now instead of waiting for the next scheduled scan."""
    from pixelarchive.cli.archive import _run_jobs
    from pixelarchive.services import watch

    state = _state()
    with session_scope(state.session_factory) as s:
        folders = [_find(s, ref)] if ref else [f for f in watch.list_folders(s) if f.enabled]
        for f in folders:
            watch.request_scan(s, f, now=True)
    console.print(f"queued a scan of {len(folders)} folder(s)")
    if process:
        n = _run_jobs(state)
        console.print(f"[green]✓[/] processed {n} jobs")
