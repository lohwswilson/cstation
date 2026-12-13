"""SQLite WAL repository for the Container module (`mod_container_units`)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cstation.core.db import CoreDB
from cstation.modules.server.repository import ServerRepository

from .models import ContainerConfig, extract_runtime, infer_service_type


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_unit(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["enabled"] = bool(d.get("enabled", 1))
    d["spec"] = json.loads(d["spec_json"]) if d.get("spec_json") else {}
    d["last_status"] = json.loads(d["last_status_json"]) if d.get("last_status_json") else None
    return d


class ContainerRepository:
    """Normalized SQLite persistence for declarative container units."""

    def __init__(self, db: CoreDB) -> None:
        self.db = db
        self._ensure_migrated()

    def _ensure_migrated(self) -> None:
        # Guarantee mod_server_nodes exists before applying FK-bearing container DDL
        ServerRepository(self.db)
        self.db.apply_module_migrations("container", Path(__file__).parent / "migrations")

    def list_containers(
        self,
        workspace_id: str = "default",
        *,
        server_name: Optional[str] = None,
        runtime: Optional[str] = None,
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [workspace_id]
        if server_name is not None:
            clauses.append("server_name = ?")
            params.append(server_name)
        if runtime is not None:
            clauses.append("runtime = ?")
            params.append(runtime)
        if enabled_only:
            clauses.append("enabled = 1")
        where = " AND ".join(clauses)
        with self.db.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT id, workspace_id, server_id, server_name, name, fragment_name,
                       kind, service_type, runtime, image, enabled, state, sort_order,
                       spec_json, last_status_json, last_checked_at, created_at, updated_at
                FROM mod_container_units
                WHERE {where}
                ORDER BY server_name ASC, sort_order ASC, fragment_name ASC
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_unit(r) for r in rows]

    def get_container(
        self,
        workspace_id: str,
        server_name: str,
        name_or_id: str,
    ) -> Optional[dict[str, Any]]:
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT id, workspace_id, server_id, server_name, name, fragment_name,
                       kind, service_type, runtime, image, enabled, state, sort_order,
                       spec_json, last_status_json, last_checked_at, created_at, updated_at
                FROM mod_container_units
                WHERE workspace_id = ? AND server_name = ?
                  AND (id = ? OR name = ? OR fragment_name = ?)
                LIMIT 1
                """,
                (workspace_id, server_name, name_or_id, name_or_id, name_or_id),
            ).fetchone()
            return _row_to_unit(row) if row else None

    def upsert_container(
        self,
        workspace_id: str,
        server_name: str,
        config: ContainerConfig | dict[str, Any],
        *,
        fragment_name: Optional[str] = None,
        runtime: Optional[str] = None,
        service_type: Optional[str] = None,
        sort_order: int = 0,
        actor: str = "cli",
    ) -> dict[str, Any]:
        model = config if isinstance(config, ContainerConfig) else ContainerConfig.model_validate(config)
        spec_dict = model.model_dump(exclude_none=False)
        effective_runtime = extract_runtime(spec_dict, override=runtime)
        if runtime is not None or "runtime" in spec_dict:
            spec_dict["runtime"] = effective_runtime

        name = model.name or fragment_name or "container"
        frag = fragment_name or name
        if not model.name:
            spec_dict["name"] = name

        eff_service_type = service_type or infer_service_type(spec_dict)
        now = _utc_now()
        spec_json = json.dumps(spec_dict, default=str)

        with self.db.transaction() as conn:
            srv_row = conn.execute(
                "SELECT id FROM mod_server_nodes WHERE workspace_id = ? AND name = ?",
                (workspace_id, server_name),
            ).fetchone()
            server_id = srv_row["id"] if srv_row else None

        existing = self.get_container(workspace_id, server_name, name)
        unit_id = existing["id"] if existing else str(uuid.uuid4())

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mod_container_units (
                    id, workspace_id, server_id, server_name, name, fragment_name,
                    kind, service_type, runtime, image, enabled, state, sort_order,
                    spec_json, last_status_json, last_checked_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, server_name, name)
                DO UPDATE SET server_id = excluded.server_id,
                              fragment_name = excluded.fragment_name,
                              kind = excluded.kind,
                              service_type = excluded.service_type,
                              runtime = excluded.runtime,
                              image = excluded.image,
                              enabled = excluded.enabled,
                              state = excluded.state,
                              sort_order = excluded.sort_order,
                              spec_json = excluded.spec_json,
                              updated_at = excluded.updated_at
                """,
                (
                    unit_id,
                    workspace_id,
                    server_id,
                    server_name,
                    name,
                    frag,
                    model.kind or "Container",
                    eff_service_type,
                    effective_runtime,
                    model.image,
                    1 if model.enabled else 0,
                    model.state or "present",
                    int(sort_order),
                    spec_json,
                    existing.get("last_status_json") if existing else None,
                    existing.get("last_checked_at") if existing else None,
                    existing.get("created_at") if existing else now,
                    now,
                ),
            )

        self.db.record_revision(
            workspace_id,
            "container",
            unit_id,
            "update" if existing else "create",
            actor=actor,
            before=existing["spec"] if existing else None,
            after=spec_dict,
        )
        unit = self.get_container(workspace_id, server_name, unit_id)
        assert unit is not None
        return unit

    def delete_container(
        self,
        workspace_id: str,
        server_name: str,
        name_or_id: str,
        *,
        actor: str = "cli",
    ) -> bool:
        existing = self.get_container(workspace_id, server_name, name_or_id)
        if existing is None:
            return False
        with self.db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM mod_container_units WHERE workspace_id = ? AND id = ?",
                (workspace_id, existing["id"]),
            )
            deleted = cur.rowcount > 0
        if deleted:
            self.db.record_revision(
                workspace_id,
                "container",
                existing["id"],
                "delete",
                actor=actor,
                before=existing["spec"],
                after=None,
            )
        return deleted

    def save_status(
        self,
        workspace_id: str,
        server_name: str,
        name_or_id: str,
        status: dict[str, Any],
        *,
        checked_at: Optional[str] = None,
    ) -> bool:
        existing = self.get_container(workspace_id, server_name, name_or_id)
        if existing is None:
            return False
        ts = checked_at or _utc_now()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE mod_container_units
                SET last_status_json = ?, last_checked_at = ?, updated_at = ?
                WHERE workspace_id = ? AND id = ?
                """,
                (json.dumps(status, default=str), ts, _utc_now(), workspace_id, existing["id"]),
            )
            return cur.rowcount > 0
