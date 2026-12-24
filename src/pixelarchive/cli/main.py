"""`pixelarchive` command line. Thin layer: parse args, call core code, print results."""

import signal
import time
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from pixelarchive import __version__
from pixelarchive.app_state import AppState
from pixelarchive.config import CONFIG_FILE, Settings, get_settings
from pixelarchive.logs import configure_logging

app = typer.Typer(help="PixelArchive: self-hosted digital image archive.", no_args_is_help=True)
db_app = typer.Typer(help="Database migrations.", no_args_is_help=True)
jobs_app = typer.Typer(help="Inspect and test the job queue.", no_args_is_help=True)
app.add_typer(db_app, name="db")
app.add_typer(jobs_app, name="jobs")

console = Console()


def _state() -> AppState:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    return AppState(settings)


@app.command()
def version() -> None:
    """Print the version."""
    console.print(f"pixelarchive {__version__}")


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="Library folder to create")] = Path("./library"),
) -> None:
    """Create a new library: folder, SQLite database (by default) and an pixelarchive.toml."""
    from pixelarchive.db.migrate import upgrade

    path.mkdir(parents=True, exist_ok=True)
    cfg_file = Path(CONFIG_FILE)
    if not cfg_file.exists():
        cfg_file.write_text(f'library_path = "{path.resolve().as_posix()}"\n')
        console.print(f"wrote [bold]{cfg_file}[/]")
    settings = Settings(library_path=path)  # PIXELARCHIVE_DATABASE_URL still wins if set
    upgrade(settings.resolved_database_url)
    settings.resolved_storage_path.mkdir(parents=True, exist_ok=True)
    console.print(f"[green]✓[/] library ready at [bold]{path.resolve()}[/]")


@db_app.command("upgrade")
def db_upgrade(revision: Annotated[str, typer.Argument()] = "head") -> None:
    """Apply migrations (default: to the latest)."""
    from pixelarchive.db.migrate import upgrade

    settings = get_settings()
    upgrade(settings.resolved_database_url, revision)
    console.print("[green]✓[/] database up to date")


@db_app.command("current")
def db_current() -> None:
    """Show the applied migration revision."""
    from pixelarchive.db.migrate import current

    console.print(current(get_settings().resolved_database_url) or "(none)")


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8070,
    reload: Annotated[bool, typer.Option(help="Auto-reload on code changes (dev)")] = False,
) -> None:
    """Run the web app and REST API."""
    import uvicorn

    uvicorn.run(
        "pixelarchive.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        proxy_headers=True,
    )


@app.command()
def worker(
    queue: Annotated[str, typer.Option(help="Comma-separated queues")] = "cpu,io",
) -> None:
    """Run a background worker."""
    from pixelarchive.jobs import Worker
    from pixelarchive.services.maintenance import schedule

    state = _state()
    queues = [q.strip() for q in queue.split(",") if q.strip()]
    w = Worker(
        state.session_factory,
        state.settings,
        queues=queues,
        # Workers on the io queue also enqueue the daily fixity sweep and trash purge.
        maintenance=(lambda: schedule(state.session_factory, state.settings))
        if "io" in queues
        else None,
    )
    signal.signal(signal.SIGTERM, lambda *_: w.stop())
    signal.signal(signal.SIGINT, lambda *_: w.stop())
    w.run_forever()


@app.command()
def doctor() -> None:
    """Check configuration, database and storage."""
    from sqlalchemy import text

    from pixelarchive.db.migrate import current

    state = _state()
    s = state.settings
    table = Table(show_header=False, box=None)
    table.add_row("version", __version__)
    table.add_row("library", str(s.library_path.resolve()))
    table.add_row("database", state.engine.url.render_as_string(hide_password=True))
    ok = True
    try:
        with state.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        rev = current(s.resolved_database_url)
        table.add_row(
            "db status", f"[green]ok[/] (revision {rev or 'none: run pixelarchive db upgrade'})"
        )
        ok = ok and rev is not None
    except Exception as e:
        table.add_row("db status", f"[red]error[/] {e}")
        ok = False
    try:
        storage = state.storage
        probe = ".doctor-probe"
        storage.put_bytes(probe, b"ok")
        storage.delete(probe)
        table.add_row("storage", f"[green]ok[/] ({s.storage.backend})")
    except Exception as e:
        table.add_row("storage", f"[red]error[/] {e}")
        ok = False
    if s.secret_key.get_secret_value() == "dev-insecure-change-me":
        # A warning, not a failure: fine on a laptop, unsafe on a shared server.
        table.add_row(
            "secret key", "[yellow]default[/] set PIXELARCHIVE_SECRET_KEY before others log in"
        )
    if s.mail.host:
        table.add_row("mail", f"{s.mail.host}:{s.mail.port} ({s.mail.security})")
    else:
        table.add_row("mail", "[dim]off[/] set mail.host for alert emails")
    if (row := _memory_row(s)) is not None:
        table.add_row("AI memory", row)
    console.print(table)
    raise typer.Exit(0 if ok else 1)


def _memory_row(s: Settings) -> str | None:
    """Whether the AI models fit; a warning only, as the worker may run somewhere else."""
    from pixelarchive.analysis import memory

    cfg = s.analysis
    if not cfg.enabled:
        return "[dim]off[/] AI analysis is disabled"
    need = memory.required([f"{m}.{getattr(cfg, f'{m}_provider')}" for m in cfg.modules])
    total = memory.total()
    if not need or total is None:
        return None
    text = f"needs about {need / 2**30:.1f} GB, this system has {total / 2**30:.1f} GB"
    if total >= need:
        return f"[green]ok[/] {text}"
    return (
        f"[yellow]low[/] {text}; the worker may be killed. Give it more memory or leave out "
        "a module (PIXELARCHIVE_ANALYSIS__MODULES)"
    )


@jobs_app.command("ping")
def jobs_ping(
    wait: Annotated[float, typer.Option(help="Seconds to wait for a worker")] = 10.0,
) -> None:
    """Enqueue a test job and wait for a worker (queue 'io') to finish it."""
    from pixelarchive.db.engine import session_scope
    from pixelarchive.db.models import Job, JobStatus
    from pixelarchive.jobs import enqueue

    state = _state()
    with session_scope(state.session_factory) as session:
        job_id = enqueue(session, "system.ping", {"message": "hello"}).id
    console.print(f"queued {job_id}")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        with state.session_factory() as session:
            job = session.get(Job, job_id)
            if job and job.status == JobStatus.DONE:
                console.print(f"[green]✓[/] done: {job.result}")
                return
        time.sleep(0.5)
    console.print("[yellow]no worker picked it up; is `pixelarchive worker --queue io` running?[/]")
    raise typer.Exit(1)


@jobs_app.command("list")
def jobs_list(limit: int = 20) -> None:
    """Show the latest jobs."""
    from sqlalchemy import select

    from pixelarchive.db.models import Job

    state = _state()
    table = Table("id", "kind", "queue", "status", "attempts", "created")
    with state.session_factory() as session:
        for job in session.scalars(select(Job).order_by(Job.id.desc()).limit(limit)):
            table.add_row(
                str(job.id)[:13],
                job.kind,
                job.queue,
                job.status,
                str(job.attempts),
                job.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            )
    console.print(table)


# Archive commands (ingest, compress, fixity, trash, ...) register themselves on `app`.
from pixelarchive.cli import archive as _archive  # noqa: E402, F401
from pixelarchive.cli import backup as _backup  # noqa: E402, F401
from pixelarchive.cli import events as _events  # noqa: E402, F401
from pixelarchive.cli import integrations as _integrations  # noqa: E402, F401
from pixelarchive.cli import people as _people  # noqa: E402, F401
from pixelarchive.cli import search as _search  # noqa: E402, F401
from pixelarchive.cli import users as _users  # noqa: E402, F401
from pixelarchive.cli import watch as _watch  # noqa: E402, F401

if __name__ == "__main__":  # pragma: no cover
    app()
