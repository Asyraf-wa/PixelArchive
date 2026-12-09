"""AI and search commands: analyze, search, search-index."""

from typing import Annotated

import typer
from rich.table import Table

from pixelarchive.cli.archive import _run_jobs
from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope


@app.command()
def analyze(
    module: Annotated[str, typer.Option(help="Analysis module")] = "embed",
    all_: Annotated[
        bool, typer.Option("--all", help="Re-run on every photo, not only those missing it")
    ] = False,
    now: Annotated[bool, typer.Option("--now", help="Run the jobs in this command")] = False,
) -> None:
    """Queue AI analysis for photos (embeddings for search, more like this, duplicates)."""
    from sqlalchemy import select

    from pixelarchive.analysis.base import AnalyzerUnavailable
    from pixelarchive.db.models import Asset, AssetStatus
    from pixelarchive.services import analysis

    state = _state()
    with session_scope(state.session_factory) as s:
        try:
            if all_:
                ids = list(s.scalars(select(Asset.id).where(Asset.status == AssetStatus.READY)))
            else:
                ids = analysis.missing(s, state.settings, module)
        except AnalyzerUnavailable as e:
            console.print(f"[red]✗[/] {e}\n  install the extra: pip install 'pixelarchive[ai]'")
            raise typer.Exit(1) from e
        jobs = analysis.enqueue_analysis(s, state.settings, ids, module=module, force=all_)
    console.print(
        f"[green]✓[/] {len(ids)} photos in {jobs} jobs on queue {state.settings.analysis.queue!r}"
    )
    if now and jobs:
        n = _run_jobs(state)
        console.print(f"[green]✓[/] processed {n} jobs")
    elif jobs:
        q = state.settings.analysis.queue
        console.print(f"run a worker on that queue: [bold]pixelarchive worker --queue {q}[/]")


@app.command()
def search(
    query: str,
    limit: Annotated[int, typer.Option(min=1, max=200)] = 20,
) -> None:
    """Search photos by words (file name, place, album, …) and, with the ai extra, by meaning."""
    from pixelarchive.services.search import hybrid

    state = _state()
    with state.session_factory() as s:
        res = hybrid.search(s, state.settings, query, limit=limit)
        table = Table("score", "photo", "why", "id")
        for h in res.hits:
            why = ", ".join(
                f"{r.kind} {r.score:.2f}" if r.score is not None else r.kind for r in h.reasons
            )
            table.add_row(f"{h.score:.4f}", h.asset.original_filename, why, str(h.asset.id))
    console.print(table)
    mode = "words + visual" if res.visual else "words only (install the ai extra for visual search)"
    console.print(f"{res.total} results · {mode}")


@app.command("search-index")
def search_index() -> None:
    """Rebuild the full-text search index for every photo."""
    from pixelarchive.services.search.docs import rebuild_all

    with session_scope(_state().session_factory) as s:
        n = rebuild_all(s)
    console.print(f"[green]✓[/] indexed {n} photos")
