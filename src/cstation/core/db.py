"""Core SQLite WAL storage engine and migration runner for CStation."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

CORE_TABLES = frozenset(
    {
        "schema_migrations",
        "workspaces",
        "installed_modules",
        "module_migrations",
        "module_kv",
        "secrets",
        "config_revisions",
        "jobs",
        "audit_log",
        "vps_metrics",
    }
)

MAX_KV_BYTES = 256 * 1024  # 256 KB per module_kv value

_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$")
_FORBIDDEN_CORE_DDL_RE = re.compile(
    r"\b(?:ALTER|DROP)\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:\"?main\"?\.)?\"?("
    + "|".join(sorted(CORE_TABLES))
    + r")\"?\b",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_core_data_dir() -> Path:
    """Return the OS-standard application data directory for CStation."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CStation"
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "CStation"
        return Path.home() / "AppData" / "Roaming" / "CStation"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data).expanduser() / "cstation"
    return Path.home() / ".local" / "share" / "cstation"


def get_core_db_path() -> Path:
    """Return path to the unified CStation SQLite database."""
    env_path = os.environ.get("CSTATION_DB")
    if env_path:
        return Path(env_path).expanduser()
    return get_core_data_dir() / "cstation.db"


class CoreDBError(RuntimeError):
    """Base exception for CoreDB errors."""


class CoreDB:
    """SQLite WAL repository for workspaces, modules, revisions, audit logs, and KV."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_core_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_core_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection configured for WAL mode and foreign key integrity."""
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Context manager wrapping a transactional SQLite connection."""
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_core_schema(self) -> None:
        migrations_dir = Path(__file__).parent / "migrations"
        migration_files: list[tuple[int, Path]] = []
        for entry in sorted(migrations_dir.iterdir()):
            m = _MIGRATION_FILE_RE.match(entry.name)
            if m and entry.is_file():
                migration_files.append((int(m.group(1)), entry))
        migration_files.sort(key=lambda item: item[0])

        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version    INTEGER PRIMARY KEY,
                    name       TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                """
            )
            applied = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, sql_path in migration_files:
                if version in applied:
                    continue
                sql = sql_path.read_text(encoding="utf-8")
                conn.executescript(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, sql_path.name, _utc_now()),
                )

            existing_ws = conn.execute("SELECT COUNT(*) AS cnt FROM workspaces").fetchone()["cnt"]
            if existing_ws == 0:
                now = _utc_now()
                conn.execute(
                    """
                    INSERT INTO workspaces (id, name, description, is_default, created_at, updated_at)
                    VALUES ('default', 'default', 'Default CStation workspace', 1, ?, ?)
                    """,
                    (now, now),
                )

    def schema_version(self) -> int:
        with self.transaction() as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"] or 0)

    def quick_check(self) -> str:
        with self.transaction() as conn:
            row = conn.execute("PRAGMA quick_check;").fetchone()
            return str(row[0]) if row else "unknown"

    # ------------------------------------------------------------------
    # Workspaces
    # ------------------------------------------------------------------

    def list_workspaces(self) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT id, name, description, is_default, created_at, updated_at "
                "FROM workspaces ORDER BY is_default DESC, name ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_workspace(self, name_or_id: str) -> Optional[dict[str, Any]]:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT id, name, description, is_default, created_at, updated_at "
                "FROM workspaces WHERE id = ? OR name = ?",
                (name_or_id, name_or_id),
            ).fetchone()
            return dict(row) if row else None

    def get_default_workspace(self) -> dict[str, Any]:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT id, name, description, is_default, created_at, updated_at "
                "FROM workspaces WHERE is_default = 1 LIMIT 1"
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, name, description, is_default, created_at, updated_at "
                    "FROM workspaces ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
            if row is None:
                raise CoreDBError("No workspace exists in CoreDB.")
            return dict(row)

    def create_workspace(
        self,
        name: str,
        description: str = "",
        *,
        make_default: bool = False,
        workspace_id: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise CoreDBError("Workspace name cannot be empty.")
        ws_id = workspace_id or str(uuid.uuid4())
        now = _utc_now()
        with self.transaction() as conn:
            if make_default:
                conn.execute("UPDATE workspaces SET is_default = 0")
            conn.execute(
                """
                INSERT INTO workspaces (id, name, description, is_default, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ws_id, clean_name, description, 1 if make_default else 0, now, now),
            )
        ws = self.get_workspace(ws_id)
        assert ws is not None
        return ws

    def set_default_workspace(self, name_or_id: str) -> dict[str, Any]:
        ws = self.get_workspace(name_or_id)
        if ws is None:
            raise CoreDBError(f"Workspace '{name_or_id}' not found.")
        now = _utc_now()
        with self.transaction() as conn:
            conn.execute("UPDATE workspaces SET is_default = 0")
            conn.execute(
                "UPDATE workspaces SET is_default = 1, updated_at = ? WHERE id = ?",
                (now, ws["id"]),
            )
        updated = self.get_workspace(ws["id"])
        assert updated is not None
        return updated

    def delete_workspace(self, name_or_id: str) -> bool:
        ws = self.get_workspace(name_or_id)
        if ws is None:
            return False
        all_ws = self.list_workspaces()
        if len(all_ws) <= 1:
            raise CoreDBError("Cannot delete the only remaining workspace.")
        with self.transaction() as conn:
            conn.execute("DELETE FROM workspaces WHERE id = ?", (ws["id"],))
            if ws["is_default"]:
                fallback = conn.execute(
                    "SELECT id FROM workspaces ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
                if fallback:
                    conn.execute("UPDATE workspaces SET is_default = 1 WHERE id = ?", (fallback["id"],))
        return True

    # ------------------------------------------------------------------
    # Module migrations
    # ------------------------------------------------------------------

    def apply_module_migrations(self, module_id: str, migrations_dir: Path) -> list[int]:
        """Run numbered SQL migrations for a module, rejecting DDL against core tables."""
        if not migrations_dir.is_dir():
            return []

        pending_files: list[tuple[int, Path]] = []
        for entry in sorted(migrations_dir.iterdir()):
            m = _MIGRATION_FILE_RE.match(entry.name)
            if m and entry.is_file():
                pending_files.append((int(m.group(1)), entry))
        pending_files.sort(key=lambda item: item[0])
        if not pending_files:
            return []

        applied_now: list[int] = []
        with self.transaction() as conn:
            existing = {
                row["version"]
                for row in conn.execute(
                    "SELECT version FROM module_migrations WHERE module_id = ?",
                    (module_id,),
                ).fetchall()
            }
            for version, sql_path in pending_files:
                if version in existing:
                    continue
                sql = sql_path.read_text(encoding="utf-8")
                match = _FORBIDDEN_CORE_DDL_RE.search(sql)
                if match:
                    raise CoreDBError(
                        f"Module '{module_id}' migration '{sql_path.name}' attempts forbidden DDL on core table '{match.group(1)}'."
                    )
                conn.executescript(sql)
                conn.execute(
                    "INSERT INTO module_migrations (module_id, version, name, applied_at) VALUES (?, ?, ?, ?)",
                    (module_id, version, sql_path.name, _utc_now()),
                )
                applied_now.append(version)

        return applied_now

    # ------------------------------------------------------------------
    # Namespaced Module KV (256 KB max per value)
    # ------------------------------------------------------------------

    def kv_set(self, workspace_id: str, module_id: str, key: str, value: Any) -> None:
        encoded = json.dumps(value, default=str)
        if len(encoded.encode("utf-8")) > MAX_KV_BYTES:
            raise CoreDBError(
                f"module_kv value for '{module_id}:{key}' exceeds {MAX_KV_BYTES} bytes limit."
            )
        now = _utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO module_kv (workspace_id, module_id, key, value_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, module_id, key)
                DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (workspace_id, module_id, key, encoded, now),
            )

    def kv_get(self, workspace_id: str, module_id: str, key: str, default: Any = None) -> Any:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT value_json FROM module_kv WHERE workspace_id = ? AND module_id = ? AND key = ?",
                (workspace_id, module_id, key),
            ).fetchone()
            if row is None:
                return default
            return json.loads(row["value_json"])

    def kv_list(self, workspace_id: str, module_id: str, prefix: str = "") -> dict[str, Any]:
        with self.transaction() as conn:
            if prefix:
                rows = conn.execute(
                    "SELECT key, value_json FROM module_kv WHERE workspace_id = ? AND module_id = ? AND key LIKE ? ORDER BY key ASC",
                    (workspace_id, module_id, f"{prefix}%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT key, value_json FROM module_kv WHERE workspace_id = ? AND module_id = ? ORDER BY key ASC",
                    (workspace_id, module_id),
                ).fetchall()
            return {r["key"]: json.loads(r["value_json"]) for r in rows}

    def kv_delete(self, workspace_id: str, module_id: str, key: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM module_kv WHERE workspace_id = ? AND module_id = ? AND key = ?",
                (workspace_id, module_id, key),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Revisions & Audit Log
    # ------------------------------------------------------------------

    def record_revision(
        self,
        workspace_id: str,
        entity_type: str,
        entity_id: str,
        action: str,
        *,
        actor: str = "cli",
        before: Any = None,
        after: Any = None,
    ) -> int:
        before_json = json.dumps(before, default=str) if before is not None else None
        after_json = json.dumps(after, default=str) if after is not None else None
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO config_revisions
                    (workspace_id, entity_type, entity_id, action, actor, before_json, after_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (workspace_id, entity_type, entity_id, action, actor, before_json, after_json, _utc_now()),
            )
            return cur.lastrowid or 0

    def list_revisions(
        self,
        workspace_id: str,
        *,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT id, workspace_id, entity_type, entity_id, action, actor, before_json, after_json, created_at "
            "FROM config_revisions WHERE workspace_id = ?"
        )
        params: list[Any] = [workspace_id]
        if entity_type:
            query += " AND entity_type = ?"
            params.append(entity_type)
        if entity_id:
            query += " AND entity_id = ?"
            params.append(entity_id)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.transaction() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def record_audit(
        self,
        command: str,
        *,
        workspace_id: str = "default",
        target: Optional[str] = None,
        status: str = "success",
        duration_ms: int = 0,
        message: str = "",
        timestamp: Optional[str] = None,
    ) -> int:
        ts = timestamp or _utc_now()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_log (workspace_id, timestamp, command, target, status, duration_ms, message)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (workspace_id, ts, command, target, status, duration_ms, message),
            )
            return cur.lastrowid or 0

    def list_audit(
        self,
        *,
        workspace_id: str = "default",
        command: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT id, workspace_id, timestamp, command, target, status, duration_ms, message "
            "FROM audit_log WHERE workspace_id = ?"
        )
        params: list[Any] = [workspace_id]
        if command:
            query += " AND command = ?"
            params.append(command)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self.transaction() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]
