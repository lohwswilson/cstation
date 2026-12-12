#!/usr/bin/env python3
"""CStation encrypted secrets vault commands (init-key, list, set, get, rm)."""

from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from cstation.core.db import CoreDB, CoreDBError
from cstation.core.runtime import get_active_workspace
from cstation.core.vault import ENV_MASTER_KEY, SecretsVault, VaultError, generate_master_key
from cstation.output import OutputFormat, print_error, print_formatted

console = Console()

secret_app = typer.Typer(
    name="secret",
    help="Manage AES-256-GCM encrypted secrets in SQLite",
    invoke_without_command=True,
)


def _resolve_ws_id(db: CoreDB, workspace: Optional[str]) -> str:
    target = workspace or get_active_workspace()
    if target:
        ws = db.get_workspace(target)
        if ws is None:
            raise CoreDBError(f"Workspace '{target}' not found.")
        return str(ws["id"])
    return str(db.get_default_workspace()["id"])


@secret_app.callback()
def secret_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        ctx.get_help()
        raise typer.Exit(0)


@secret_app.command("init-key")
def secret_init_key(
    print_only: bool = typer.Option(False, "--print-only", help="Generate and print a master key without modifying Keychain"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Check or initialize the AES-256-GCM vault master key."""
    if print_only:
        key_b64 = generate_master_key()
        payload = {"ok": True, "source": "generated", "env_var": ENV_MASTER_KEY, "key": key_b64}

        def render_print() -> None:
            console.print(f"export {ENV_MASTER_KEY}={key_b64}")

        print_formatted(payload, format_type=output, table_renderer=render_print)
        return

    try:
        db = CoreDB()
        vault = SecretsVault(db, auto_create_key=True)
        already = vault.has_master_key()
        if not already:
            vault._get_or_init_master_key(allow_create=True)
        payload = {"ok": True, "already_configured": already, "status": "ready"}
    except VaultError as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        if already:
            console.print("[green]✓[/green] Vault master key is already configured.")
        else:
            console.print("[green]✓[/green] Generated and stored vault master key in OS Keychain.")

    print_formatted(payload, format_type=output, table_renderer=render_table)


@secret_app.command("list")
def secret_list(
    workspace: Optional[str] = typer.Option(None, "--workspace", "-w", help="Workspace name or ID"),
    scope: Optional[str] = typer.Option(None, "--scope", "-s", help="Filter by scope type (global, provider, vps, container, oauth, ssh_key)"),
    ref: Optional[str] = typer.Option(None, "--ref", "-r", help="Filter by scope ref (e.g. cloudflare, sg01/odoo)"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """List encrypted secrets (metadata only — never outputs plaintext)."""
    try:
        db = CoreDB()
        ws_id = _resolve_ws_id(db, workspace)
        vault = SecretsVault(db)
        items = vault.list_secrets(ws_id, scope_type=scope, scope_ref=ref)
    except (CoreDBError, VaultError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        table = Table(title=f"Encrypted Secrets (workspace: {ws_id})")
        table.add_column("Scope", style="cyan", no_wrap=True)
        table.add_column("Ref", no_wrap=True)
        table.add_column("Key", style="bold")
        table.add_column("Updated", style="dim")
        for item in items:
            table.add_row(item["scope_type"], item["scope_ref"] or "-", item["key_name"], item["updated_at"])
        console.print(table)

    print_formatted(items, format_type=output, table_renderer=render_table)


@secret_app.command("set")
def secret_set(
    key_name: str = typer.Argument(..., help="Secret key name (e.g. api_token, POSTGRES_PASSWORD)"),
    value: Optional[str] = typer.Option(None, "--value", "-v", help="Secret value (prompts securely if omitted)"),
    scope: str = typer.Option("global", "--scope", "-s", help="Scope type (global, provider, vps, container, oauth, ssh_key)"),
    ref: str = typer.Option("", "--ref", "-r", help="Scope ref (e.g. cloudflare, sg01/SG01_DB)"),
    workspace: Optional[str] = typer.Option(None, "--workspace", "-w", help="Workspace name or ID"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Encrypt and store a secret in SQLite."""
    secret_val = value if value is not None else typer.prompt(f"Value for {key_name}", hide_input=True)
    try:
        db = CoreDB()
        ws_id = _resolve_ws_id(db, workspace)
        vault = SecretsVault(db)
        secret_id = vault.set_secret(ws_id, scope, ref, key_name, secret_val)
        db.record_audit("secret set", workspace_id=ws_id, target=f"{scope}:{ref}:{key_name}", status="success")
    except (CoreDBError, VaultError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    payload = {
        "ok": True,
        "id": secret_id,
        "workspace": ws_id,
        "scope_type": scope,
        "scope_ref": ref,
        "key_name": key_name,
    }

    def render_table() -> None:
        target = f"{scope}:{ref}:{key_name}" if ref else f"{scope}:{key_name}"
        console.print(f"[green]✓[/green] Stored encrypted secret [bold]{target}[/bold] in '{ws_id}'")

    print_formatted(payload, format_type=output, table_renderer=render_table)


@secret_app.command("get")
def secret_get(
    key_name: str = typer.Argument(..., help="Secret key name"),
    scope: str = typer.Option("global", "--scope", "-s", help="Scope type"),
    ref: str = typer.Option("", "--ref", "-r", help="Scope ref"),
    workspace: Optional[str] = typer.Option(None, "--workspace", "-w", help="Workspace name or ID"),
    reveal: bool = typer.Option(False, "--reveal", help="Decrypt and display plaintext value (audited)"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Retrieve a secret (masked by default; pass --reveal to decrypt plaintext)."""
    try:
        db = CoreDB()
        ws_id = _resolve_ws_id(db, workspace)
        vault = SecretsVault(db, auto_create_key=False)
        plaintext = vault.get_secret(ws_id, scope, ref, key_name)
        if plaintext is None:
            print_error(f"Secret '{scope}:{ref}:{key_name}' not found.", output_format=output)
            raise typer.Exit(1)
        if reveal:
            db.record_audit("secret reveal", workspace_id=ws_id, target=f"{scope}:{ref}:{key_name}", status="success")
        display_val = plaintext if reveal else "********"
    except typer.Exit:
        raise
    except (CoreDBError, VaultError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    payload = {
        "workspace": ws_id,
        "scope_type": scope,
        "scope_ref": ref,
        "key_name": key_name,
        "revealed": reveal,
        "value": display_val,
    }

    def render_table() -> None:
        console.print(display_val)

    print_formatted(payload, format_type=output, table_renderer=render_table)


@secret_app.command("rm")
@secret_app.command("remove", hidden=True)
def secret_rm(
    key_name: str = typer.Argument(..., help="Secret key name"),
    scope: str = typer.Option("global", "--scope", "-s", help="Scope type"),
    ref: str = typer.Option("", "--ref", "-r", help="Scope ref"),
    workspace: Optional[str] = typer.Option(None, "--workspace", "-w", help="Workspace name or ID"),
    output: OutputFormat = typer.Option(OutputFormat.TABLE, "--output", "-o", help="Output format: table, json, or yaml"),
) -> None:
    """Delete an encrypted secret from SQLite."""
    try:
        db = CoreDB()
        ws_id = _resolve_ws_id(db, workspace)
        vault = SecretsVault(db, auto_create_key=False)
        deleted = vault.delete_secret(ws_id, scope, ref, key_name)
        if not deleted:
            print_error(f"Secret '{scope}:{ref}:{key_name}' not found.", output_format=output)
            raise typer.Exit(1)
        db.record_audit("secret rm", workspace_id=ws_id, target=f"{scope}:{ref}:{key_name}", status="success")
    except typer.Exit:
        raise
    except (CoreDBError, VaultError) as e:
        print_error(str(e), output_format=output)
        raise typer.Exit(1)

    def render_table() -> None:
        console.print(f"[green]✓[/green] Deleted secret [bold]{scope}:{ref}:{key_name}[/bold]")

    print_formatted({"ok": True, "deleted": key_name}, format_type=output, table_renderer=render_table)
