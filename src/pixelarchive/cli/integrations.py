"""`pixelarchive keys …` (API keys), `pixelarchive mail test` and `pixelarchive mcp` (MCP
server on stdio)."""

import os
from typing import Annotated

import typer
from rich.table import Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.cli.main import _state, app, console
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import User
from pixelarchive.services import api_keys

keys_app = typer.Typer(help="API keys for the REST API and MCP server.", no_args_is_help=True)
app.add_typer(keys_app, name="keys")

mail_app = typer.Typer(help="Alert email (mail.* settings).", no_args_is_help=True)
app.add_typer(mail_app, name="mail")

CLI_ACTOR = "cli"


@mail_app.command("test")
def mail_test(to: Annotated[str, typer.Argument(help="Address to send the test to")]) -> None:
    """Send a test email now, to check the mail settings."""
    from pixelarchive.services import mail

    settings = _state().settings
    if not mail.enabled(settings):
        console.print("[red]✗[/] mail is off: set mail.host (PIXELARCHIVE_MAIL__HOST)")
        raise typer.Exit(1)
    body = "This is a test from PixelArchive. Alert emails will arrive like this one.\n"
    try:
        mail.send(settings, [to], "[PixelArchive] Test email", body)
    except Exception as e:  # show the server's answer, whatever went wrong
        console.print(f"[red]✗[/] could not send: {e}")
        raise typer.Exit(1) from e
    console.print(f"[green]✓[/] sent to {to}")


def _user(s: Session, email: str) -> User:
    user = s.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        console.print(f"[red]✗[/] no account {email}")
        raise typer.Exit(1)
    return user


@keys_app.command("create")
def create(
    email: Annotated[str, typer.Argument(help="Owner of the key; it acts as this account")],
    name: Annotated[str, typer.Option(help="What the key is for")] = "CLI key",
    scope: Annotated[
        list[str] | None, typer.Option(help="read, write or admin (repeat for more)")
    ] = None,
    expires: Annotated[int | None, typer.Option(help="Days until it stops working")] = None,
) -> None:
    """Create a key. The secret is printed once: store it somewhere safe."""
    with session_scope(_state().session_factory) as s:
        user = _user(s, email)
        try:
            key, secret = api_keys.create_key(
                s, user, name, scope or ["read"], actor=CLI_ACTOR, expires_days=expires
            )
        except ValueError as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1) from e
        scopes = ", ".join(key.scopes)
    console.print(f"[green]✓[/] {name} ({scopes})")
    # Plain print: the secret must be copyable without rich's wrapping or styling.
    print(secret)


@keys_app.command("list")
def list_(
    email: Annotated[str | None, typer.Argument(help="Only this account's keys")] = None,
) -> None:
    """List keys (never their secrets)."""
    with session_scope(_state().session_factory) as s:
        owner = _user(s, email) if email else None
        emails = {u.id: u.email for u in s.scalars(select(User))}
        table = Table("key", "name", "owner", "scopes", "last used", "status")
        for k in api_keys.list_keys(s, owner):
            table.add_row(
                k.prefix,
                k.name,
                emails.get(k.user_id, "?"),
                ", ".join(k.scopes),
                k.last_used_at.strftime("%Y-%m-%d %H:%M") if k.last_used_at else "never",
                "active" if api_keys.is_active(k) else "revoked/expired",
            )
    console.print(table)


@keys_app.command("revoke")
def revoke(
    key: Annotated[str, typer.Argument(help="The key's start as `keys list` shows it, or its id")],
) -> None:
    """Revoke a key (programs using it stop working at once)."""
    with session_scope(_state().session_factory) as s:
        found = [k for k in api_keys.list_keys(s) if k.prefix == key or str(k.id) == key]
        ok = len(found) == 1 and api_keys.revoke(s, found[0].id, by=None, actor=CLI_ACTOR)
    if not ok:
        console.print("[red]✗[/] no active key with that id")
        raise typer.Exit(1)
    console.print("[green]✓[/] revoked")


@app.command("mcp")
def mcp(
    key: Annotated[
        str | None,
        typer.Option(envvar="PIXELARCHIVE_API_KEY", help="API key the assistant acts with"),
    ] = None,
) -> None:
    """Run the MCP server on stdio, for an AI assistant on this machine.

    Over the network, point the assistant at http(s)://<server>/mcp instead."""
    try:
        from pixelarchive.mcp.server import build_server
    except ImportError as e:
        console.print(
            "[red]✗[/] the MCP server needs the `mcp` extra: pip install 'pixelarchive[mcp]'"
        )
        raise typer.Exit(1) from e
    secret = key or os.environ.get("PIXELARCHIVE_API_KEY")
    if not secret:
        console.print("[red]✗[/] give an API key with --key or PIXELARCHIVE_API_KEY")
        raise typer.Exit(1)
    state = _state()
    with state.session_factory() as s:
        if api_keys.authenticate(s, secret) is None:
            console.print("[red]✗[/] that API key is invalid, expired or revoked")
            raise typer.Exit(1)
    build_server(state, key=secret).run("stdio")
