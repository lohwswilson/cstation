# CStation — Local-First DevOps CLI & IaC Orchestrator

**CStation** is a local-first DevOps CLI and Infrastructure-as-Code (IaC) orchestrator built with **Python 3.15**, **Typer**, **Pydantic V2**, **Fabric/Paramiko**, and **Textual**. It manages VPS lifecycles, declarative Docker container stacks, multi-architecture image builds, Cloudflare DNS zones, Hindsight AI memory backups, and end-to-end Odoo deployments.

---

## Core Architecture Pillars

1. **Local-First Single Source of Truth (`~/.config/cstation/`):** All VPS nodes, container fragments, DNS zones, and image build recipes are stored as version-controllable YAML files with local-first config precedence (`~/.config/cstation/` > `/etc/cstation/` > `./etc/`).
2. **Sub-100ms Telemetry (`SSHManager.run_batch()` + `.facts.json`):** Multi-command SSH probes are bundled into single round trips using the `==CS_SEP==` separator, refreshed in parallel across nodes, and cached locally in `.facts.json`.
3. **Declarative & Idempotent (`plan` → `apply`):** Pydantic V2 schemas validate configuration at every load boundary, and mutating commands support dry-run `plan` previews before `apply`.
4. **Dual-Surface UX (Humans & AI Agents):** An interactive full-screen Textual TUI dashboard (`cstation tui` / `cstation dashboard`) with a command palette pairs with structured `--output json` output and SQLite runtime audit logs (`cstation state`).

---

## Complete Capability Matrix

| Command Group | Purpose | Highlights |
|---|---|---|
| `server` (alias: `vps`) | Server & VPS lifecycle | `add` / `init`, `plan`, `apply` (13-phase pipeline), `status`, `list`, `ssh`, `rm` across Hetzner, Vultr, Netcup, and static SSH hosts |
| `container` (alias: `docker`) | Declarative container stacks | Fragment YAML deployment (`plan`, `apply`, `status`, `import`, `upgrade`, `rollback`, `rm`) with pluggable `docker`/`podman` runtime support |
| `odoo` | Enterprise Odoo workflows | Delta `rsync` code sync (`sync`), module upgrades (`update`), and automated backup/restore pipelines (`backup`, `restore`) |
| `hindsight` | Hindsight AI memory service | Service health checks (`status`) and automated backup management (`backup`) |
| `dns` | Declarative DNS management | Cloudflare zone inspection (`zones`), diff previews (`plan`), and record reconciliation (`apply`) (legacy alias: `cloudflare`) |
| `image` | Multi-arch Docker image builds | Registry build & push (`list`, `build`) with automatic `docker` / `podman` detection |
| `github` | GitHub repository & SSH helpers | Repository listing, selective blobless clones, fork syncing, and SSH key setup (`repo list`, `repo clone`, `repo sync`, `ssh`) |
| `tui` / `dashboard` | Interactive terminal UI | Full-screen Textual dashboard with live VPS/container monitoring and fuzzy command palette (alias: `ui`) |
| `config` | Configuration portability | Resolve active paths (`path`) and export/import config bundles (`export`, `import`) with dry-run & `--force` support |
| `state` | SQLite runtime state & audit | Query operational audit logs (`audit`) and time-series resource telemetry (`history`) from `~/.config/cstation/state.db` |
| `lint` / `check` | Pre-flight schema validator | Offline configuration validation and diagnostics before applying infrastructure changes |
| `doctor` | Local environment diagnostics | Verify Python 3.15+, `ssh`/`rsync`/`git`/`docker` binaries, secret file permissions, SSH keys, and `state.db` integrity (`--output json`, `--strict`) |
| `module` | Modular plugin manager | List, inspect, enable, disable (with dependency guard), and scaffold CStation modules (`list`, `info`, `enable`, `disable`, `scaffold`) |
| `migrate` | SQLite store migration | Non-destructively import legacy `~/.config/cstation/` YAML, secrets, and `state.db` history into SQLite WAL (`--dry-run`, `--output json`) |
| `workspace` | Multi-workspace manager | Create, list, switch (`use`), and remove isolated SQLite workspaces (`list`, `create`, `use`, `rm`) |
| `secret` | Encrypted secrets vault | Store and manage AES-256-GCM encrypted credentials (`init-key`, `list`, `set`, `get`, `rm`) |
| `completion` | Shell auto-completion | Install or display shell completion scripts (`install`, `show`) for `zsh`, `bash`, and `fish` |

---

## Quick Start

```bash
# Clone and install globally in editable mode
git clone https://github.com/lohwswilson/cstation.git ~/Projects/cstation
cd ~/Projects/cstation
uv tool install --editable . --force

# Inspect available commands
cstation --help

# List managed servers / VPS nodes (cached <100ms telemetry)
cstation server list  # (alias: cstation vps list)

# Launch the interactive TUI dashboard
cstation tui
```

---

## Documentation Map

- **User Guide**
  - [Overview & Workflows](user-guide.md) — Core concepts, VPS hardening, Docker stacks, Odoo operations, TUI, and AI agent JSON contract.
  - [Configuration Guide](configuration-guide.md) — Config precedence, `~/.config/cstation/` layout, and YAML schemas.
  - [End-to-End VPS-to-Odoo Setup](guide/vps-to-odoo-setup-guide.md) — Step-by-step walkthrough from fresh VPS to production Odoo with Traefik and PostgreSQL.
- **CLI Reference**
  - [CLI Command Reference Manual](cli-reference.md) — Flags, subcommands, and examples across all command groups.
- **Design Specs**
  - [ADR-0001: Desktop App & SQLite Architecture](specs/2026-12-13-adr-0001-desktop-sqlite-architecture.md)
  - [ADR-0002: Modular Kernel & Plugin Architecture](specs/2026-12-13-adr-0002-modular-plugin-architecture.md)
  - [VPS Declarative Management](specs/2026-04-28-vps-declarative-management-design.md)
  - [Odoo Container Service](specs/2026-05-03-odoo-container-service-design.md)
  - [Odoo 13 Docker Image](specs/2026-05-03-odoo-13-docker-image.md)
