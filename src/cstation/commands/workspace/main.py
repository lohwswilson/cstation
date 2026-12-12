#!/usr/bin/env python3
"""CStation workspace management commands (list, create, use, rm)."""

from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from cstation.core.db import CoreDB, CoreDBError
from cstation.output import OutputFormat, print_error, print_formatted

console = Console()

workspace_app = typer.Typer(
    name="workspace",
    help="Manage isolated CStation infrastructure workspaces in SQLite",
    invoke_without_command=True,
)


@workspace_app.callback()
def workspace_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        ctx.get_help()
        raise typer.Exit(0)


@workspace_app.command("list")
def workspace_list(
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """List all workspaces stored in CoreDB."""
    try:
        db = CoreDB()
        items = db.list_workspaces()
    except CoreDBError as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        table = Table(title="CStation Workspaces")
        table.add_column("Name", style="cyan", no_wrap=True)
        table.add_column("Default", no_wrap=True)
        table.add_column("ID", style="dim")
        table.add_column("Description")
        for ws in items:
            default_mark = "[green]✓[/green]" if ws["is_default"] else ""
            table.add_row(ws["name"], default_mark, ws["id"], ws["description"])
        console.print(table)

    print_formatted(items, format_type=output, table_renderer=render_table)


@workspace_app.command("create")
def workspace_create(
    name: str = typer.Argument(..., help="Workspace name (e.g. ANSIS, PerfectWork)"),
    description: str = typer.Option("", "--description", "-d", help="Optional workspace description"),
    make_default: bool = typer.Option(False, "--default", help="Set newly created workspace as default"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Create a new workspace."""
    try:
        db = CoreDB()
        ws = db.create_workspace(name, description=description, make_default=make_default)
        db.record_audit("workspace create", workspace_id=ws["id"], target=ws["name"], status="success")
    except Exception as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        console.print(f"[green]✓[/green] Created workspace [bold]{ws['name']}[/bold] (id={ws['id']})")

    print_formatted({"ok": True, "workspace": ws}, format_type=output, table_renderer=render_table)


@workspace_app.command("use")
def workspace_use(
    name: str = typer.Argument(..., help="Workspace name or ID to activate as default"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Switch the default active workspace."""
    try:
        db = CoreDB()
        ws = db.set_default_workspace(name)
        db.record_audit("workspace use", workspace_id=ws["id"], target=ws["name"], status="success")
    except Exception as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        console.print(f"[green]✓[/green] Default workspace set to [bold]{ws['name']}[/bold]")

    print_formatted({"ok": True, "workspace": ws}, format_type=output, table_renderer=render_table)


@workspace_app.command("rm")
@workspace_app.command("remove", hidden=True)
def workspace_remove(
    name: str = typer.Argument(..., help="Workspace name or ID to delete"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Delete a workspace and its scoped records from SQLite."""
    try:
        db = CoreDB()
        ws: Optional[dict] = db.get_workspace(name)
        if ws is None:
            raise CoreDBError(f"Workspace '{name}' not found.")

        if not yes:
            if output == OutputFormat.JSON:
                print_error("Confirmation required. Pass --yes for non-interactive execution.", output_format=output)
                raise typer.Exit(1)
            if not typer.confirm(f"Delete workspace '{ws['name']}' and all its scoped data?", default=False):
                console.print("[dim]Aborted.[/dim]")
                raise typer.Exit(0)

        deleted = db.delete_workspace(ws["id"])
        db.record_audit("workspace rm", target=ws["name"], status="success")
    except typer.Exit:
        raise
    except Exception as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        console.print(f"[green]✓[/green] Removed workspace [bold]{ws['name']}[/bold]")

    print_formatted({"ok": deleted, "removed": ws["name"]}, format_type=output, table_renderer=render_table)
