"""Module discovery, topological dependency resolution, and lifecycle management."""

from __future__ import annotations

import json
import os
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Iterable, Optional, Protocol

from .db import CoreDB, get_core_data_dir
from .extensions import ExtensionRegistry
from .vault import SecretsVault

_MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ModuleError(RuntimeError):
    """Base error for module discovery and lifecycle operations."""


class ModuleNotFoundError(ModuleError):
    """Raised when a requested module ID does not exist."""


class ModuleDependencyError(ModuleError):
    """Raised on missing dependencies, dependency cycles, or reverse-dependency blocks."""


@dataclass(frozen=True)
class ModuleManifest:
    """Static metadata parsed from a module's manifest.json without importing module code."""

    id: str
    name: str
    version: str = "1.0.0"
    description: str = ""
    depends: tuple[str, ...] = ()
    default_enabled: bool = True
    entry: str = ""
    cli: dict[str, Any] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)
    tables_prefix: str = ""
    permissions: tuple[str, ...] = ()
    source: str = "builtin"
    root_dir: Optional[Path] = None

    @classmethod
    def from_file(cls, manifest_path: Path, *, source: str) -> "ModuleManifest":
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        mod_id = str(data.get("id") or "").strip()
        if not mod_id or not _MODULE_ID_RE.match(mod_id):
            raise ModuleError(f"Invalid module id '{mod_id}' in {manifest_path}")
        return cls(
            id=mod_id,
            name=str(data.get("name") or mod_id),
            version=str(data.get("version") or "1.0.0"),
            description=str(data.get("description") or ""),
            depends=tuple(str(d) for d in (data.get("depends") or [])),
            default_enabled=bool(data.get("default_enabled", True)),
            entry=str(data.get("entry") or ""),
            cli=dict(data.get("cli") or {}),
            ui=dict(data.get("ui") or {}),
            tables_prefix=str(data.get("tables_prefix") or f"mod_{mod_id}_"),
            permissions=tuple(str(p) for p in (data.get("permissions") or [])),
            source=source,
            root_dir=manifest_path.parent,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "depends": list(self.depends),
            "default_enabled": self.default_enabled,
            "entry": self.entry,
            "cli": self.cli,
            "ui": self.ui,
            "tables_prefix": self.tables_prefix,
            "permissions": list(self.permissions),
            "source": self.source,
            "root_dir": str(self.root_dir) if self.root_dir else None,
        }


@dataclass
class ModuleContext:
    """Runtime capability context passed to activated modules."""

    db: CoreDB
    vault: Optional[SecretsVault]
    workspace_id: str
    extensions: ExtensionRegistry
    jobs: Optional[Any] = None


class CStationModule(Protocol):
    """Contract implemented by official and external CStation modules."""

    manifest: ModuleManifest

    def get_migrations_dir(self) -> Optional[Path]: ...

    def get_cli_app(self) -> Any: ...

    def get_api_router(self) -> Any: ...

    def get_mcp_tools(self) -> list[dict[str, Any]]: ...

    def register_extensions(self, registry: ExtensionRegistry) -> None: ...


def default_builtin_modules_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "modules"


def default_external_modules_dir() -> Path:
    env_dir = os.environ.get("CSTATION_MODULES_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return get_core_data_dir() / "modules"


class ModuleRegistry:
    """Discovers modules from manifests, resolves dependencies, and tracks workspace state."""

    def __init__(
        self,
        db: Optional[CoreDB] = None,
        *,
        builtin_dir: Optional[Path] = None,
        external_dir: Optional[Path] = None,
        include_entry_points: bool = True,
    ) -> None:
        self.db = db
        self.builtin_dir = builtin_dir if builtin_dir is not None else default_builtin_modules_dir()
        self.external_dir = external_dir if external_dir is not None else default_external_modules_dir()
        self.include_entry_points = include_entry_points
        self._manifests: Optional[dict[str, ModuleManifest]] = None

    def discover(self, *, refresh: bool = False) -> dict[str, ModuleManifest]:
        """Parse manifest.json files without importing module Python code."""
        if self._manifests is not None and not refresh:
            return dict(self._manifests)

        found: dict[str, ModuleManifest] = {}

        def _scan_dir(root: Path, source: str) -> None:
            if not root.is_dir():
                return
            for entry in sorted(root.iterdir(), key=lambda p: p.name):
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                manifest_file = entry / "manifest.json"
                if manifest_file.is_file():
                    manifest = ModuleManifest.from_file(manifest_file, source=source)
                    found[manifest.id] = manifest

        _scan_dir(self.builtin_dir, "builtin")
        _scan_dir(self.external_dir, "local")

        if self.include_entry_points:
            for ep in entry_points(group="cstation.modules"):
                try:
                    mod_name = ep.module.split(".")[0]
                    spec_path = Path(ep.load.__self__ if hasattr(ep, "__self__") else "")  # fallback safe check
                    _ = (mod_name, spec_path)
                except Exception:
                    pass
                # Avoid importing entry_point target during discovery; inspect package dir if available
                try:
                    import importlib.util

                    pkg_spec = importlib.util.find_spec(ep.module.rsplit(".", 1)[0])
                    if pkg_spec and pkg_spec.submodule_search_locations:
                        for loc in pkg_spec.submodule_search_locations:
                            mf = Path(loc) / "manifest.json"
                            if mf.is_file():
                                manifest = ModuleManifest.from_file(mf, source="entrypoint")
                                found.setdefault(manifest.id, manifest)
                                break
                except Exception:
                    continue

        self._manifests = found
        return dict(found)

    def get_manifest(self, module_id: str) -> ModuleManifest:
        manifests = self.discover()
        if module_id not in manifests:
            raise ModuleNotFoundError(f"Module '{module_id}' not found.")
        return manifests[module_id]

    def resolve_load_order(self, module_ids: Iterable[str]) -> list[str]:
        """Return transitive dependency closure in topological load order (dependencies first)."""
        manifests = self.discover()
        closure: set[str] = set()
        stack = list(module_ids)
        while stack:
            mid = stack.pop()
            if mid not in manifests:
                raise ModuleNotFoundError(f"Unknown module '{mid}'.")
            if mid in closure:
                continue
            closure.add(mid)
            for dep in manifests[mid].depends:
                if dep not in manifests:
                    raise ModuleDependencyError(
                        f"Module '{mid}' depends on missing module '{dep}'."
                    )
                stack.append(dep)

        in_degree: dict[str, int] = {mid: 0 for mid in closure}
        dependents: dict[str, list[str]] = {mid: [] for mid in closure}
        for mid in closure:
            for dep in manifests[mid].depends:
                if dep in closure:
                    in_degree[mid] += 1
                    dependents[dep].append(mid)

        queue: deque[str] = deque(sorted(mid for mid, deg in in_degree.items() if deg == 0))
        order: list[str] = []
        while queue:
            curr = queue.popleft()
            order.append(curr)
            for nxt in sorted(dependents[curr]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(order) != len(closure):
            cyclic = sorted(closure - set(order))
            raise ModuleDependencyError(f"Circular module dependency detected involving: {', '.join(cyclic)}")

        return order

    def _require_db(self) -> CoreDB:
        if self.db is None:
            raise ModuleError("ModuleRegistry requires a CoreDB instance for workspace state operations.")
        return self.db

    def ensure_workspace_defaults(self, workspace_id: str = "default") -> None:
        db = self._require_db()
        manifests = self.discover()
        now = datetime.now(timezone.utc).isoformat()
        with db.transaction() as conn:
            for mid, manifest in manifests.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO installed_modules
                        (workspace_id, module_id, enabled, version, installed_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (workspace_id, mid, 1 if manifest.default_enabled else 0, manifest.version, now, now),
                )

    def _enabled_map(self, workspace_id: str) -> dict[str, bool]:
        db = self._require_db()
        self.ensure_workspace_defaults(workspace_id)
        with db.transaction() as conn:
            rows = conn.execute(
                "SELECT module_id, enabled FROM installed_modules WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchall()
        return {r["module_id"]: bool(r["enabled"]) for r in rows}

    def list_modules(self, workspace_id: str = "default") -> list[dict[str, Any]]:
        manifests = self.discover()
        enabled_map = self._enabled_map(workspace_id) if self.db is not None else {
            mid: m.default_enabled for mid, m in manifests.items()
        }

        items: list[dict[str, Any]] = []
        for mid in sorted(manifests):
            m = manifests[mid]
            active_dependents = sorted(
                other_id
                for other_id, other in manifests.items()
                if mid in other.depends and enabled_map.get(other_id, False)
            )
            items.append(
                {
                    **m.to_dict(),
                    "enabled": enabled_map.get(mid, m.default_enabled),
                    "active_dependents": active_dependents,
                }
            )
        return items

    def enable_module(
        self,
        workspace_id: str,
        module_id: str,
        *,
        auto_enable_deps: bool = True,
    ) -> list[str]:
        """Enable module (and its dependencies in topological order) for a workspace."""
        db = self._require_db()
        manifests = self.discover()
        if module_id not in manifests:
            raise ModuleNotFoundError(f"Module '{module_id}' not found.")

        self.ensure_workspace_defaults(workspace_id)
        enabled_map = self._enabled_map(workspace_id)
        load_order = self.resolve_load_order([module_id])

        if not auto_enable_deps:
            disabled_deps = [dep for dep in load_order if dep != module_id and not enabled_map.get(dep, False)]
            if disabled_deps:
                raise ModuleDependencyError(
                    f"Cannot enable '{module_id}': required dependencies are disabled: {', '.join(disabled_deps)}"
                )

        now = datetime.now(timezone.utc).isoformat()
        newly_enabled: list[str] = []
        for mid in load_order:
            manifest = manifests[mid]
            if manifest.root_dir:
                db.apply_module_migrations(mid, manifest.root_dir / "migrations")
            if not enabled_map.get(mid, False):
                newly_enabled.append(mid)
            with db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO installed_modules (workspace_id, module_id, enabled, version, installed_at, updated_at)
                    VALUES (?, ?, 1, ?, ?, ?)
                    ON CONFLICT(workspace_id, module_id)
                    DO UPDATE SET enabled = 1, version = excluded.version, updated_at = excluded.updated_at
                    """,
                    (workspace_id, mid, manifest.version, now, now),
                )

        db.record_audit(
            "module enable",
            workspace_id=workspace_id,
            target=module_id,
            status="success",
            message=f"Enabled: {', '.join(newly_enabled) or module_id}",
        )
        return newly_enabled

    def disable_module(self, workspace_id: str, module_id: str) -> None:
        """Disable a module if no currently enabled module depends on it."""
        db = self._require_db()
        manifests = self.discover()
        if module_id not in manifests:
            raise ModuleNotFoundError(f"Module '{module_id}' not found.")

        enabled_map = self._enabled_map(workspace_id)
        blocking = sorted(
            other_id
            for other_id, other in manifests.items()
            if other_id != module_id and enabled_map.get(other_id, False) and module_id in other.depends
        )
        if blocking:
            raise ModuleDependencyError(
                f"Cannot disable '{module_id}': required by active module(s): {', '.join(blocking)}"
            )

        now = datetime.now(timezone.utc).isoformat()
        with db.transaction() as conn:
            conn.execute(
                "UPDATE installed_modules SET enabled = 0, updated_at = ? WHERE workspace_id = ? AND module_id = ?",
                (now, workspace_id, module_id),
            )

        db.record_audit(
            "module disable",
            workspace_id=workspace_id,
            target=module_id,
            status="success",
            message=f"Disabled module {module_id} (data retained)",
        )

    def scaffold_module(
        self,
        dest_root: Path,
        module_id: str,
        *,
        name: Optional[str] = None,
        depends: Optional[list[str]] = None,
    ) -> Path:
        """Scaffold a new external module directory compliant with ADR-0002."""
        if not _MODULE_ID_RE.match(module_id):
            raise ModuleError(
                f"Invalid module id '{module_id}': must match ^[a-z][a-z0-9_]*$."
            )
        mod_dir = dest_root / module_id
        if mod_dir.exists():
            raise ModuleError(f"Target directory already exists: {mod_dir}")

        display_name = name or f"{module_id.replace('_', ' ').title()} Module"
        deps = list(depends or [])
        class_name = "".join(part.capitalize() for part in module_id.split("_")) + "Module"

        (mod_dir / "migrations").mkdir(parents=True, exist_ok=True)

        manifest = {
            "id": module_id,
            "name": display_name,
            "version": "0.1.0",
            "description": f"Custom CStation module for {display_name}",
            "depends": deps,
            "default_enabled": True,
            "entry": f"{module_id}.module:{class_name}",
            "cli": {
                "command": module_id.replace("_", "-"),
                "aliases": [],
                "panel": "Extensions",
                "help": f"Manage {display_name}",
            },
            "ui": {
                "sidebar": {"section": "Extensions", "label": display_name, "icon": "puzzle"},
                "slots": ["command_palette"],
            },
            "tables_prefix": f"mod_{module_id}_",
            "permissions": [],
        }
        (mod_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        (mod_dir / "migrations" / "001_init.sql").write_text(
            f"-- Module-owned SQLite tables for {module_id}\n"
            f"CREATE TABLE IF NOT EXISTS mod_{module_id}_items (\n"
            "    id           TEXT PRIMARY KEY,\n"
            "    workspace_id TEXT NOT NULL,\n"
            "    name         TEXT NOT NULL,\n"
            "    spec_json    TEXT NOT NULL DEFAULT '{}',\n"
            "    updated_at   TEXT NOT NULL\n"
            ");\n",
            encoding="utf-8",
        )

        (mod_dir / "cli.py").write_text(
            "from __future__ import annotations\n\n"
            "import typer\n\n"
            f'app = typer.Typer(name="{module_id.replace("_", "-")}", help="Manage {display_name}")\n\n'
            '@app.command("status")\n'
            "def status() -> None:\n"
            f'    typer.echo("{display_name} active")\n',
            encoding="utf-8",
        )

        (mod_dir / "module.py").write_text(
            "from __future__ import annotations\n\n"
            "from pathlib import Path\n"
            "from .cli import app as cli_app\n\n"
            f"class {class_name}:\n"
            "    def __init__(self, manifest):\n"
            "        self.manifest = manifest\n\n"
            "    def get_migrations_dir(self) -> Path:\n"
            '        return Path(__file__).parent / "migrations"\n\n'
            "    def get_cli_app(self):\n"
            "        return cli_app\n\n"
            "    def get_api_router(self):\n"
            "        return None\n\n"
            "    def get_mcp_tools(self) -> list:\n"
            "        return []\n\n"
            "    def register_extensions(self, registry) -> None:\n"
            "        return None\n",
            encoding="utf-8",
        )

        (mod_dir / "README.md").write_text(
            f"# {display_name}\n\n"
            f"Scaffolded CStation module (`{module_id}`).\n",
            encoding="utf-8",
        )

        # Invalidate cache so immediate discover() finds the new module if dest_root is watched
        self._manifests = None
        return mod_dir
