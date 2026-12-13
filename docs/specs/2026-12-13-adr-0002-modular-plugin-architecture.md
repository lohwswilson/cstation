# ADR-0002: CStation Modular Kernel & Plugin Architecture

- **Status:** Accepted (Phase 1 Implementing)
- **Date:** 2026-12-13
- **Authors:** Wilson Loh
- **Related:** [ADR-0001: Desktop App & SQLite Architecture](2026-12-13-adr-0001-desktop-sqlite-architecture.md)

## Context

CStation spans multiple infrastructure domains (`server`/`vps`, `container`/`docker`, `odoo`, `hindsight`, `dns`, `image`, `github`). To scale cleanly as both a CLI and a Desktop control plane — and allow adding new capabilities (such as `proxmox`, `tailscale`, `k3s`, `postgres`, or custom internal tools) without bloating core code — CStation needs an explicit **Core Kernel + Official Modules + External Plugin SDK** boundary.

## Decisions

| # | Area | Decision |
|---|---|---|
| **M1** | **Extensibility Tier** | **Core Kernel (`src/cstation/core/`) + Official Modules (`src/cstation/modules/<id>/`) + External Plugin SDK** discovered via `entry_points(group="cstation.modules")` or local `<data_dir>/modules/<id>/`. Official modules dogfood the exact same Module API. |
| **M2** | **Activation & Dependencies** | **Per-workspace enable/disable** (`cstation module list|info|enable|disable|scaffold`) with Odoo-style **topological `depends` resolution** and a **reverse-dependency guard** (e.g., `container` cannot be disabled while `odoo` is enabled). Disabling hides CLI/API/MCP/UI surfaces while retaining module SQLite data until explicitly purged. |
| **M3** | **Module-Owned SQLite Data** | Core owns shared tables (`workspaces`, `installed_modules`, `module_migrations`, `module_kv`, `secrets`, `config_revisions`, `jobs`, `audit_log`, `vps_metrics`). Modules own prefixed tables (`mod_<id>_*`) via numbered SQL files (`migrations/001_*.sql`) or use `module_kv`. Core rejects any module migration attempting to `ALTER` or `DROP` core tables. |
| **M4** | **Backend & UI Extension Points** | Typed backend `ExtensionRegistry` (`container_runtimes`, `container_service_adapters`, `docker_service_adapters`, `vps_cloud_providers`, `doctor_checks`, `lint_checks`, `yaml_migrators`, `ui_slots`) + slot-based Desktop UI (`sidebar`, `vps_detail_tab`, `container_actions`, `dashboard_kpi`, `command_palette`, `settings_tab`). Official modules ship rich React views; external modules support schema-driven views or `ModuleViewHost` JS bundles. |
| **M5** | **Lazy-First Discovery & Compatibility** | Every module declares a static `manifest.json`. `ModuleRegistry.discover()` parses manifests only (zero Python module imports at startup), preserving sub-200ms CLI startup. Existing `src/cstation/commands/` paths retain re-export shims during migration so existing tests stay green. |

## Official Module Dependency Graph

```mermaid
flowchart BT
    core["cstation.core (Sealed Kernel): SQLite WAL, Vault, SSH, Jobs, ModuleRegistry"]
    server["module: server (mod_server_*, alias: vps)"]
    dns["module: dns (mod_dns_*)"]
    image["module: image (mod_image_*)"]
    github["module: github (mod_github_*)"]
    container["module: container (mod_container_*, alias: docker, Docker/Podman)"]
    odoo["module: odoo (mod_odoo_*)"]
    hindsight["module: hindsight (mod_hindsight_*)"]
    ext["External Modules (entry_points / data_dir/modules)"]

    server --> core
    dns --> core
    image --> core
    github --> core
    container --> server
    odoo --> container
    odoo --> server
    hindsight --> container
    hindsight --> server
    ext -.->|"CStationModule API"| core
```

## Module Directory Anatomy

```text
src/cstation/modules/<id>/
├── manifest.json          # Static metadata parsed without importing Python
├── module.py              # CStationModule implementation
├── models.py              # Module-owned Pydantic V2 schemas
├── migrations/
│   └── 001_<id>_init.sql  # Prefixed mod_<id>_* tables & indices
├── repository.py          # Module-scoped SQLite queries
├── service.py             # Domain logic (plan/apply/status)
├── cli.py                 # Typer sub-app
├── api.py                 # FastAPI APIRouter
├── mcp.py                 # Local stdio MCP read/plan tools
└── migrator.py            # Legacy ~/.config/cstation/ YAML -> SQLite importer
```

## Static `manifest.json` Contract

```json
{
  "id": "odoo",
  "name": "Odoo Enterprise Operations",
  "version": "1.0.0",
  "description": "Odoo container adapter, delta code sync, module upgrades, and backup/restore",
  "depends": ["server", "container"],
  "default_enabled": true,
  "entry": "cstation.modules.odoo.module:OdooModule",
  "cli": {
    "command": "odoo",
    "aliases": [],
    "panel": "Applications & Services",
    "help": "Odoo database backup, restore, and source code sync"
  },
  "ui": {
    "sidebar": { "section": "Applications", "label": "Odoo", "icon": "database" },
    "slots": ["container_actions", "command_palette"]
  },
  "tables_prefix": "mod_odoo_",
  "permissions": ["ssh", "secrets:container", "jobs"]
}
```

## Trust Boundary

1. **Official modules** (`src/cstation/modules/*`) ship with CStation and run inside the core Python/React runtime.
2. **External local modules** (`<data_dir>/modules/<id>/` or Python `entry_points`) are explicitly installed by the administrator; SQLite migrations are checked to block `ALTER TABLE` / `DROP TABLE` against core tables, and UI asset paths are path-contained. Full third-party sandboxing/signing is reserved for a future marketplace phase.
