#!/usr/bin/env python3
"""
CStation - Infrastructure Management CLI
Local-first DevOps CLI and Infrastructure-as-Code orchestrator
"""

from __future__ import annotations

import difflib
import importlib
import json
import sys
from dataclasses import dataclass
from typing import Any, Literal, Optional

import click
import typer
from typer.core import TyperGroup
from typer.models import CommandInfo


@dataclass(frozen=True)
class LazyCommandSpec:
    """Metadata for a lazily-imported CLI command or command group."""

    import_path: str
    attr: str
    kind: Literal["group", "command"]
    help: str
    rich_help_panel: Optional[str] = None
    hidden: bool = False


LAZY_COMMANDS: dict[str, LazyCommandSpec] = {
    # Infrastructure
    "server": LazyCommandSpec(
        "cstation.modules.server.cli",
        "server_app",
        "group",
        "Server & VPS lifecycle management (alias: vps)",
        "Infrastructure",
    ),
    "container": LazyCommandSpec(
        "cstation.modules.container.cli",
        "container_app",
        "group",
        "Declarative container runtime management (Docker / Podman; alias: docker)",
        "Infrastructure",
    ),
    "dns": LazyCommandSpec(
        "cstation.commands.dns.main",
        "dns_app",
        "group",
        "DNS zone and record management (Cloudflare)",
        "Infrastructure",
    ),
    "image": LazyCommandSpec(
        "cstation.commands.image.main",
        "image_app",
        "group",
        "Docker image build management",
        "Infrastructure",
    ),
    # Applications & Services
    "odoo": LazyCommandSpec(
        "cstation.commands.odoo.main",
        "odoo_app",
        "group",
        "Odoo database backup, restore, and source code sync",
        "Applications & Services",
    ),
    "hindsight": LazyCommandSpec(
        "cstation.commands.hindsight.main",
        "hindsight_app",
        "group",
        "Hindsight memory service backup and inspection",
        "Applications & Services",
    ),
    "github": LazyCommandSpec(
        "cstation.commands.github.main",
        "github_app",
        "group",
        "GitHub integration & OCA/Odoo module repository management",
        "Applications & Services",
    ),
    # Operations & State
    "tui": LazyCommandSpec(
        "cstation.commands.tui.main",
        "tui_app",
        "group",
        "Interactive TUI dashboard with live VPS & container monitoring",
        "Operations & State",
    ),
    "state": LazyCommandSpec(
        "cstation.commands.state.main",
        "state_app",
        "group",
        "Inspect runtime state, audit logs, and metrics history (SQLite)",
        "Operations & State",
    ),
    "lint": LazyCommandSpec(
        "cstation.commands.lint.main",
        "lint_app",
        "group",
        "Pre-flight configuration linter & schema validator",
        "Operations & State",
    ),
    "config": LazyCommandSpec(
        "cstation.commands.config.main",
        "config_app",
        "group",
        "Manage CStation configuration: export, import, inspect",
        "Operations & State",
    ),
    "doctor": LazyCommandSpec(
        "cstation.commands.doctor.main",
        "doctor_app",
        "group",
        "Diagnose local CLI environment, dependencies, and config health",
        "Operations & State",
    ),
    "module": LazyCommandSpec(
        "cstation.commands.module.main",
        "module_app",
        "group",
        "Manage modular capabilities (list, enable, disable, scaffold)",
        "Operations & State",
    ),
    "migrate": LazyCommandSpec(
        "cstation.commands.migrate.main",
        "migrate_app",
        "group",
        "Migrate legacy ~/.config/cstation/ YAML and state.db into SQLite",
        "Operations & State",
    ),
    "workspace": LazyCommandSpec(
        "cstation.commands.workspace.main",
        "workspace_app",
        "group",
        "Manage isolated CStation workspaces in SQLite",
        "Operations & State",
    ),
    "secret": LazyCommandSpec(
        "cstation.commands.secret.main",
        "secret_app",
        "group",
        "Manage AES-256-GCM encrypted secrets in SQLite",
        "Operations & State",
    ),
    # CLI Utilities
    "version": LazyCommandSpec(
        "cstation.commands.version.main",
        "version",
        "command",
        "Show CStation version",
        "CLI Utilities",
    ),
    "update": LazyCommandSpec(
        "cstation.commands.update.main",
        "update",
        "command",
        "Update CStation CLI to the latest version.",
        "CLI Utilities",
    ),
    "completion": LazyCommandSpec(
        "cstation.commands.completion.main",
        "completion_app",
        "group",
        "Shell auto-completion utilities (bash, zsh, fish)",
        "CLI Utilities",
    ),
    # Hidden aliases
    "docker": LazyCommandSpec(
        "cstation.commands.docker.main",
        "docker_app",
        "group",
        "Declarative container management (alias for container)",
        hidden=True,
    ),
    "vps": LazyCommandSpec(
        "cstation.commands.vps.main",
        "vps_app",
        "group",
        "Server & VPS lifecycle management (alias for server)",
        hidden=True,
    ),
    "cloudflare": LazyCommandSpec(
        "cstation.commands.cloudflare.main",
        "cloudflare_app",
        "group",
        "Cloudflare DNS management (legacy alias for dns)",
        hidden=True,
    ),
    "check": LazyCommandSpec(
        "cstation.commands.lint.main",
        "lint_app",
        "group",
        "Pre-flight configuration linter & schema validator",
        hidden=True,
    ),
    "ui": LazyCommandSpec(
        "cstation.commands.tui.main",
        "tui_app",
        "group",
        "Interactive TUI dashboard with live VPS & container monitoring",
        hidden=True,
    ),
    "dashboard": LazyCommandSpec(
        "cstation.commands.tui.main",
        "run_tui",
        "command",
        "Interactive TUI dashboard with live VPS & container monitoring",
        hidden=True,
    ),
    "self-update": LazyCommandSpec(
        "cstation.commands.update.main",
        "update",
        "command",
        "Update CStation CLI to the latest version.",
        hidden=True,
    ),
}


class LazyTyperGroup(TyperGroup):
    """TyperGroup that defers importing subcommand modules until invoked."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._loaded_commands: dict[str, click.Command] = {}
        self._stub_commands: dict[str, click.Command] = {}
        self._stub_mode: bool = False

    def list_commands(self, ctx: click.Context) -> list[str]:
        names = list(LAZY_COMMANDS.keys())
        for name in self.commands:
            if name not in LAZY_COMMANDS:
                names.append(name)
        return names

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        prev = self._stub_mode
        self._stub_mode = True
        try:
            super().format_help(ctx, formatter)
        finally:
            self._stub_mode = prev

    def shell_complete(self, ctx: click.Context, incomplete: str) -> list[Any]:
        prev = self._stub_mode
        self._stub_mode = True
        try:
            return super().shell_complete(ctx, incomplete)
        finally:
            self._stub_mode = prev

    def get_command(self, ctx: click.Context, cmd_name: str) -> Optional[click.Command]:
        if cmd_name in self.commands:
            return self.commands[cmd_name]
        if cmd_name in self._loaded_commands:
            return self._loaded_commands[cmd_name]

        spec = LAZY_COMMANDS.get(cmd_name)
        if spec is None:
            return None

        if self._stub_mode:
            stub = self._stub_commands.get(cmd_name)
            if stub is None:
                stub = click.Command(name=cmd_name, help=spec.help, hidden=spec.hidden)
                stub.rich_help_panel = spec.rich_help_panel  # type: ignore[attr-defined]
                self._stub_commands[cmd_name] = stub
            return stub

        module = importlib.import_module(spec.import_path)
        target = getattr(module, spec.attr)
        if spec.kind == "group":
            cmd: click.Command = typer.main.get_group(target)
        else:
            cmd = typer.main.get_command_from_info(
                CommandInfo(
                    name=cmd_name,
                    callback=target,
                    help=spec.help,
                    hidden=spec.hidden,
                    rich_help_panel=spec.rich_help_panel,
                ),
                pretty_exceptions_short=True,
                rich_markup_mode=self.rich_markup_mode,
            )

        cmd.name = cmd_name
        cmd.hidden = spec.hidden
        cmd.rich_help_panel = spec.rich_help_panel  # type: ignore[attr-defined]
        self._loaded_commands[cmd_name] = cmd
        return cmd

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[Optional[str], Optional[click.Command], list[str]]:
        try:
            return click.core.Group.resolve_command(self, ctx, args)
        except click.UsageError as e:
            if self.suggest_commands and args:
                available_commands = [name for name, spec in LAZY_COMMANDS.items() if not spec.hidden]
                for name, cmd in self.commands.items():
                    if name not in LAZY_COMMANDS and not getattr(cmd, "hidden", False):
                        available_commands.append(name)
                matches = difflib.get_close_matches(args[0], available_commands)
                if matches:
                    suggestions = ", ".join(f"{m!r}" for m in matches)
                    message = e.message.rstrip(".")
                    e.message = f"{message}. Did you mean {suggestions}?"
            raise


def version_callback(value: bool) -> None:
    if value:
        from .commands.version.main import version

        version()
        raise typer.Exit()


# Initialize main Typer app with lazy subcommand loading
app = typer.Typer(
    name="cstation",
    cls=LazyTyperGroup,
    help="Infrastructure Management CLI for DevOps",
    invoke_without_command=True,
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    version: bool = typer.Option(None, "--version", callback=version_callback, is_eager=True),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show configuration loading details"),
    workspace: Optional[str] = typer.Option(
        None,
        "--workspace",
        "-w",
        envvar="CSTATION_WORKSPACE",
        help="Active CStation workspace",
    ),
) -> None:
    """Infrastructure Management CLI for DevOps"""
    if workspace is not None or "cstation.core.runtime" in sys.modules:
        from .core.runtime import set_active_workspace

        set_active_workspace(workspace)

    if ctx.invoked_subcommand is None:
        ctx.get_help()
        raise typer.Exit(0)

    if ctx.invoked_subcommand not in ("version", "completion"):
        from .config import initialize_configuration

        initialize_configuration(verbose=verbose)


def _json_output_requested(argv: list[str]) -> bool:
    for idx, arg in enumerate(argv):
        if arg == "--output=json":
            return True
        if arg in ("--output", "-o") and idx + 1 < len(argv) and argv[idx + 1].lower() == "json":
            return True
    return False


def main() -> None:
    """Main entry point for the CLI application"""
    try:
        app()
    except (typer.Exit, click.Abort):
        # Normal CLI control flow — let Click handle exit codes.
        raise
    except Exception as e:
        if "cstation.config" in sys.modules and sys.modules["cstation.config"].config_manager.verbose:
            # --verbose: surface the full traceback for debugging.
            raise
        if _json_output_requested(sys.argv[1:]):
            sys.stderr.write(json.dumps({"ok": False, "error": str(e)}) + "\n")
        else:
            from rich.console import Console

            Console(stderr=True).print(f"[red]✗[/red] {e}")
        raise typer.Exit(1)


if __name__ == "__main__":
    main()
