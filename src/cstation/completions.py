"""Lightweight filesystem-based shell completion callbacks for CStation CLI."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _config_dir() -> Path:
    env_dir = os.environ.get("CSTATION_CONFIG_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "cstation"


def _safe_iterdir(path: Path) -> list[Path]:
    try:
        if not path.is_dir():
            return []
        return sorted(path.iterdir(), key=lambda p: p.name)
    except OSError:
        return []


def complete_vps_name(ctx: Any, args: Any = None, incomplete: str = "") -> list[str]:
    """Complete configured VPS directory names under ~/.config/cstation/vps/."""
    vps_root = _config_dir() / "vps"
    subdirs = [p for p in _safe_iterdir(vps_root) if p.is_dir() and not p.name.startswith(".")]
    with_yaml = [p.name for p in subdirs if (p / "vps.yaml").is_file()]
    candidates = with_yaml if with_yaml else [p.name for p in subdirs]
    return [name for name in sorted(candidates) if name.startswith(incomplete)]


def complete_container_name(ctx: Any, args: Any = None, incomplete: str = "") -> list[str]:
    """Complete container fragment names, scoped to --vps/vps when already provided."""
    params = getattr(ctx, "params", None) or {}
    vps_arg = params.get("vps") or params.get("target")

    search_dirs: list[Path] = []
    if vps_arg:
        vps_path = Path(str(vps_arg)).expanduser()
        if vps_path.is_dir():
            search_dirs.append(vps_path)
        else:
            search_dirs.append(_config_dir() / "vps" / str(vps_arg))
    else:
        vps_root = _config_dir() / "vps"
        search_dirs.extend(
            p for p in _safe_iterdir(vps_root) if p.is_dir() and not p.name.startswith(".")
        )

    names: set[str] = set()
    for d in search_dirs:
        for entry in _safe_iterdir(d):
            if (
                entry.is_file()
                and entry.suffix in (".yaml", ".yml")
                and not entry.name.startswith(".")
                and entry.name != "vps.yaml"
            ):
                names.add(entry.stem)

    return [name for name in sorted(names) if name.startswith(incomplete)]


def complete_dns_domain(ctx: Any, args: Any = None, incomplete: str = "") -> list[str]:
    """Complete DNS domain zone names under ~/.config/cstation/dns/."""
    dns_root = _config_dir() / "dns"
    names = [
        entry.stem
        for entry in _safe_iterdir(dns_root)
        if entry.is_file() and entry.suffix in (".yaml", ".yml") and not entry.name.startswith(".")
    ]
    return [name for name in sorted(names) if name.startswith(incomplete)]


def complete_image_name(ctx: Any, args: Any = None, incomplete: str = "") -> list[str]:
    """Complete Docker image recipe names from config and workspace image directories."""
    roots = [
        _config_dir() / "images",
        Path.cwd() / "images",
        Path.cwd() / "config" / "images",
    ]
    names: set[str] = set()
    for root in roots:
        for entry in _safe_iterdir(root):
            if entry.is_dir() and not entry.name.startswith("."):
                names.add(entry.name)
    return [name for name in sorted(names) if name.startswith(incomplete)]
