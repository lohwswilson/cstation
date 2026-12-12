"""CLI adapter for the canonical `server` module (reusing `vps_app` handlers for full parity)."""

from __future__ import annotations

import typer

from cstation.commands.vps.main import (
    vps_add,
    vps_apply,
    vps_init,
    vps_list,
    vps_plan,
    vps_remove,
    vps_ssh,
    vps_status,
)

server_app = typer.Typer(
    name="server",
    help="Server & VPS lifecycle management (alias: vps)",
    invoke_without_command=True,
)


@server_app.callback()
def server_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        ctx.get_help()
        raise typer.Exit(0)


server_app.command("list")(vps_list)
server_app.command("status")(vps_status)
server_app.command("plan")(vps_plan)
server_app.command("apply")(vps_apply)
server_app.command("add")(vps_add)
server_app.command("init", hidden=True)(vps_init)
server_app.command("rm")(vps_remove)
server_app.command("remove", hidden=True)(vps_remove)
server_app.command("ssh")(vps_ssh)
