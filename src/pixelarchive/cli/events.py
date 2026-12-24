"""Event commands: list events, find them again (ADR 0022)."""

from typing import Annotated

import typer
from rich.table import Table

from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope

events_app = typer.Typer(help="Photos grouped by time and place.", no_args_is_help=True)
app.add_typer(events_app, name="events")


@events_app.command("list")
def events_list(
    hidden: Annotated[bool, typer.Option("--hidden", help="List hidden events")] = False,
    page: Annotated[int, typer.Option(min=1, help="60 events a page, newest first")] = 1,
) -> None:
    """Events with their dates and number of photos."""
    from pixelarchive.services import events

    state = _state()
    with session_scope(state.session_factory) as s:
        table = Table("id", "title", "dates", "photos")
        for r in events.list_events(s, state.settings, "en", hidden=hidden, page=page):
            table.add_row(str(r.event.id), r.title, r.dates, str(r.photos))
    console.print(table)


@events_app.command("rebuild")
def events_rebuild() -> None:
    """Find events now (also runs every night). Names and corrections are kept."""
    from pixelarchive.services import events

    state = _state()
    with session_scope(state.session_factory) as s:
        r = events.rebuild(s, state.settings)
    console.print(
        f"[green]✓[/] {r.events} events with {r.photos} photos "
        f"({r.created} new, {r.changed} changed, {r.removed} removed)"
    )
