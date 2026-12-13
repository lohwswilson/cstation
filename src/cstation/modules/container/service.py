"""Pure domain service layer for the canonical `container` module (zero Typer/Rich imports)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import yaml

from cstation.core.db import CoreDB
from cstation.core.extensions import ExtensionRegistry
from cstation.core.modules import ModuleContext
from cstation.core.vault import SecretsVault

from .models import ContainerConfig, infer_service_type
from .repository import ContainerRepository
from .runtimes import ContainerRuntime, get_builtin_runtime


def _default_adapter_map() -> dict[str, type[Any]]:
    from cstation.commands.docker.services.image_service import ImageService
    from cstation.commands.docker.services.odoo import OdooService
    from cstation.commands.docker.services.portainer import PortainerService
    from cstation.commands.docker.services.stalwart import StalwartService
    from cstation.commands.docker.services.traefik import TraefikService

    return {
        "image": ImageService,
        "traefik": TraefikService,
        "portainer": PortainerService,
        "stalwart": StalwartService,
        "odoo": OdooService,
    }


class ContainerService:
    """UI/CLI-agnostic declarative container lifecycle, runtime, and migration service."""

    def __init__(
        self,
        db: CoreDB,
        *,
        workspace_id: str = "default",
        vault: Optional[SecretsVault] = None,
        extensions: Optional[ExtensionRegistry] = None,
    ) -> None:
        self.db = db
        self.workspace_id = workspace_id
        self.vault = vault
        self.extensions = extensions
        self.repo = ContainerRepository(db)

    @classmethod
    def from_context(cls, ctx: ModuleContext) -> "ContainerService":
        return cls(
            ctx.db,
            workspace_id=ctx.workspace_id,
            vault=ctx.vault,
            extensions=ctx.extensions,
        )

    def list_containers(
        self,
        *,
        server_name: Optional[str] = None,
        runtime: Optional[str] = None,
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        return self.repo.list_containers(
            self.workspace_id,
            server_name=server_name,
            runtime=runtime,
            enabled_only=enabled_only,
        )

    def get_container(self, server_name: str, name_or_id: str) -> Optional[dict[str, Any]]:
        return self.repo.get_container(self.workspace_id, server_name, name_or_id)

    def upsert_container(
        self,
        server_name: str,
        config: ContainerConfig | dict[str, Any],
        *,
        fragment_name: Optional[str] = None,
        runtime: Optional[str] = None,
        service_type: Optional[str] = None,
        sort_order: int = 0,
        actor: str = "cli",
    ) -> dict[str, Any]:
        return self.repo.upsert_container(
            self.workspace_id,
            server_name,
            config,
            fragment_name=fragment_name,
            runtime=runtime,
            service_type=service_type,
            sort_order=sort_order,
            actor=actor,
        )

    def remove_container(self, server_name: str, name_or_id: str, *, actor: str = "cli") -> bool:
        return self.repo.delete_container(self.workspace_id, server_name, name_or_id, actor=actor)

    def save_status(
        self,
        server_name: str,
        name_or_id: str,
        status: dict[str, Any],
        *,
        checked_at: Optional[str] = None,
    ) -> bool:
        return self.repo.save_status(
            self.workspace_id,
            server_name,
            name_or_id,
            status,
            checked_at=checked_at,
        )

    def get_runtime(self, runtime_name: Optional[str] = None) -> ContainerRuntime:
        name = str(runtime_name or "docker").strip().lower()
        if self.extensions is not None:
            registered = self.extensions.get("container_runtimes")
            if name in registered:
                factory = registered[name]
                return factory() if callable(factory) else factory
        return get_builtin_runtime(name)

    def resolve_adapter(self, spec: dict[str, Any] | ContainerConfig) -> Any:
        """Instantiate the matching service adapter (ImageService, TraefikService, OdooService, ...)."""
        svc_type = infer_service_type(spec)
        if self.extensions is not None:
            for point in ("container_service_adapters", "docker_service_adapters"):
                reg = self.extensions.get(point)
                if svc_type in reg:
                    handler = reg[svc_type]
                    cls = handler() if callable(handler) and not isinstance(handler, type) else handler
                    return cls()
        defaults = _default_adapter_map()
        cls = defaults.get(svc_type, defaults["image"])
        return cls()

    def resolve_secrets(
        self,
        server_name: str,
        container_name: str,
        secret_keys: list[str],
    ) -> dict[str, str]:
        """Resolve encrypted container secrets from SecretsVault."""
        if self.vault is None or not secret_keys:
            return {}
        ref = f"{server_name}/{container_name}"
        resolved: dict[str, str] = {}
        for key in secret_keys:
            val = self.vault.get_secret(self.workspace_id, "container", ref, key)
            if val is not None:
                resolved[key] = val
        return resolved

    def delete_secrets(self, server_name: str, container_name: str) -> int:
        """Delete all encrypted container secrets for a server/container scope from SecretsVault."""
        if self.vault is None:
            return 0
        ref = f"{server_name}/{container_name}"
        entries = self.vault.list_secrets(
            self.workspace_id,
            scope_type="container",
            scope_ref=ref,
        )
        deleted = 0
        for entry in entries:
            if self.vault.delete_secret(self.workspace_id, "container", ref, entry["key_name"]):
                deleted += 1
        return deleted

    def migrate_from_legacy_vps_dir(
        self,
        legacy_vps_dir: Path,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Import legacy vps/<server>/<fragment>.yaml files into mod_container_units (read-only)."""
        root = Path(legacy_vps_dir).expanduser()
        imported = 0
        warnings: list[str] = []

        if not root.is_dir():
            return {"containers": 0, "warnings": warnings}

        for node_dir in sorted(root.iterdir(), key=lambda p: p.name):
            if not node_dir.is_dir() or node_dir.name.startswith("."):
                continue
            frags = [
                p
                for p in sorted(node_dir.iterdir(), key=lambda p: p.name)
                if p.is_file()
                and not p.name.startswith(".")
                and p.name != "vps.yaml"
                and p.suffix in (".yaml", ".yml")
            ]
            for idx, entry in enumerate(frags):
                try:
                    frag = yaml.safe_load(entry.read_text(encoding="utf-8")) or {}
                    if not isinstance(frag, dict):
                        warnings.append(f"Skipped non-mapping {entry}")
                        continue
                    frag.setdefault("name", entry.stem)
                    model = ContainerConfig.model_validate(frag)
                except Exception as exc:
                    warnings.append(f"Validation fallback to module_kv for {entry}: {exc}")
                    imported += 1
                    if not dry_run:
                        self.db.kv_set(
                            self.workspace_id,
                            "container",
                            f"container:{node_dir.name}:{entry.stem}",
                            frag if isinstance(frag, dict) else {"raw": str(frag)},
                        )
                    continue

                imported += 1
                if not dry_run:
                    self.repo.upsert_container(
                        self.workspace_id,
                        node_dir.name,
                        model,
                        fragment_name=entry.stem,
                        sort_order=idx,
                        actor="migrate",
                    )

        return {"containers": imported, "warnings": warnings}

    def export_yaml(self, dest_dir: Path) -> int:
        """Write deterministic vps/<server>/<fragment>.yaml files from mod_container_units."""
        out = Path(dest_dir).expanduser()
        written = 0
        for unit in self.repo.list_containers(self.workspace_id):
            target = out / "vps" / unit["server_name"] / f"{unit['fragment_name']}.yaml"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                yaml.safe_dump(unit["spec"], sort_keys=False, default_flow_style=False, allow_unicode=True),
                encoding="utf-8",
            )
            written += 1
        return written
