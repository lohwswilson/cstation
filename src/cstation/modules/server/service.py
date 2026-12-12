"""Pure domain service layer for the canonical Server module."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import yaml

from cstation.core.db import CoreDB
from cstation.core.modules import ModuleContext
from cstation.core.vault import SecretsVault

from .models import ServerConfig
from .repository import ServerRepository

if TYPE_CHECKING:
    from cstation.core.ssh import SSHManager


class ServerService:
    """UI/CLI-agnostic server lifecycle, SSH builder, and migration service."""

    def __init__(
        self,
        db: CoreDB,
        *,
        workspace_id: str = "default",
        vault: Optional[SecretsVault] = None,
    ) -> None:
        self.db = db
        self.workspace_id = workspace_id
        self.vault = vault
        self.repo = ServerRepository(db)

    @classmethod
    def from_context(cls, ctx: ModuleContext) -> "ServerService":
        return cls(ctx.db, workspace_id=ctx.workspace_id, vault=ctx.vault)

    def list_servers(self) -> list[dict[str, Any]]:
        return self.repo.list_nodes(self.workspace_id)

    def get_server(self, name_or_id: str) -> Optional[dict[str, Any]]:
        return self.repo.get_node(self.workspace_id, name_or_id)

    def upsert_server(
        self,
        config: ServerConfig | dict[str, Any],
        *,
        facts: Optional[dict[str, Any]] = None,
        ssh_key_secret_id: Optional[str] = None,
        actor: str = "cli",
    ) -> dict[str, Any]:
        node = self.repo.upsert_node(
            self.workspace_id,
            config,
            ssh_key_secret_id=ssh_key_secret_id,
            actor=actor,
        )
        if facts is not None:
            self.repo.save_facts(self.workspace_id, node["id"], facts)
            node = self.repo.get_node(self.workspace_id, node["id"]) or node
        return node

    def remove_server(self, name_or_id: str, *, actor: str = "cli") -> bool:
        return self.repo.delete_node(self.workspace_id, name_or_id, actor=actor)

    def build_ssh(self, name_or_id: str) -> "SSHManager":
        """Build an SSHManager using either vault-encrypted PEM key or filesystem key path."""
        from cstation.core.ssh import SSHManager

        node = self.get_server(name_or_id)
        if node is None:
            raise LookupError(f"Server '{name_or_id}' not found in workspace '{self.workspace_id}'.")

        secret_id = node.get("ssh_key_secret_id")
        if secret_id and self.vault is not None:
            pem = self.vault.get_secret(self.workspace_id, "ssh_key", node["name"], secret_id)
            if pem:
                return SSHManager(
                    host=node["host"],
                    user=node["ssh_user"],
                    port=node["ssh_port"],
                    private_key_pem=pem,
                )

        key_path = node.get("ssh_key_path")
        expanded = os.path.expanduser(key_path) if key_path else None
        return SSHManager(
            host=node["host"],
            user=node["ssh_user"],
            port=node["ssh_port"],
            key_filename=expanded,
        )

    def migrate_from_legacy_vps_dir(
        self,
        legacy_vps_dir: Path,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Import legacy vps/<name>/vps.yaml and .facts.json into mod_server_nodes (read-only)."""
        root = Path(legacy_vps_dir).expanduser()
        imported = 0
        facts_imported = 0
        warnings: list[str] = []

        if not root.is_dir():
            return {"servers": 0, "facts": 0, "warnings": warnings}

        for node_dir in sorted(root.iterdir(), key=lambda p: p.name):
            if not node_dir.is_dir() or node_dir.name.startswith("."):
                continue
            vps_yaml = node_dir / "vps.yaml"
            if not vps_yaml.is_file():
                continue

            raw = yaml.safe_load(vps_yaml.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                warnings.append(f"Skipped non-mapping {vps_yaml}")
                continue
            raw.setdefault("identity", {})
            if isinstance(raw["identity"], dict):
                raw["identity"].setdefault("name", node_dir.name)

            facts_data: Optional[dict[str, Any]] = None
            facts_file = node_dir / ".facts.json"
            if facts_file.is_file():
                try:
                    parsed_facts = json.loads(facts_file.read_text(encoding="utf-8"))
                    if isinstance(parsed_facts, dict):
                        facts_data = parsed_facts
                except Exception as exc:
                    warnings.append(f"Failed to parse {facts_file}: {exc}")

            try:
                model = ServerConfig.model_validate(raw)
            except Exception as exc:
                warnings.append(f"Validation fallback to module_kv for {vps_yaml}: {exc}")
                imported += 1
                if not dry_run:
                    self.db.kv_set(self.workspace_id, "vps", f"node:{node_dir.name}", raw)
                    if facts_data is not None:
                        self.db.kv_set(self.workspace_id, "vps", f"facts:{node_dir.name}", facts_data)
                if facts_data is not None:
                    facts_imported += 1
                continue

            imported += 1
            if facts_data is not None:
                facts_imported += 1

            if not dry_run:
                node = self.repo.upsert_node(self.workspace_id, model, actor="migrate")
                if facts_data is not None:
                    cached_at = facts_data.get("_cached_at")
                    self.repo.save_facts(
                        self.workspace_id,
                        node["id"],
                        facts_data,
                        cached_at=str(cached_at) if cached_at else None,
                    )

        return {"servers": imported, "facts": facts_imported, "warnings": warnings}

    def export_yaml(self, dest_dir: Path) -> int:
        """Write deterministic vps/<name>/vps.yaml files from mod_server_nodes."""
        out = Path(dest_dir).expanduser()
        written = 0
        for node in self.repo.list_nodes(self.workspace_id):
            target = out / "vps" / node["name"] / "vps.yaml"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                yaml.safe_dump(node["spec"], sort_keys=False, default_flow_style=False, allow_unicode=True),
                encoding="utf-8",
            )
            written += 1
        return written
