# ADR-0001: CStation Desktop App & SQLite Storage Architecture

- **Status:** Accepted (Phase 1 Implementing)
- **Date:** 2026-12-13
- **Authors:** Wilson Loh

## Context

CStation evolved as a local-first DevOps CLI storing declarative configurations and secrets across scattered YAML, `.env`, `.facts.json`, and JSON files under `~/.config/cstation/`, alongside a separate runtime `state.db` SQLite database. As fleet operations grew (multi-VPS 13-phase hardening, declarative Docker stacks, Traefik routing, Odoo sync/backup/restore, Cloudflare DNS drift, Hindsight memory backups, multi-arch image builds, and GitHub sync), three limitations emerged:

1. **Fragmented local state & plaintext secrets**: Tokens and DB passwords sit in plaintext `~/.config/cstation/config.yaml`, and cross-entity relationships (VPS ↔ Containers ↔ DNS ↔ Backups ↔ Telemetry) are implicit.
2. **Terminal-only UX ceiling**: Textual TUI works well for quick status checks, but multi-pane `plan` diffs, historical CPU/RAM/disk telemetry charts, live container logs, and multi-tab SSH terminals benefit from a native Desktop UI.
3. **Engine parity risk**: Re-implementing SSH batching, 13-phase OS pipelines, or Odoo/Traefik adapters in Rust/TypeScript would inevitably diverge from the Python CLI.

## Decisions

| # | Area | Decision | Rationale |
|---|---|---|---|
| **D1** | **Repo & Packaging** | Monorepo inside `cstation`: Tauri v2 + React 19 lives in `desktop/`; root `pyproject.toml` stays lean for PyPI CLI with optional `[server]` and `[mcp]` extras | Keeps `uv tool install cstation` lightweight while sharing one versioned repository, schema, and CI |
| **D2** | **Database & Workspaces** | Single OS-standard SQLite WAL DB (`~/Library/Application Support/CStation/cstation.db` on macOS, `~/.local/share/cstation/cstation.db` on Linux; override via `CSTATION_DB`) with multi-workspace rows (`workspaces` table) + portable snapshot export/import | Eliminates scattered files in `~/.config/cstation/`, supports multi-org/client separation, and enables safe concurrent CLI + Desktop + Agent access via WAL |
| **D3** | **Migration & External Assets** | SQLite becomes the sole runtime store after a one-time idempotent `cstation migrate` from `~/.config/cstation/`; deterministic YAML export/import stays for GitOps/backup; `images/` build contexts and SSH key paths stay as DB references (with optional encrypted SSH key blobs in DB) | Prevents YAML↔DB drift while keeping GitOps portability and avoiding storing large Docker build contexts as DB blobs |
| **D4** | **Secrets Security** | Envelope encryption (**AES-256-GCM**) in SQLite `secrets` table with AAD binding; 256-bit master key managed in **OS Keychain** (`keyring` / macOS `security`) with `CSTATION_MASTER_KEY` env fallback for headless Linux / CI / AI agents | Zero plaintext credentials on disk, safe DB backups, zero interactive passphrase friction on macOS, and seamless headless automation |
| **D5** | **Canonical Engine Boundary** | Tauri spawns a private local loopback Python server (`cstation serve` on `127.0.0.1:<ephemeral>` + per-launch random bearer token) exposing REST + WebSockets; **zero DevOps/SSH logic duplicated in Rust/JS** | Reuses 100% of battle-tested Python `SSHManager`, Pydantic models, and domain modules |
| **D6** | **Admin Feature Phasing** | Full DevOps admin parity across three Desktop milestones: **M1 Core** (Fleet/VPS, Docker, SSH Terminal, Secrets, Doctor/Lint/Audit/Metrics), **M2 Apps & Edge** (Odoo, Cloudflare DNS, Hindsight), **M3 Build & Automation** (Image Builder, GitHub Sync, Health Watchdog & Alerts) | Ships a production-usable core control plane rapidly while guaranteeing complete admin parity |
| **D7** | **Live Ops & Safety Gates** | Embedded `xterm.js` PTY SSH terminal + WebSocket streaming job console; mandatory **Plan-before-Apply** diff preview + **typed-name confirmation** for destructive actions (`rm`, `rollback`, `odoo restore`, `dns apply`, prod `vps apply`) + `config_revisions` undo history | Prevents accidental production outages while giving administrators full real-time remote visibility |

## System Architecture

```mermaid
flowchart TB
    subgraph Surfaces["Operator & Agent Surfaces"]
        Desktop["CStation Desktop (Tauri v2 + React 19 + Tailwind + xterm.js)"]
        CLI["cstation CLI (Typer, --output json, --detailed-exitcode)"]
        MCP["cstation mcp (Local stdio MCP server)"]
    end

    subgraph Loopback["Private Loopback Engine (127.0.0.1:ephemeral + Bearer Token)"]
        API["cstation serve (FastAPI + Uvicorn + WebSockets)"]
        JobMgr["Async Job Runner & PTY Manager"]
    end

    subgraph Core["Canonical Python Core (src/cstation/)"]
        Services["Modules & Domain Services"]
        Store["CoreDB (SQLite WAL Repository)"]
        Crypto["SecretsVault (AES-256-GCM Envelope)"]
        Migrate["Legacy YAML Migrator & GitOps Export/Import"]
    end

    subgraph Storage["Local Storage & OS Security"]
        DB[("cstation.db (SQLite WAL)")]
        Keychain["macOS Keychain / CSTATION_MASTER_KEY"]
        Assets["External Path Refs (/opt/cstation/images, ~/.ssh/*)"]
    end

    subgraph Remote["Managed Infrastructure"]
        VPS["Remote VPS Fleet (SSH / Docker / Odoo / Hindsight)"]
        Cloud["Cloud APIs (Cloudflare, Hetzner, Vultr, Netcup, GitHub)"]
    end

    Desktop -->|"REST + WS (Bearer Auth)"| API
    API --> JobMgr
    API --> Services
    JobMgr --> Services
    CLI --> Services
    MCP --> Services

    Services --> Store
    Services --> Crypto
    Services --> Migrate
    Store --> DB
    Crypto --> DB
    Crypto --> Keychain
    Services --> Assets

    Services -->|"SSHManager.run_batch / rsync / PTY"| VPS
    Services -->|"HTTPS API"| Cloud
```

## Core SQLite Schema & Vault Security

Core initializes `cstation.db` with `PRAGMA journal_mode = WAL`, `PRAGMA foreign_keys = ON`, `PRAGMA synchronous = NORMAL`, and `PRAGMA busy_timeout = 5000`:

- **Core tables** (`src/cstation/core/migrations/001_core_init.sql`): `schema_migrations`, `workspaces`, `installed_modules`, `module_migrations`, `module_kv`, `secrets`, `config_revisions`, `jobs`, `audit_log`, `vps_metrics`.
- **Module-owned tables**: Prefixed `mod_<module_id>_*` per [ADR-0002](2026-12-13-adr-0002-modular-plugin-architecture.md).
- **Secrets encryption (`SecretsVault`)**:
  - Cipher: `AES-256-GCM` with fresh 96-bit random nonces and AAD bound to `"{workspace_id}:{scope_type}:{scope_ref}:{key_name}"`.
  - Master key chain: `CSTATION_MASTER_KEY` env var → `keyring` library → macOS `/usr/bin/security` Keychain (`service="com.perfectwork.cstation"`, `account="master_key_v1"`).
  - Listing endpoints return metadata only (`has_value: true`); explicit reveal writes to `audit_log`.

## Complete Administrator DevOps Feature Matrix

| Admin Domain | CLI Equivalent | Desktop UI Module | Milestone | Safety Gate |
|---|---|---|---|---|
| **Workspaces & Migration** | `migrate`, `config export/import` | Workspace Switcher, Migration Wizard, YAML Backup/Restore | **M1** | Confirm on overwrite |
| **Fleet Overview & Telemetry** | `vps list --refresh`, `state history` | KPI Strip, Node Cards, CPU/RAM/Disk history charts (`vps_metrics`) | **M1** | Read-only |
| **VPS Lifecycle & 13-Phase OS** | `vps add/init/status/plan/apply/rm` | VPS Wizard, Form+YAML Editor, 13-Phase Plan Diff & Streaming Apply | **M1** | Mandatory Plan preview; typed hostname for prod `apply` & `rm` |
| **Declarative Docker Stacks** | `docker status/plan/apply/import/upgrade/rollback/rm` | Container Inventory, Live Logs Streamer, Plan Diff, 1-Click Import, Rollback Picker | **M1** | Mandatory Plan preview; typed container name for `rollback` / `rm` |
| **Interactive SSH Terminal** | `vps ssh <host>` | Multi-tab embedded `xterm.js` PTY Terminal (`WS /ws/ssh/{vps_id}`) | **M1** | Session start/end audited |
| **Secrets Vault** | `config.yaml`, `.env`, `netcup-oauth.json` | Scoped Secrets Manager, Masked Reveal, Rotation, Keychain Health | **M1** | Audited explicit reveal |
| **Diagnostics, Lint & Audit** | `doctor`, `lint`/`check`, `state audit` | Doctor Panel, Schema Linter, Audit Trail, `config_revisions` Diff & Rollback | **M1** | Typed confirm on rollback |
| **Odoo Operations Hub** | `odoo sync/update/backup/restore` | Dry-Run Sync Diff & Stream, Module Upgrade Runner, Backup/Restore Wizard | **M2** | Mandatory dry-run; typed DB name for `restore` |
| **Cloudflare DNS Control** | `dns zones/plan/apply` | Zone Roster, Inline Record Editor, Live Drift Diff, Apply | **M2** | Mandatory drift diff + typed zone name for `apply` |
| **Hindsight Memory Service** | `hindsight status/backup` | Health & Endpoints, Remote Dump List, Live `pg_dump` & Retention | **M2** | Confirm for live dump |
| **Multi-Arch Image Builder** | `image list/build` | Recipe Inspector, Platform/Tag Picker, Live Build/Push Stream | **M3** | Confirm before `--push` |
| **GitHub & OCA Repo Sync** | `github repo list/clone/sync`, `github ssh` | Repo Roster, Selective Blobless Clone, Fork Sync | **M3** | Standard confirm |
| **Health Watchdog & Alerts** | Roadmap Phase 10 | Background Probe Scheduler + Telegram/Webhook Alerts | **M3** | Configurable thresholds |
| **Legacy Ansible Runner** | `server status/ls/playbook` | Command Palette / Utility Drawer runner | **M3** | `--check` default |

## Implementation Phases

1. **Phase 1 — Core Kernel & Module Registry (`src/cstation/core/`)**: SQLite WAL store, AES-256-GCM vault, `ModuleRegistry`, `cstation module`, and non-destructive `cstation migrate`.
2. **Phase 2 — Extract Official Modules (`src/cstation/modules/`)**: Migrate `vps`, `docker`, `odoo`, `hindsight`, `dns`, `image`, `github`, and `ansible` into self-contained modules with `commands/` re-export shims.
3. **Phase 3 — Loopback Engine & Local MCP**: `cstation serve` (FastAPI + WebSockets) and `cstation mcp` (local stdio MCP).
4. **Phase 4 — Desktop M1 Core (`desktop/`)**: Tauri v2 + React 19 shell, `xterm.js` SSH terminal, Fleet/VPS/Docker/Secrets/Doctor/Audit UIs.
5. **Phase 5 — Desktop M2 & M3**: Odoo/DNS/Hindsight UIs, Image/GitHub/Watchdog UIs, external plugin SDK example, and macOS `.app` packaging.
