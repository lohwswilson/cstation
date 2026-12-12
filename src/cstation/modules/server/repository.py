"""SQLite WAL repository for the Server module (`mod_server_nodes`, `mod_server_metrics`)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cstation.core.db import CoreDB

from .models import ServerConfig


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_node(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["spec"] = json.loads(d["spec_json"]) if d.get("spec_json") else {}
    d["facts"] = json.loads(d["facts_json"]) if d.get("facts_json") else None
    return d


class ServerRepository:
    """Normalized SQLite persistence for managed servers and telemetry metrics."""

    def __init__(self, db: CoreDB) -> None:
        self.db = db
        self._ensure_migrated()

    def _ensure_migrated(self) -> None:
        self.db.apply_module_migrations("server", Path(__file__).parent / "migrations")

    def list_nodes(self, workspace_id: str = "default") -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT id, workspace_id, name, host, ssh_user, ssh_port, ssh_key_path,
                       ssh_key_secret_id, provider, stage, region, spec_json,
                       facts_json, facts_cached_at, created_at, updated_at
                FROM mod_server_nodes
                WHERE workspace_id = ?
                ORDER BY name ASC
                """,
                (workspace_id,),
            ).fetchall()
            return [_row_to_node(r) for r in rows]

    def get_node(self, workspace_id: str, name_or_id: str) -> Optional[dict[str, Any]]:
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT id, workspace_id, name, host, ssh_user, ssh_port, ssh_key_path,
                       ssh_key_secret_id, provider, stage, region, spec_json,
                       facts_json, facts_cached_at, created_at, updated_at
                FROM mod_server_nodes
                WHERE workspace_id = ? AND (id = ? OR name = ?)
                LIMIT 1
                """,
                (workspace_id, name_or_id, name_or_id),
            ).fetchone()
            return _row_to_node(row) if row else None

    def upsert_node(
        self,
        workspace_id: str,
        config: ServerConfig | dict[str, Any],
        *,
        ssh_key_secret_id: Optional[str] = None,
        actor: str = "cli",
    ) -> dict[str, Any]:
        model = config if isinstance(config, ServerConfig) else ServerConfig.model_validate(config)
        spec_dict = model.model_dump(exclude_none=False)
        spec_json = json.dumps(spec_dict, default=str)

        name = model.identity.name
        host = model.access.host
        ssh_user = model.access.user or "root"
        ssh_port = int(model.access.port or 22)
        ssh_key_path = model.access.key
        provider = model.identity.provider or "static"
        stage = model.identity.stage or "prod"
        region = model.identity.region or "manual"
        now = _utc_now()

        existing = self.get_node(workspace_id, name)
        node_id = existing["id"] if existing else str(uuid.uuid4())
        effective_secret_id = (
            ssh_key_secret_id if ssh_key_secret_id is not None else (existing.get("ssh_key_secret_id") if existing else None)
        )

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mod_server_nodes (
                    id, workspace_id, name, host, ssh_user, ssh_port, ssh_key_path,
                    ssh_key_secret_id, provider, stage, region, spec_json,
                    facts_json, facts_cached_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, name)
                DO UPDATE SET host = excluded.host,
                              ssh_user = excluded.ssh_user,
                              ssh_port = excluded.ssh_port,
                              ssh_key_path = excluded.ssh_key_path,
                              ssh_key_secret_id = excluded.ssh_key_secret_id,
                              provider = excluded.provider,
                              stage = excluded.stage,
                              region = excluded.region,
                              spec_json = excluded.spec_json,
                              updated_at = excluded.updated_at
                """,
                (
                    node_id,
                    workspace_id,
                    name,
                    host,
                    ssh_user,
                    ssh_port,
                    ssh_key_path,
                    effective_secret_id,
                    provider,
                    stage,
                    region,
                    spec_json,
                    existing.get("facts_json") if existing else None,
                    existing.get("facts_cached_at") if existing else None,
                    existing.get("created_at") if existing else now,
                    now,
                ),
            )

        self.db.record_revision(
            workspace_id,
            "server",
            node_id,
            "update" if existing else "create",
            actor=actor,
            before=existing["spec"] if existing else None,
            after=spec_dict,
        )
        node = self.get_node(workspace_id, node_id)
        assert node is not None
        return node

    def delete_node(self, workspace_id: str, name_or_id: str, *, actor: str = "cli") -> bool:
        existing = self.get_node(workspace_id, name_or_id)
        if existing is None:
            return False
        with self.db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM mod_server_nodes WHERE workspace_id = ? AND id = ?",
                (workspace_id, existing["id"]),
            )
            deleted = cur.rowcount > 0
        if deleted:
            self.db.record_revision(
                workspace_id,
                "server",
                existing["id"],
                "delete",
                actor=actor,
                before=existing["spec"],
                after=None,
            )
        return deleted

    def save_facts(
        self,
        workspace_id: str,
        name_or_id: str,
        facts: dict[str, Any],
        *,
        cached_at: Optional[str] = None,
    ) -> bool:
        node = self.get_node(workspace_id, name_or_id)
        if node is None:
            return False
        ts = cached_at or _utc_now()
        facts_json = json.dumps(facts, default=str)
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE mod_server_nodes
                SET facts_json = ?, facts_cached_at = ?, updated_at = ?
                WHERE workspace_id = ? AND id = ?
                """,
                (facts_json, ts, _utc_now(), workspace_id, node["id"]),
            )
            return cur.rowcount > 0

    def record_metrics(
        self,
        workspace_id: str,
        name_or_id: str,
        facts: dict[str, Any],
        *,
        timestamp: Optional[str] = None,
    ) -> int:
        node = self.get_node(workspace_id, name_or_id)
        if node is None:
            raise ValueError(f"Server '{name_or_id}' not found in workspace '{workspace_id}'.")

        ts = timestamp or _utc_now()
        mem = facts.get("memory") or {}
        mem_total = mem.get("total_mb", 0) or 0
        mem_used = mem.get("used_mb", 0) or 0
        mem_pct = round((mem_used / mem_total * 100), 1) if mem_total > 0 else None

        du = facts.get("disk_usage") or {}
        disk_total_gb: Optional[float] = None
        disk_used_gb: Optional[float] = None
        disk_pct: Optional[float] = None
        try:
            tot_str = str(du.get("total", ""))
            used_str = str(du.get("used", ""))
            pct_str = str(du.get("percent", ""))
            if tot_str.endswith("G"):
                disk_total_gb = float(tot_str[:-1])
            if used_str.endswith("G"):
                disk_used_gb = float(used_str[:-1])
            if pct_str.endswith("%"):
                disk_pct = float(pct_str[:-1])
        except Exception:
            pass

        ds = facts.get("docker_summary") or {}
        facts_json = json.dumps(facts, default=str)

        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO mod_server_metrics (
                    workspace_id, server_id, server_name, timestamp, load_avg,
                    memory_used_mb, memory_total_mb, memory_pct,
                    disk_used_gb, disk_total_gb, disk_pct,
                    docker_running, docker_total, facts_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    workspace_id,
                    node["id"],
                    node["name"],
                    ts,
                    str(facts.get("load_avg") or ""),
                    mem_used,
                    mem_total,
                    mem_pct,
                    disk_used_gb,
                    disk_total_gb,
                    disk_pct,
                    ds.get("running"),
                    ds.get("total"),
                    facts_json,
                ),
            )
            return cur.lastrowid or 0

    def list_metrics(
        self,
        workspace_id: str,
        server_name: str,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT id, workspace_id, server_id, server_name, timestamp, load_avg,
                       memory_used_mb, memory_total_mb, memory_pct,
                       disk_used_gb, disk_total_gb, disk_pct,
                       docker_running, docker_total
                FROM mod_server_metrics
                WHERE workspace_id = ? AND server_name = ?
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (workspace_id, server_name, limit),
            ).fetchall()
            return [dict(r) for r in rows]
