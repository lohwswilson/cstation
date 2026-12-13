#!/usr/bin/env python3
"""Diagnostic checks for CStation CLI environment, dependencies, and config health."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import sys
from importlib.metadata import PackageNotFoundError, version as pkg_version
from pathlib import Path
from typing import Any

import typer
import yaml
from rich.console import Console
from rich.table import Table

from cstation.config import (
    CSTATION_CONFIG_DIR,
    CSTATION_DNS_DIR,
    CSTATION_IMAGES_DIR,
    CSTATION_VPS_DIR,
)
from cstation.output import OutputFormat, print_formatted
from cstation.state import get_db_path

console = Console()

doctor_app = typer.Typer(
    name="doctor",
    help="Diagnose local CLI environment, dependencies, and config health",
    invoke_without_command=True,
)


def _check_item(check: str, status: str, detail: str, hint: str = "") -> dict[str, Any]:
    return {
        "check": check,
        "status": status,
        "detail": detail,
        "hint": hint,
    }


def _check_secret_permissions(check_name: str, path: Path) -> dict[str, Any]:
    if not path.exists():
        return _check_item(check_name, "info", f"{path} not present", "")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return _check_item(
            check_name,
            "warn",
            f"{path} has mode {oct(mode)} (group/other accessible)",
            f"chmod 600 {path}",
        )
    return _check_item(check_name, "ok", f"{path} ({oct(mode)})")


def run_doctor_checks() -> list[dict[str, Any]]:
    """Run local environment, tool, permission, SSH key, and state DB checks."""
    checks: list[dict[str, Any]] = []

    # 1. Python version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 15):
        checks.append(_check_item("python", "ok", f"Python {py_ver}"))
    else:
        checks.append(
            _check_item("python", "fail", f"Python {py_ver} (< 3.15)", "Install Python 3.15+")
        )

    # 2. Installed package version
    try:
        ver = pkg_version("cstation")
        checks.append(_check_item("cstation", "ok", f"v{ver}"))
    except PackageNotFoundError:
        checks.append(_check_item("cstation", "info", "dev (package metadata not installed)"))

    # 3. Required/optional external CLI tools
    for tool in ("ssh", "rsync", "git"):
        path = shutil.which(tool)
        if path:
            checks.append(_check_item(tool, "ok", path))
        else:
            checks.append(_check_item(tool, "warn", "not found in PATH", f"Install {tool}"))

    uv_path = shutil.which("uv")
    checks.append(
        _check_item("uv", "ok", uv_path)
        if uv_path
        else _check_item("uv", "info", "not found in PATH", "Install uv for fast upgrades")
    )

    docker_path = shutil.which("docker")
    podman_path = shutil.which("podman")
    if docker_path or podman_path:
        runtimes = [p for p in (docker_path, podman_path) if p]
        checks.append(_check_item("container_runtime", "ok", ", ".join(runtimes)))
    else:
        checks.append(
            _check_item(
                "container_runtime",
                "info",
                "neither docker nor podman found in PATH",
                "Needed only for local image builds",
            )
        )

    # 4. Config directory & secret permissions
    cfg_dir = Path(CSTATION_CONFIG_DIR)
    if cfg_dir.is_dir():
        checks.append(_check_item("config_dir", "ok", str(cfg_dir)))
    else:
        checks.append(
            _check_item(
                "config_dir",
                "warn",
                f"{cfg_dir} does not exist",
                "Run 'cstation server add' or 'cstation config import' to initialize",
            )
        )

    checks.append(_check_secret_permissions("config_permissions", cfg_dir / "config.yaml"))
    checks.append(_check_secret_permissions("env_permissions", cfg_dir / ".env"))

    # 5. Inventory summary
    vps_dir = Path(CSTATION_VPS_DIR)
    dns_dir = Path(CSTATION_DNS_DIR)
    images_dir = Path(CSTATION_IMAGES_DIR)

    vps_count = len(list(vps_dir.glob("*/vps.yaml"))) if vps_dir.is_dir() else 0
    dns_count = (
        len([p for p in dns_dir.iterdir() if p.is_file() and p.suffix in (".yaml", ".yml")])
        if dns_dir.is_dir()
        else 0
    )
    img_count = len(list(images_dir.glob("*/image.yaml"))) if images_dir.is_dir() else 0
    checks.append(
        _check_item(
            "inventory",
            "ok" if (vps_count or dns_count or img_count) else "info",
            f"{vps_count} VPS, {dns_count} DNS zones, {img_count} images",
        )
    )

    # 6. SSH keys referenced in vps.yaml files
    missing_keys: list[str] = []
    checked_keys = 0
    if vps_dir.is_dir():
        for vps_file in sorted(vps_dir.glob("*/vps.yaml")):
            try:
                raw = yaml.safe_load(vps_file.read_text(encoding="utf-8")) or {}
            except Exception:
                continue
            key_path = (raw.get("access") or {}).get("key")
            if key_path:
                checked_keys += 1
                expanded = Path(os.path.expanduser(str(key_path)))
                if not expanded.exists():
                    missing_keys.append(f"{vps_file.parent.name}: {key_path}")

    if missing_keys:
        checks.append(
            _check_item(
                "ssh_keys",
                "warn",
                f"{len(missing_keys)} missing SSH key(s): {', '.join(missing_keys)}",
                "Verify access.key paths in vps.yaml",
            )
        )
    else:
        detail = (
            f"all {checked_keys} configured SSH key(s) found"
            if checked_keys
            else "no explicit access.key paths configured"
        )
        checks.append(_check_item("ssh_keys", "ok", detail))

    # 7. SQLite runtime state DB
    db_path = get_db_path()
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                row = conn.execute("PRAGMA quick_check;").fetchone()
            finally:
                conn.close()
            if row and row[0] == "ok":
                checks.append(_check_item("state_db", "ok", f"{db_path} (integrity ok)"))
            else:
                checks.append(
                    _check_item(
                        "state_db",
                        "fail",
                        f"{db_path} integrity check returned {row[0] if row else 'empty'}",
                        "Inspect or recreate state.db",
                    )
                )
        except Exception as e:
            checks.append(
                _check_item("state_db", "fail", f"{db_path}: {e}", "Inspect state.db permissions/integrity")
            )
    else:
        checks.append(_check_item("state_db", "info", f"{db_path} (not initialized yet)"))

    # 8. Core SQLite WAL database (cstation.db)
    from cstation.core.db import get_core_db_path
    from cstation.core.modules import ModuleRegistry
    from cstation.core.vault import ENV_MASTER_KEY, EnvKeyProvider

    core_db_path = get_core_db_path()
    if core_db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{core_db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                qc = conn.execute("PRAGMA quick_check;").fetchone()
                ver_row = conn.execute("SELECT MAX(version) FROM schema_migrations;").fetchone()
            finally:
                conn.close()
            qc_val = qc[0] if qc else "unknown"
            schema_ver = ver_row[0] if ver_row and ver_row[0] is not None else 0
            if qc_val == "ok":
                checks.append(_check_item("core_db", "ok", f"{core_db_path} (schema v{schema_ver}, integrity ok)"))
            else:
                checks.append(
                    _check_item(
                        "core_db",
                        "fail",
                        f"{core_db_path} integrity check returned {qc_val}",
                        "Inspect or restore cstation.db",
                    )
                )
        except Exception as e:
            checks.append(_check_item("core_db", "fail", f"{core_db_path}: {e}", "Inspect cstation.db integrity"))
    else:
        checks.append(
            _check_item(
                "core_db",
                "info",
                f"{core_db_path} (not initialized yet)",
                "Run 'cstation migrate' to import legacy config",
            )
        )

    # 9. Vault master key status (non-interactive check)
    try:
        env_key = EnvKeyProvider().get_key()
        if env_key is not None:
            checks.append(_check_item("vault_key", "ok", f"{ENV_MASTER_KEY} configured"))
        else:
            checks.append(
                _check_item(
                    "vault_key",
                    "info",
                    f"{ENV_MASTER_KEY} not set (uses OS Keychain when unlocked)",
                    "Run 'cstation secret init-key' to initialize",
                )
            )
    except Exception as e:
        checks.append(_check_item("vault_key", "warn", f"Invalid {ENV_MASTER_KEY}: {e}"))

    # 10. Discovered modules
    try:
        manifests = ModuleRegistry(include_entry_points=False).discover()
        builtin_cnt = sum(1 for m in manifests.values() if m.source == "builtin")
        ext_cnt = len(manifests) - builtin_cnt
        checks.append(
            _check_item(
                "modules",
                "ok",
                f"{len(manifests)} module(s) discovered ({builtin_cnt} builtin, {ext_cnt} external)",
            )
        )
    except Exception as e:
        checks.append(_check_item("modules", "warn", f"Module discovery error: {e}"))

    # 11. Module doctor_checks extension hooks (only when CoreDB already exists)
    if core_db_path.is_file():
        try:
            from cstation.core.db import CoreDB
            from cstation.core.runtime import CoreRuntime

            rt = CoreRuntime(db=CoreDB(core_db_path))
            rt.activate_workspace_modules()
            mod_ctx = rt.module_context()
            for hook_name, hook_fn in sorted(rt.extensions.get("doctor_checks").items()):
                try:
                    res = hook_fn(mod_ctx)
                    if isinstance(res, dict):
                        checks.append(
                            _check_item(
                                str(res.get("check") or hook_name),
                                str(res.get("status") or "ok"),
                                str(res.get("detail") or ""),
                                str(res.get("hint") or ""),
                            )
                        )
                    else:
                        checks.append(_check_item(hook_name, "ok", str(res)))
                except Exception as exc:
                    checks.append(_check_item(hook_name, "warn", f"Hook error: {exc}"))
        except Exception as e:
            checks.append(_check_item("module_doctor_checks", "warn", f"Module doctor hooks error: {e}"))

    return checks


@doctor_app.callback()
def doctor(
    ctx: typer.Context,
    output: OutputFormat = typer.Option(
        OutputFormat.TABLE,
        "--output",
        "-o",
        help="Output format: table, json, or yaml",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit with code 1 if any warnings are found",
    ),
) -> None:
    """Diagnose local CLI environment, dependencies, and config health."""
    if ctx.invoked_subcommand is not None:
        return

    checks = run_doctor_checks()
    summary = {
        "ok": sum(1 for c in checks if c["status"] == "ok"),
        "info": sum(1 for c in checks if c["status"] == "info"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "fail": sum(1 for c in checks if c["status"] == "fail"),
    }
    overall_ok = summary["fail"] == 0 and (not strict or summary["warn"] == 0)

    def render_table() -> None:
        table = Table(title="CStation Doctor Diagnostics")
        table.add_column("Check", style="cyan", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Detail")
        table.add_column("Hint", style="dim")

        badges = {
            "ok": "[green]✓ ok[/green]",
            "info": "[blue]ℹ info[/blue]",
            "warn": "[yellow]⚠ warn[/yellow]",
            "fail": "[red]✗ fail[/red]",
        }
        for item in checks:
            table.add_row(
                item["check"],
                badges.get(item["status"], item["status"]),
                item["detail"],
                item["hint"],
            )
        console.print(table)
        console.print(
            f"\nSummary: [green]{summary['ok']} ok[/green], "
            f"[blue]{summary['info']} info[/blue], "
            f"[yellow]{summary['warn']} warn[/yellow], "
            f"[red]{summary['fail']} fail[/red]"
        )

    payload = {
        "ok": overall_ok,
        "summary": summary,
        "checks": checks,
    }
    print_formatted(payload, format_type=output, table_renderer=render_table)

    if not overall_ok:
        raise typer.Exit(1)
