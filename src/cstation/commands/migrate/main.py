#!/usr/bin/env python3
"""Migrate legacy ~/.config/cstation/ YAML files and state.db into CoreDB."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from cstation.config import CSTATION_CONFIG_DIR
from cstation.core.db import CoreDB
from cstation.core.migrate import migrate_from_legacy_dir
from cstation.core.vault import SecretsVault
from cstation.output import OutputFormat, print_error, print_formatted

console = Console()

migrate_app = typer.Typer(
    name="migrate",
    help="Non-destructively migrate legacy ~/.config/cstation/ YAML and state.db into SQLite",
    invoke_without_command=True,
)


@migrate_app.callback()
def migrate_cmd(
    ctx: typer.Context,
    source: Optional[Path] = typer.Option(None, "--source", "-s", help="Legacy config directory (default: ~/.config/cstation)"),
    workspace: str = typer.Option("default", "--workspace", "-w", help="Target workspace name or ID"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview migration counts without writing to SQLite"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Import legacy YAML configs, secrets, and state.db into the unified SQLite WAL database."""
    if ctx.invoked_subcommand is not None:
        return

    src_dir = source or Path(CSTATION_CONFIG_DIR)
    try:
        db = CoreDB()
        vault = None if dry_run else SecretsVault(db)
        report = migrate_from_legacy_dir(src_dir, db, vault, workspace=workspace, dry_run=dry_run)
    except Exception as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        mode = "Dry-Run" if report["dry_run"] else "Complete"
        table = Table(title=f"CStation Legacy Migration ({mode})")
        table.add_column("Item", style="cyan", no_wrap=True)
        table.add_column("Count", justify="right")
        for key, count in report["counts"].items():
            table.add_row(key, str(count))
        console.print(table)
        console.print(f"Source: [dim]{report['source_dir']}[/dim] (untouched)")
        console.print(f"Database: [bold]{report['db_path']}[/bold] (workspace: {report['workspace']})")
        for w in report["warnings"]:
            console.print(f"[yellow]⚠[/yellow] {w}")

    print_formatted(report, format_type=output, table_renderer=render_table)
