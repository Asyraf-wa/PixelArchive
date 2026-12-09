"""AI and search commands: analyze, search, search-index, benchmark."""

from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table

from pixelarchive.cli.archive import _run_jobs
from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope


@app.command()
def analyze(
    module: Annotated[
        list[str] | None,
        typer.Option(help="Analysis module (embed, detect, caption); repeat it. Default: all set"),
    ] = None,
    all_: Annotated[
        bool, typer.Option("--all", help="Re-run on every photo, not only those missing it")
    ] = False,
    now: Annotated[bool, typer.Option("--now", help="Run the jobs in this command")] = False,
) -> None:
    """Queue AI analysis for photos: embeddings, objects and captions."""
    from sqlalchemy import select

    from pixelarchive.analysis.base import AnalyzerUnavailable
    from pixelarchive.db.models import Asset, AssetStatus
    from pixelarchive.services import analysis

    state = _state()
    modules = module or list(state.settings.analysis.modules)
    total = 0
    with session_scope(state.session_factory) as s:
        for m in modules:
            if m not in analysis.MODULES:
                console.print(
                    f"[red]✗[/] unknown module {m!r}; known: {', '.join(analysis.MODULES)}"
                )
                raise typer.Exit(2)
            try:
                if all_:
                    ids = list(s.scalars(select(Asset.id).where(Asset.status == AssetStatus.READY)))
                else:
                    ids = analysis.missing(s, state.settings, m)
            except AnalyzerUnavailable as e:
                console.print(f"[red]✗[/] {e}\n  install the extra: pip install 'pixelarchive[ai]'")
                raise typer.Exit(1) from e
            jobs = analysis.enqueue_analysis(s, state.settings, ids, module=m, force=all_)
            total += jobs
            console.print(f"[green]✓[/] {m}: {len(ids)} photos in {jobs} jobs")
    if now and total:
        n = _run_jobs(state)
        console.print(f"[green]✓[/] processed {n} jobs")
    elif total:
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


@app.command()
def benchmark(
    file: Annotated[Path, typer.Argument(help="Benchmark JSON (see docs/benchmark.example.json)")],
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON")] = False,
) -> None:
    """Measure how well search finds expected photos, per language, and suggest a floor."""
    import dataclasses
    import json

    from pixelarchive.services import benchmark as bench

    state = _state()
    with state.session_factory() as s:
        try:
            items = bench.load(s, file)
        except (OSError, ValueError, KeyError) as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1) from e
        report = bench.run(s, state.settings, items)
    if as_json:
        data = dataclasses.asdict(report)
        data.pop("positives")
        data.pop("negatives")
        console.print_json(json.dumps(data))
        return
    table = Table("item", "lang", "query", "found top 5", "first rank", "false hits")
    for r in report.results:
        found = f"{r.found_top}/{min(r.expected, bench.TOP)}" if r.expected else "-"
        table.add_row(
            r.item, r.lang, r.query, found, str(r.first_rank or "-"), str(r.false_hits or "")
        )
    console.print(table)
    summary = Table("lang", "queries", "recall@5", "MRR", "false hits")
    for lang in report.languages:
        summary.add_row(
            lang.lang,
            str(lang.queries),
            f"{lang.recall_at_5:.2f}",
            f"{lang.mrr:.2f}",
            str(lang.false_hits),
        )
    console.print(summary)
    if report.floor_suggested is not None:
        console.print(
            f"visual floor: now {report.floor_now:.3f}, suggested {report.floor_suggested:.3f} "
            f"({len(report.positives)} expected / {len(report.negatives)} other scores)"
        )
