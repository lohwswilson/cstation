"""CLI adapter for the canonical `container` module (reusing `docker_app` handlers for full parity)."""

from __future__ import annotations

import typer

from cstation.commands.docker.main import (
    docker_apply,
    docker_import,
    docker_plan,
    docker_remove,
    docker_rollback,
    docker_status,
    docker_upgrade,
)

container_app = typer.Typer(
    name="container",
    help="Declarative container runtime management (Docker / Podman; alias: docker)",
    invoke_without_command=True,
)


@container_app.callback()
def container_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        ctx.get_help()
        raise typer.Exit(0)


container_app.command("plan")(docker_plan)
container_app.command("apply")(docker_apply)
container_app.command("upgrade")(docker_upgrade)
container_app.command("rollback")(docker_rollback)
container_app.command("status")(docker_status)
container_app.command("import")(docker_import)
container_app.command("rm")(docker_remove)
container_app.command("remove", hidden=True)(docker_remove)
