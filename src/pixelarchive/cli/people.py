"""People commands: list, regroup faces, delete all face data (ADR 0012)."""

from typing import Annotated

import typer
from rich.table import Table

from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope

people_app = typer.Typer(help="People found by the faces module.", no_args_is_help=True)
app.add_typer(people_app, name="people")
CLI_ACTOR = "cli"


@people_app.command("list")
def people_list(
    hidden: Annotated[bool, typer.Option("--hidden", help="List hidden people")] = False,
) -> None:
    """People with how many photos they are in."""
    from pixelarchive.services import people

    state = _state()
    with session_scope(state.session_factory) as s:
        rows = people.list_people(s, hidden=hidden)
        table = Table("id", "name", "photos", "faces")
        for r in rows:
            table.add_row(
                str(r.person.id), r.person.name or "(unnamed)", str(r.photos), str(r.faces)
            )
        st = people.stats(s)
    console.print(table)
    console.print(f"{st.faces} faces, {st.people} people, {st.unknown} faces not in a group")


@people_app.command("cluster")
def people_cluster() -> None:
    """Group faces that belong to nobody yet (also runs after each faces batch)."""
    from pixelarchive.services import people

    state = _state()
    with session_scope(state.session_factory) as s:
        r = people.cluster(s, state.settings)
    console.print(
        f"[green]✓[/] {r.matched} faces joined known people, {r.people_created} new people "
        f"({r.clustered} faces), {r.unknown} faces left alone"
    )


@people_app.command("purge")
def people_purge(
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation")] = False,
) -> None:
    """Delete every face, person and name. Photos stay. Cannot be undone."""
    from pixelarchive.services import people

    state = _state()
    if people.module_on(state.settings):
        console.print("[yellow]The faces module is still on; new photos will find faces again.[/]")
    if not yes:
        typer.confirm("Delete ALL face data (faces, people and their names)?", abort=True)
    with session_scope(state.session_factory) as s:
        out = people.purge_all(s, actor=CLI_ACTOR)
    console.print(f"[green]✓[/] deleted {out['faces']} faces and {out['people']} people")
