"""Deterministic GitOps YAML export and import for CoreDB workspaces (secrets excluded)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import yaml

from .db import CoreDB, CoreDBError
from .modules import ModuleRegistry


def _dump_yaml(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True),
        encoding="utf-8",
    )


def export_workspace_yaml(
    db: CoreDB,
    dest_dir: Path,
    *,
    workspace: str = "default",
) -> dict[str, Any]:
    """Export declarative workspace state from CoreDB to deterministic YAML files (never exports secrets)."""
    ws = db.get_workspace(workspace)
    if ws is None:
        raise CoreDBError(f"Workspace '{workspace}' not found.")

    ws_id = ws["id"]
    out = Path(dest_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    counts = {
        "vps_nodes": 0,
        "containers": 0,
        "dns_zones": 0,
        "image_recipes": 0,
        "github_configs": 0,
        "modules": 0,
    }

    # 1. workspace.yaml
    _dump_yaml(
        out / "workspace.yaml",
        {
            "apiVersion": "cstation/v1",
            "kind": "Workspace",
            "name": ws["name"],
            "description": ws["description"],
        },
    )

    # 2. modules.yaml
    mods = ModuleRegistry(db=db, include_entry_points=False).list_modules(ws_id)
    _dump_yaml(
        out / "modules.yaml",
        {
            "modules": {m["id"]: bool(m["enabled"]) for m in sorted(mods, key=lambda x: x["id"])},
        },
    )
    counts["modules"] = len(mods)

    # 3. Server/VPS nodes (normalized mod_server_nodes + any fallback module_kv)
    from cstation.modules.server.repository import ServerRepository

    server_repo = ServerRepository(db)
    exported_servers: set[str] = set()
    for node in server_repo.list_nodes(ws_id):
        _dump_yaml(out / "vps" / node["name"] / "vps.yaml", node["spec"])
        exported_servers.add(node["name"])
        counts["vps_nodes"] += 1
    for key, data in sorted(db.kv_list(ws_id, "vps", prefix="node:").items()):
        vps_name = key.split(":", 1)[1]
        if vps_name in exported_servers:
            continue
        _dump_yaml(out / "vps" / vps_name / "vps.yaml", data)
        counts["vps_nodes"] += 1

    # 4. Containers (normalized mod_container_units + any fallback module_kv)
    from cstation.modules.container.repository import ContainerRepository

    container_repo = ContainerRepository(db)
    exported_containers: set[tuple[str, str]] = set()
    for unit in container_repo.list_containers(ws_id):
        _dump_yaml(out / "vps" / unit["server_name"] / f"{unit['fragment_name']}.yaml", unit["spec"])
        exported_containers.add((unit["server_name"], unit["fragment_name"]))
        counts["containers"] += 1
    for ns in ("container", "docker"):
        for key, data in sorted(db.kv_list(ws_id, ns, prefix="container:").items()):
            rest = key.split(":", 1)[1]
            if ":" in rest:
                vps_name, container_name = rest.split(":", 1)
                if (vps_name, container_name) in exported_containers:
                    continue
                _dump_yaml(out / "vps" / vps_name / f"{container_name}.yaml", data)
                exported_containers.add((vps_name, container_name))
                counts["containers"] += 1

    # 5. DNS zones
    for key, data in sorted(db.kv_list(ws_id, "dns", prefix="zone:").items()):
        zone = key.split(":", 1)[1]
        _dump_yaml(out / "dns" / f"{zone}.yaml", data)
        counts["dns_zones"] += 1

    # 6. Images
    for key, data in sorted(db.kv_list(ws_id, "image", prefix="recipe:").items()):
        img = key.split(":", 1)[1]
        _dump_yaml(out / "images" / img / "image.yaml", data)
        counts["image_recipes"] += 1

    # 7. GitHub configs
    for key, data in sorted(db.kv_list(ws_id, "github", prefix="config:").items()):
        fname = key.split(":", 1)[1]
        _dump_yaml(out / "github" / fname, data)
        counts["github_configs"] += 1

    return {
        "workspace": ws["name"],
        "workspace_id": ws_id,
        "dest_dir": str(out),
        "secrets_exported": 0,
        "counts": counts,
    }


def import_workspace_yaml(
    db: CoreDB,
    source_dir: Path,
    *,
    workspace: Optional[str] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import an exported GitOps YAML workspace directory back into CoreDB."""
    src = Path(source_dir).expanduser()
    if not src.is_dir():
        raise CoreDBError(f"Source directory does not exist: {src}")

    ws_meta_file = src / "workspace.yaml"
    ws_name = workspace
    ws_desc = ""
    if ws_meta_file.is_file():
        meta = yaml.safe_load(ws_meta_file.read_text(encoding="utf-8")) or {}
        if not ws_name:
            ws_name = str(meta.get("name") or "default")
        ws_desc = str(meta.get("description") or "")
    ws_name = ws_name or "default"

    ws = db.get_workspace(ws_name)
    if ws is None:
        if dry_run:
            ws_id = ws_name
        else:
            ws = db.create_workspace(ws_name, description=ws_desc)
            ws_id = ws["id"]
    else:
        ws_id = ws["id"]

    counts = {
        "vps_nodes": 0,
        "containers": 0,
        "dns_zones": 0,
        "image_recipes": 0,
        "github_configs": 0,
        "modules": 0,
    }

    reg = ModuleRegistry(db=db, include_entry_points=False)
    if not dry_run:
        reg.ensure_workspace_defaults(ws_id)

    modules_file = src / "modules.yaml"
    if modules_file.is_file():
        mod_raw = yaml.safe_load(modules_file.read_text(encoding="utf-8")) or {}
        mod_map = mod_raw.get("modules") or {}
        if isinstance(mod_map, dict):
            counts["modules"] = len(mod_map)
            if not dry_run:
                # Enable first in dependency order, then disable disabled ones in reverse order
                to_enable = [mid for mid, enabled in mod_map.items() if enabled]
                to_disable = [mid for mid, enabled in mod_map.items() if not enabled]
                available = reg.discover()
                for mid in reg.resolve_load_order([m for m in to_enable if m in available]):
                    reg.enable_module(ws_id, mid, auto_enable_deps=True)
                for mid in reversed(reg.resolve_load_order([m for m in to_disable if m in available])):
                    if mid in available:
                        try:
                            reg.disable_module(ws_id, mid)
                        except Exception:
                            pass

    vps_dir = src / "vps"
    if vps_dir.is_dir():
        from cstation.modules.container.repository import ContainerRepository
        from cstation.modules.server.repository import ServerRepository

        server_repo = None if dry_run else ServerRepository(db)
        container_repo = None if dry_run else ContainerRepository(db)
        for node_dir in sorted(vps_dir.iterdir(), key=lambda p: p.name):
            if not node_dir.is_dir() or node_dir.name.startswith("."):
                continue
            vps_yaml = node_dir / "vps.yaml"
            if vps_yaml.is_file():
                counts["vps_nodes"] += 1
                if not dry_run and server_repo is not None:
                    data = yaml.safe_load(vps_yaml.read_text(encoding="utf-8")) or {}
                    try:
                        if isinstance(data, dict):
                            data.setdefault("identity", {})
                            if isinstance(data["identity"], dict):
                                data["identity"].setdefault("name", node_dir.name)
                        server_repo.upsert_node(ws_id, data, actor="yaml_import")
                    except Exception:
                        db.kv_set(ws_id, "vps", f"node:{node_dir.name}", data)
            frags = [
                frag
                for frag in sorted(node_dir.iterdir(), key=lambda p: p.name)
                if frag.is_file()
                and not frag.name.startswith(".")
                and frag.name != "vps.yaml"
                and frag.suffix in (".yaml", ".yml")
            ]
            for idx, frag in enumerate(frags):
                counts["containers"] += 1
                if not dry_run and container_repo is not None:
                    data = yaml.safe_load(frag.read_text(encoding="utf-8")) or {}
                    try:
                        if isinstance(data, dict):
                            data.setdefault("name", frag.stem)
                        container_repo.upsert_container(
                            ws_id,
                            node_dir.name,
                            data,
                            fragment_name=frag.stem,
                            sort_order=idx,
                            actor="yaml_import",
                        )
                    except Exception:
                        db.kv_set(ws_id, "container", f"container:{node_dir.name}:{frag.stem}", data)

    dns_dir = src / "dns"
    if dns_dir.is_dir():
        for zf in sorted(dns_dir.iterdir(), key=lambda p: p.name):
            if zf.is_file() and not zf.name.startswith(".") and zf.suffix in (".yaml", ".yml"):
                counts["dns_zones"] += 1
                if not dry_run:
                    data = yaml.safe_load(zf.read_text(encoding="utf-8")) or {}
                    db.kv_set(ws_id, "dns", f"zone:{zf.stem}", data)

    img_dir = src / "images"
    if img_dir.is_dir():
        for entry in sorted(img_dir.iterdir(), key=lambda p: p.name):
            img_yaml = entry / "image.yaml"
            if entry.is_dir() and img_yaml.is_file():
                counts["image_recipes"] += 1
                if not dry_run:
                    data = yaml.safe_load(img_yaml.read_text(encoding="utf-8")) or {}
                    db.kv_set(ws_id, "image", f"recipe:{entry.name}", data)

    gh_dir = src / "github"
    if gh_dir.is_dir():
        for entry in sorted(gh_dir.iterdir(), key=lambda p: p.name):
            if entry.is_file() and not entry.name.startswith(".") and entry.suffix in (".yaml", ".yml"):
                counts["github_configs"] += 1
                if not dry_run:
                    data = yaml.safe_load(entry.read_text(encoding="utf-8")) or {}
                    db.kv_set(ws_id, "github", f"config:{entry.name}", data)

    if not dry_run:
        db.record_audit("yaml import", workspace_id=ws_id, target=str(src), status="success")

    return {
        "dry_run": dry_run,
        "workspace": ws_name,
        "workspace_id": ws_id,
        "source_dir": str(src),
        "counts": counts,
    }
