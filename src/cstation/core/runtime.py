"""CoreRuntime orchestrator tying CoreDB, SecretsVault, ModuleRegistry, Extensions, and JobRunner together."""

from __future__ import annotations

import builtins
import importlib
import inspect
import os
import sys
from pathlib import Path
from typing import Any, Optional

from .db import CoreDB, CoreDBError
from .extensions import ExtensionRegistry
from .jobs import JobRunner
from .modules import ModuleContext, ModuleError, ModuleManifest, ModuleRegistry
from .vault import SecretsVault

_ACTIVE_WORKSPACE: Optional[str] = None


def set_active_workspace(name: Optional[str]) -> None:
    """Set the process-wide active workspace override."""
    global _ACTIVE_WORKSPACE
    _ACTIVE_WORKSPACE = name.strip() if name else None


def get_active_workspace() -> Optional[str]:
    """Return active workspace override or CSTATION_WORKSPACE env var."""
    if _ACTIVE_WORKSPACE:
        return _ACTIVE_WORKSPACE
    env_ws = os.environ.get("CSTATION_WORKSPACE", "").strip()
    return env_ws or None


class CoreRuntime:
    """Runtime host coordinating CoreDB, SecretsVault, ModuleRegistry, Extensions, and JobRunner."""

    def __init__(
        self,
        *,
        db: Optional[CoreDB] = None,
        vault: Optional[SecretsVault] = None,
        registry: Optional[ModuleRegistry] = None,
        extensions: Optional[ExtensionRegistry] = None,
        jobs: Optional[JobRunner] = None,
        workspace: Optional[str] = None,
    ) -> None:
        self.db = db if db is not None else CoreDB()
        self.vault = vault if vault is not None else SecretsVault(self.db)
        self.registry = registry if registry is not None else ModuleRegistry(db=self.db)
        self.extensions = extensions if extensions is not None else ExtensionRegistry()
        self.jobs = jobs if jobs is not None else JobRunner(self.db)
        self._loaded_modules: dict[str, Any] = {}

        requested_ws = workspace or get_active_workspace()
        if requested_ws:
            ws = self.db.get_workspace(requested_ws)
            if ws is None:
                raise CoreDBError(f"Workspace '{requested_ws}' not found.")
        else:
            ws = self.db.get_default_workspace()
        self.workspace: dict[str, Any] = ws

    @property
    def workspace_id(self) -> str:
        return str(self.workspace["id"])

    def _import_entry(self, manifest: ModuleManifest) -> Any:
        if ":" not in manifest.entry:
            raise ModuleError(f"Invalid module entry '{manifest.entry}' for module '{manifest.id}'.")
        mod_path, attr_name = manifest.entry.split(":", 1)

        added_sys_path: Optional[str] = None
        if manifest.source == "local" and manifest.root_dir is not None:
            parent_dir = str(manifest.root_dir.parent)
            if parent_dir not in sys.path:
                sys.path.insert(0, parent_dir)
                added_sys_path = parent_dir

        try:
            mod = importlib.import_module(mod_path)
            cls_or_factory = getattr(mod, attr_name)
        finally:
            if added_sys_path is not None and added_sys_path in sys.path:
                sys.path.remove(added_sys_path)

        try:
            sig = inspect.signature(cls_or_factory)
            if len(sig.parameters) >= 1:
                return cls_or_factory(manifest)
            return cls_or_factory()
        except (ValueError, TypeError):
            return cls_or_factory(manifest)

    def load_module(self, module_id: str) -> Any:
        """Import and instantiate a module from its manifest entry, caching the instance."""
        if module_id in self._loaded_modules:
            return self._loaded_modules[module_id]
        manifest = self.registry.get_manifest(module_id)
        if not manifest.entry:
            raise ModuleError(f"Module '{module_id}' declares no entry point.")
        instance = self._import_entry(manifest)
        self._loaded_modules[module_id] = instance
        return instance

    def activate_workspace_modules(self, module_ids: Optional[list[str]] = None) -> list[str]:
        """Run migrations and register extensions for enabled workspace modules in topological order."""
        items = self.registry.list_modules(self.workspace_id)
        enabled_ids = [m["id"] for m in items if m["enabled"]]
        targets = module_ids if module_ids is not None else enabled_ids
        if not targets:
            return []

        load_order = self.registry.resolve_load_order(targets)
        activated: list[str] = []
        for mid in load_order:
            manifest = self.registry.get_manifest(mid)
            if manifest.root_dir:
                mig_dir = Path(manifest.root_dir) / "migrations"
                if mig_dir.is_dir():
                    self.db.apply_module_migrations(mid, mig_dir)

            if manifest.entry:
                try:
                    mod_instance = self.load_module(mid)
                except builtins.ModuleNotFoundError:
                    # Manifest exists before Python package/module class is extracted (e.g. Phase 1->2 transition)
                    mod_instance = None
                if mod_instance is not None and hasattr(mod_instance, "register_extensions"):
                    mod_instance.register_extensions(self.extensions)

            activated.append(mid)
        return activated

    def module_context(self) -> ModuleContext:
        return ModuleContext(
            db=self.db,
            vault=self.vault,
            workspace_id=self.workspace_id,
            extensions=self.extensions,
            jobs=self.jobs,
        )
