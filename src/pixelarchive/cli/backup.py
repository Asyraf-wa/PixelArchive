"""`pixelarchive backup …` and `pixelarchive restore` (ADR 0026)."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

from pixelarchive.cli.main import _state, app, console
from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.services import backup
from pixelarchive.services.stats import human_bytes

backup_app = typer.Typer(
    help="Copies of the database and every file, in another place.", no_args_is_help=True
)
app.add_typer(backup_app, name="backup")

Folder = Annotated[
    Path | None, typer.Argument(help="Backup folder; empty uses the backup.path setting")
]
SHOWN = 50


def _folder(folder: Path | None, settings: Settings) -> Path:
    chosen = folder or settings.backup.path
    if chosen is None:
        console.print("[red]✕[/] give a folder, or set PIXELARCHIVE_BACKUP__PATH")
        raise typer.Exit(2)
    return chosen


@contextmanager
def _bar(label: str) -> Iterator[backup.Progress]:
    columns = (
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
    )
    with Progress(*columns, console=console, transient=True) as bar:
        task = bar.add_task(label, total=None)
        yield lambda done, total: bar.update(task, completed=done, total=total)


def _problems(problems: list[str], heading: str) -> None:
    if not problems:
        return
    console.print(f"[red]✕ {heading}[/]")
    for line in problems[:SHOWN]:
        console.print(f"  {line}", markup=False)
    if len(problems) > SHOWN:
        console.print(f"  and {len(problems) - SHOWN} more")
    raise typer.Exit(1)


@backup_app.command("run")
def backup_run(folder: Folder = None) -> None:
    """Back up now. Only files the folder does not have yet are copied."""
    state = _state()
    dest = _folder(folder, state.settings)
    try:
        with _bar("copying") as progress:
            r = backup.run(
                state.engine,
                state.session_factory,
                state.storage,
                state.settings,
                dest,
                progress=progress,
            )
    except (backup.BackupError, OSError) as e:
        if dest == state.settings.backup.path:  # a mistyped folder is not worth an alert
            with session_scope(state.session_factory) as s:
                backup.record_result(s, state.settings, dest, actor="cli", error=str(e))
        console.print(f"[red]✕[/] {e}")
        raise typer.Exit(1) from e
    with session_scope(state.session_factory) as s:
        backup.record_result(s, state.settings, dest, actor="cli", report=r)
    console.print(
        f"[green]✓[/] snapshot {r.snapshot}: {r.files} files, "
        f"{r.copied} new ({human_bytes(r.copied_bytes)})"
    )
    _problems(r.problems, f"{len(r.problems)} files could not be copied")


@backup_app.command("verify")
def backup_verify(folder: Folder = None) -> None:
    """Read the whole backup again and compare every checksum."""
    state = _state()
    try:
        with _bar("checking") as progress:
            r = backup.verify(_folder(folder, state.settings), progress=progress)
    except (backup.BackupError, OSError) as e:
        console.print(f"[red]✕[/] {e}")
        raise typer.Exit(1) from e
    _problems(r.problems, f"{len(r.problems)} problems in the backup; run a new backup")
    console.print(f"[green]✓[/] {r.snapshots} snapshots, {r.files} files verified")


@backup_app.command("list")
def backup_list(folder: Folder = None) -> None:
    """Show the snapshots in a backup folder."""
    state = _state()
    dest = _folder(folder, state.settings)
    table = Table("snapshot", "photos", "files", "size", "version", "problems")
    try:
        for name in backup.snapshots(dest):
            m = backup.manifest(dest, name)
            table.add_row(
                name,
                str(m["rows"].get("assets", 0)),
                str(m["files"]),
                human_bytes(m["bytes"]),
                str(m["version"]),
                str(len(m["problems"])),
            )
    except backup.BackupError as e:
        console.print(f"[red]✕[/] {e}")
        raise typer.Exit(1) from e
    console.print(table)


@app.command()
def restore(
    folder: Folder = None,
    snapshot: Annotated[str | None, typer.Option(help="Which one; empty: the newest")] = None,
) -> None:
    """Fill a new, empty archive from a backup. Stop the app and the worker first."""
    state = _state()
    try:
        with _bar("restoring") as progress:
            r = backup.restore(
                state.engine,
                state.session_factory,
                state.storage,
                state.settings,
                _folder(folder, state.settings),
                snapshot=snapshot,
                progress=progress,
            )
    except (backup.BackupError, OSError) as e:
        console.print(f"[red]✕[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"[green]✓[/] restored {r.snapshot}: {r.photos} photos, {r.files} files")
    _problems(r.problems, f"{len(r.problems)} files could not be restored")
