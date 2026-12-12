"""Non-destructive migration from legacy ~/.config/cstation/ YAML files into CoreDB + SecretsVault."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Optional

import yaml

from .db import CoreDB
from .modules import ModuleRegistry
from .vault import SecretsVault


def _parse_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def _flatten_secret_dict(data: Any, prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(data, dict):
        for k, v in data.items():
            sub_key = f"{prefix}.{k}" if prefix else str(k)
            items.extend(_flatten_secret_dict(v, sub_key))
    elif data is not None:
        items.append((prefix, str(data)))
    return items


def migrate_from_legacy_dir(
    source_dir: Path,
    db: CoreDB,
    vault: Optional[SecretsVault],
    *,
    workspace: str = "default",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import legacy ~/.config/cstation/ YAML, secrets, and state.db into CoreDB without altering source_dir."""
    source = Path(source_dir).expanduser()
    warnings: list[str] = []

    counts: dict[str, int] = {
        "vps_nodes": 0,
        "containers": 0,
        "facts_snapshots": 0,
        "dns_zones": 0,
        "image_recipes": 0,
        "github_configs": 0,
        "secrets": 0,
        "audit_log": 0,
        "vps_metrics": 0,
    }

    if not source.exists():
        return {
            "dry_run": dry_run,
            "source_dir": str(source),
            "db_path": str(db.db_path),
            "workspace": workspace,
            "counts": counts,
            "warnings": [f"Source directory does not exist: {source}"],
        }

    # Ensure target workspace exists (or record warning in dry_run)
    ws = db.get_workspace(workspace)
    if ws is None:
        if dry_run:
            ws_id = workspace
        else:
            ws = db.create_workspace(workspace, description=f"Migrated from {source}")
            ws_id = ws["id"]
    else:
        ws_id = ws["id"]

    if not dry_run:
        ModuleRegistry(db=db).ensure_workspace_defaults(ws_id)

    # 1. config.yaml (provider tokens + vps.secrets)
    config_yaml = source / "config.yaml"
    if not config_yaml.is_file():
        alt_yaml = source / "config.yml"
        if alt_yaml.is_file():
            config_yaml = alt_yaml
    if config_yaml.is_file():
        try:
            cfg = yaml.safe_load(config_yaml.read_text(encoding="utf-8")) or {}
            if isinstance(cfg, dict):
                vps_sec_root = (cfg.get("vps") or {}).get("secrets") or {}
                if isinstance(vps_sec_root, dict):
                    for host, svc_map in vps_sec_root.items():
                        if not isinstance(svc_map, dict):
                            continue
                        for svc_name, kv in svc_map.items():
                            for k, v in _flatten_secret_dict(kv):
                                counts["secrets"] += 1
                                if not dry_run and vault is not None:
                                    vault.set_secret(ws_id, "container", f"{host}/{svc_name}", k, v)

                for section, content in cfg.items():
                    if section == "vps":
                        continue
                    for k, v in _flatten_secret_dict(content):
                        counts["secrets"] += 1
                        if not dry_run and vault is not None:
                            vault.set_secret(ws_id, "provider", str(section), k, v)
        except Exception as e:
            warnings.append(f"Failed to parse {config_yaml}: {e}")

    # 2. .env secrets
    dotenv_file = source / ".env"
    if dotenv_file.is_file():
        try:
            for k, v in _parse_dotenv(dotenv_file).items():
                counts["secrets"] += 1
                if not dry_run and vault is not None:
                    vault.set_secret(ws_id, "global", "dotenv", k, v)
        except Exception as e:
            warnings.append(f"Failed to parse {dotenv_file}: {e}")

    # 3. netcup-oauth.json
    netcup_oauth = source / "netcup-oauth.json"
    if netcup_oauth.is_file():
        try:
            raw_json = netcup_oauth.read_text(encoding="utf-8")
            counts["secrets"] += 1
            if not dry_run and vault is not None:
                vault.set_secret(ws_id, "oauth", "netcup", "oauth_json", raw_json)
        except Exception as e:
            warnings.append(f"Failed to read {netcup_oauth}: {e}")

    # 4. VPS nodes, container fragments, and .facts.json
    vps_root = source / "vps"
    if vps_root.is_dir():
        for node_dir in sorted(vps_root.iterdir(), key=lambda p: p.name):
            if not node_dir.is_dir() or node_dir.name.startswith("."):
                continue
            vps_yaml = node_dir / "vps.yaml"
            if vps_yaml.is_file():
                try:
                    data = yaml.safe_load(vps_yaml.read_text(encoding="utf-8")) or {}
                    counts["vps_nodes"] += 1
                    if not dry_run:
                        db.kv_set(ws_id, "vps", f"node:{node_dir.name}", data)
                except Exception as e:
                    warnings.append(f"Failed to parse {vps_yaml}: {e}")

            facts_file = node_dir / ".facts.json"
            if facts_file.is_file():
                try:
                    facts_data = json.loads(facts_file.read_text(encoding="utf-8"))
                    counts["facts_snapshots"] += 1
                    if not dry_run:
                        db.kv_set(ws_id, "vps", f"facts:{node_dir.name}", facts_data)
                except Exception as e:
                    warnings.append(f"Failed to parse {facts_file}: {e}")

            for entry in sorted(node_dir.iterdir(), key=lambda p: p.name):
                if (
                    not entry.is_file()
                    or entry.name.startswith(".")
                    or entry.name == "vps.yaml"
                    or entry.suffix not in (".yaml", ".yml")
                ):
                    continue
                try:
                    frag = yaml.safe_load(entry.read_text(encoding="utf-8")) or {}
                    counts["containers"] += 1
                    if not dry_run:
                        db.kv_set(ws_id, "docker", f"container:{node_dir.name}:{entry.stem}", frag)
                except Exception as e:
                    warnings.append(f"Failed to parse {entry}: {e}")

    # 5. DNS zones
    dns_root = source / "dns"
    if dns_root.is_dir():
        for entry in sorted(dns_root.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.name.startswith(".") or entry.suffix not in (".yaml", ".yml"):
                continue
            try:
                zone_data = yaml.safe_load(entry.read_text(encoding="utf-8")) or {}
                counts["dns_zones"] += 1
                if not dry_run:
                    db.kv_set(ws_id, "dns", f"zone:{entry.stem}", zone_data)
            except Exception as e:
                warnings.append(f"Failed to parse {entry}: {e}")

    # 6. Images
    images_root = source / "images"
    if images_root.is_dir():
        for img_dir in sorted(images_root.iterdir(), key=lambda p: p.name):
            if not img_dir.is_dir() or img_dir.name.startswith("."):
                continue
            img_yaml = img_dir / "image.yaml"
            if img_yaml.is_file():
                try:
                    img_data = yaml.safe_load(img_yaml.read_text(encoding="utf-8")) or {}
                    img_data.setdefault("_context_dir", str(img_dir.resolve()))
                    counts["image_recipes"] += 1
                    if not dry_run:
                        db.kv_set(ws_id, "image", f"recipe:{img_dir.name}", img_data)
                except Exception as e:
                    warnings.append(f"Failed to parse {img_yaml}: {e}")

    # 7. GitHub configs
    gh_root = source / "github"
    if gh_root.is_dir():
        for entry in sorted(gh_root.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.name.startswith(".") or entry.suffix not in (".yaml", ".yml"):
                continue
            try:
                gh_data = yaml.safe_load(entry.read_text(encoding="utf-8")) or {}
                counts["github_configs"] += 1
                if not dry_run:
                    db.kv_set(ws_id, "github", f"config:{entry.name}", gh_data)
            except Exception as e:
                warnings.append(f"Failed to parse {entry}: {e}")

    # 8. Legacy state.db (audit_log + vps_metrics)
    legacy_state_db = source / "state.db"
    if legacy_state_db.is_file():
        try:
            src_conn = sqlite3.connect(f"file:{legacy_state_db}?mode=ro", uri=True, timeout=5.0)
            src_conn.row_factory = sqlite3.Row
            try:
                tables = {
                    r[0]
                    for r in src_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "audit_log" in tables:
                    audit_rows = src_conn.execute(
                        "SELECT timestamp, command, target, status, duration_ms, message FROM audit_log"
                    ).fetchall()
                    if dry_run:
                        counts["audit_log"] += len(audit_rows)
                    else:
                        with db.transaction() as dst:
                            existing_keys = {
                                (r["timestamp"], r["command"], r["target"] or "")
                                for r in dst.execute(
                                    "SELECT timestamp, command, target FROM audit_log WHERE workspace_id = ?",
                                    (ws_id,),
                                ).fetchall()
                            }
                            for r in audit_rows:
                                key = (r["timestamp"], r["command"], r["target"] or "")
                                if key in existing_keys:
                                    continue
                                dst.execute(
                                    """
                                    INSERT INTO audit_log (workspace_id, timestamp, command, target, status, duration_ms, message)
                                    VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        ws_id,
                                        r["timestamp"],
                                        r["command"],
                                        r["target"],
                                        r["status"],
                                        r["duration_ms"] or 0,
                                        r["message"],
                                    ),
                                )
                                existing_keys.add(key)
                                counts["audit_log"] += 1

                if "vps_metrics" in tables:
                    metric_rows = src_conn.execute(
                        """
                        SELECT vps_name, timestamp, load_avg, memory_used_mb, memory_total_mb, memory_pct,
                               disk_used_gb, disk_total_gb, disk_pct, docker_running, docker_total, facts_json
                        FROM vps_metrics
                        """
                    ).fetchall()
                    if dry_run:
                        counts["vps_metrics"] += len(metric_rows)
                    else:
                        with db.transaction() as dst:
                            existing_m = {
                                (r["vps_name"], r["timestamp"])
                                for r in dst.execute(
                                    "SELECT vps_name, timestamp FROM vps_metrics WHERE workspace_id = ?",
                                    (ws_id,),
                                ).fetchall()
                            }
                            for r in metric_rows:
                                key = (r["vps_name"], r["timestamp"])
                                if key in existing_m:
                                    continue
                                dst.execute(
                                    """
                                    INSERT INTO vps_metrics (
                                        workspace_id, vps_name, timestamp, load_avg,
                                        memory_used_mb, memory_total_mb, memory_pct,
                                        disk_used_gb, disk_total_gb, disk_pct,
                                        docker_running, docker_total, facts_json
                                    )
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        ws_id,
                                        r["vps_name"],
                                        r["timestamp"],
                                        r["load_avg"],
                                        r["memory_used_mb"],
                                        r["memory_total_mb"],
                                        r["memory_pct"],
                                        r["disk_used_gb"],
                                        r["disk_total_gb"],
                                        r["disk_pct"],
                                        r["docker_running"],
                                        r["docker_total"],
                                        r["facts_json"],
                                    ),
                                )
                                existing_m.add(key)
                                counts["vps_metrics"] += 1
            finally:
                src_conn.close()
        except Exception as e:
            warnings.append(f"Failed to migrate {legacy_state_db}: {e}")

    if not dry_run:
        db.record_audit(
            "migrate",
            workspace_id=ws_id,
            target=str(source),
            status="success",
            message=json.dumps(counts),
        )

    return {
        "dry_run": dry_run,
        "source_dir": str(source),
        "db_path": str(db.db_path),
        "workspace": ws_id,
        "counts": counts,
        "warnings": warnings,
    }
