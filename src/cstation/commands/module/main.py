#!/usr/bin/env python3
"""CStation module lifecycle commands (list, info, enable, disable, scaffold)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from cstation.core.db import CoreDB, CoreDBError
from cstation.core.modules import (
    ModuleDependencyError,
    ModuleError,
    ModuleNotFoundError,
    ModuleRegistry,
    default_external_modules_dir,
)
from cstation.output import OutputFormat, print_error, print_formatted

console = Console()

module_app = typer.Typer(
    name="module",
    help="Manage CStation modular capabilities (list, enable, disable, scaffold)",
    invoke_without_command=True,
)


def _registry(workspace: str) -> tuple[CoreDB, ModuleRegistry, str]:
    db = CoreDB()
    ws = db.get_workspace(workspace)
    if ws is None:
        raise CoreDBError(f"Workspace '{workspace}' does not exist.")
    return db, ModuleRegistry(db=db), ws["id"]


@module_app.callback()
def module_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        ctx.get_help()
        raise typer.Exit(0)


@module_app.command("list")
def module_list(
    workspace: str = typer.Option("default", "--workspace", "-w", help="Workspace name or ID"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """List discovered modules and their enabled state in the workspace."""
    try:
        _, reg, ws_id = _registry(workspace)
        items = reg.list_modules(ws_id)
    except (CoreDBError, ModuleError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        table = Table(title=f"CStation Modules (workspace: {ws_id})")
        table.add_column("ID", style="cyan", no_wrap=True)
        table.add_column("State", no_wrap=True)
        table.add_column("Source", no_wrap=True)
        table.add_column("Depends")
        table.add_column("Description")
        for m in items:
            state = "[green]enabled[/green]" if m["enabled"] else "[dim]disabled[/dim]"
            deps = ", ".join(m["depends"]) if m["depends"] else "-"
            table.add_row(m["id"], state, m["source"], deps, m["description"])
        console.print(table)

    print_formatted(items, format_type=output, table_renderer=render_table)


@module_app.command("info")
def module_info(
    module_id: str = typer.Argument(..., help="Module ID (e.g. vps, docker, odoo)"),
    workspace: str = typer.Option("default", "--workspace", "-w", help="Workspace name or ID"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Show detailed metadata and dependency info for a module."""
    try:
        _, reg, ws_id = _registry(workspace)
        items = {m["id"]: m for m in reg.list_modules(ws_id)}
        if module_id not in items:
            raise ModuleNotFoundError(f"Module '{module_id}' not found.")
        info = items[module_id]
    except (CoreDBError, ModuleError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        table = Table(title=f"Module: {info['id']}")
        table.add_column("Field", style="cyan", no_wrap=True)
        table.add_column("Value")
        table.add_row("Name", info["name"])
        table.add_row("Version", info["version"])
        table.add_row("State", "enabled" if info["enabled"] else "disabled")
        table.add_row("Source", info["source"])
        table.add_row("Depends", ", ".join(info["depends"]) or "-")
        table.add_row("Active Dependents", ", ".join(info["active_dependents"]) or "-")
        table.add_row("Tables Prefix", info["tables_prefix"])
        table.add_row("CLI Command", str((info.get("cli") or {}).get("command") or "-"))
        table.add_row("Description", info["description"])
        console.print(table)

    print_formatted(info, format_type=output, table_renderer=render_table)


@module_app.command("enable")
def module_enable(
    module_id: str = typer.Argument(..., help="Module ID to enable"),
    workspace: str = typer.Option("default", "--workspace", "-w", help="Workspace name or ID"),
    no_auto_deps: bool = typer.Option(False, "--no-auto-deps", help="Fail instead of auto-enabling dependencies"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Enable a module (and its dependencies) in the workspace."""
    try:
        _, reg, ws_id = _registry(workspace)
        enabled_now = reg.enable_module(ws_id, module_id, auto_enable_deps=not no_auto_deps)
    except (CoreDBError, ModuleError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    payload = {"ok": True, "workspace": ws_id, "module": module_id, "newly_enabled": enabled_now}

    def render_table() -> None:
        if enabled_now:
            console.print(f"[green]✓[/green] Enabled module(s) in '{ws_id}': {', '.join(enabled_now)}")
        else:
            console.print(f"[green]✓[/green] Module '{module_id}' is already enabled in '{ws_id}'")

    print_formatted(payload, format_type=output, table_renderer=render_table)


@module_app.command("disable")
def module_disable(
    module_id: str = typer.Argument(..., help="Module ID to disable"),
    workspace: str = typer.Option("default", "--workspace", "-w", help="Workspace name or ID"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Disable a module in the workspace (guarded by reverse-dependency check; retains data)."""
    try:
        _, reg, ws_id = _registry(workspace)
        reg.disable_module(ws_id, module_id)
    except (CoreDBError, ModuleDependencyError, ModuleNotFoundError, ModuleError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    payload = {"ok": True, "workspace": ws_id, "module": module_id, "enabled": False}

    def render_table() -> None:
        console.print(f"[green]✓[/green] Disabled '{module_id}' in '{ws_id}' (SQLite data retained)")

    print_formatted(payload, format_type=output, table_renderer=render_table)


@module_app.command("scaffold")
def module_scaffold(
    module_id: str = typer.Argument(..., help="New module ID (lowercase letters, digits, underscores)"),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Human-readable display name"),
    depend: Optional[list[str]] = typer.Option(None, "--depend", "-d", help="Required dependency module ID (repeatable)"),
    dest: Optional[Path] = typer.Option(None, "--dest", help="Parent directory (defaults to external modules dir)"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Scaffold a new external CStation module directory with manifest, migrations, and CLI hook."""
    target_root = dest or default_external_modules_dir()
    try:
        reg = ModuleRegistry()
        created = reg.scaffold_module(target_root, module_id, name=name, depends=depend or [])
    except ModuleError as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    payload = {"ok": True, "module_id": module_id, "path": str(created)}

    def render_table() -> None:
        console.print(f"[green]✓[/green] Scaffolded module '{module_id}' at [bold]{created}[/bold]")

    print_formatted(payload, format_type=output, table_renderer=render_table)
