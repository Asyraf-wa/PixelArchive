"""`pixelarchive users …`: accounts for the web UI (headless setup and password resets)."""

from typing import Annotated

import typer
from rich.table import Table

from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Role
from pixelarchive.services import users

users_app = typer.Typer(help="Web UI accounts.", no_args_is_help=True)
app.add_typer(users_app, name="users")

CLI_ACTOR = "cli"


def _password(value: str | None) -> str:
    return value or typer.prompt("Password", hide_input=True, confirmation_prompt=True)


@users_app.command("create")
def create(
    email: str,
    name: Annotated[str, typer.Option(help="Display name")] = "",
    role: Annotated[Role, typer.Option(help="admin, curator, contributor or viewer")] = Role.VIEWER,
    password: Annotated[
        str | None, typer.Option(help="Prompted when left out (keeps it out of shell history)")
    ] = None,
) -> None:
    """Create an account."""
    secret = _password(password)
    with session_scope(_state().session_factory) as s:
        try:
            user = users.create_user(s, email, secret, name=name, role=role, actor=CLI_ACTOR)
        except ValueError as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1) from e
        console.print(f"[green]✓[/] {user.email} ({user.role})")


@users_app.command("passwd")
def passwd(
    email: str,
    password: Annotated[str | None, typer.Option(help="Prompted when left out")] = None,
) -> None:
    """Set a new password for an account."""
    secret = _password(password)
    with session_scope(_state().session_factory) as s:
        try:
            users.set_password(s, email, secret, actor=CLI_ACTOR)
        except ValueError as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1) from e
    console.print("[green]✓[/] password changed")


@users_app.command("logout")
def logout(email: str) -> None:
    """Sign an account out in every browser (API keys keep working)."""
    with session_scope(_state().session_factory) as s:
        user = next((u for u in users.list_users(s) if u.email == email.strip().lower()), None)
        if user is None:
            console.print("[red]✗[/] No account with that email.")
            raise typer.Exit(1)
        users.end_sessions(s, user, actor=CLI_ACTOR)
    console.print("[green]✓[/] signed out everywhere")


@users_app.command("list")
def list_() -> None:
    """List accounts."""
    with _state().session_factory() as s:
        rows = users.list_users(s)
        t = Table("email", "name", "role", "active")
        for u in rows:
            t.add_row(u.email, u.display_name, u.role, "yes" if u.is_active else "no")
    console.print(t)
