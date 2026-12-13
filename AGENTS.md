# AGENTS.md

Guidance for AI coding agents (Claude Code, Hermes, Aider, …) working in this repo. This is the single source of project conventions — do not also maintain `CLAUDE.md` or similar variants.

## Environment
- Python **3.15** (pinned via `.python-version`)
- Package manager: `uv`
- Build backend: `hatchling`
- Entry point: `cstation = "cstation.main:main"` (declared in `pyproject.toml`)

## Commands
- Run all tests: `uv run pytest -q`
- Run a single test: `uv run pytest -q tests/path/to/test_file.py::test_name`
- Run CLI: `uv run cstation <command>`
- Install (editable, with test extras): `uv pip install -e ".[test]"`

## Architecture

**Entry point** — `src/cstation/main.py` is a Typer app that lazily registers all command groups via `LAZY_COMMANDS`. Core infrastructure (`db`, `vault`, `extensions`, `modules`, `jobs`, `runtime`, `ssh`, `migrate`, `yaml_io`) lives in `src/cstation/core/`, and modular domain addons live under `src/cstation/modules/` (`server` canonical + `vps` CLI alias, `container` canonical + `docker` CLI alias, etc.), with CLI adapters in `src/cstation/commands/<group>/main.py` or `modules/<name>/cli.py`.

Current groups (registered in `main.py`):

| Group | Module | Purpose |
|-------|--------|---------|
| `server` | `modules/server/cli.py` | Server & VPS lifecycle (add / init / plan / apply / status / list / ssh / rm) (permanent alias: `vps`) |
| `container` | `modules/container/cli.py` | Declarative container deployment (Docker / Podman; permanent alias: `docker`) |
| `image` | `commands/image/main.py` | Multi-arch Docker image build & push |
| `github` | `commands/github/main.py` | GitHub SSH-key & repo helpers (list / sync / clone) |
| `dns` | `commands/dns/main.py` | DNS zone and record management |
| `cloudflare` | `commands/cloudflare/main.py` | Cloudflare DNS adapter (legacy alias for `dns`) |
| `odoo` | `commands/odoo/main.py` | Odoo workflows (backup / restore / update / sync) |
| `hindsight` | `commands/hindsight/main.py` | Hindsight memory service (backup / status) |
| `tui` | `commands/tui/main.py` | Interactive TUI dashboard & command palette (aliases: `dashboard`, `ui`) |
| `config` | `commands/config/main.py` | Configuration portability (export / import / path) |
| `state` | `commands/state/main.py` | SQLite runtime state, operational audit log & resource metrics history |
| `doctor` | `commands/doctor/main.py` | Local CLI environment, dependency, SSH key, and config health diagnostics |
| `module` | `commands/module/main.py` | Modular plugin discovery, workspace enable/disable, and scaffolding |
| `migrate` | `commands/migrate/main.py` | Non-destructive legacy YAML and `state.db` import into SQLite WAL |
| `workspace` | `commands/workspace/main.py` | Multi-workspace management inside SQLite |
| `secret` | `commands/secret/main.py` | AES-256-GCM encrypted secrets vault |

**Adding a new command group**

1. Create `src/cstation/commands/<group>/main.py` exporting a `typer.Typer` instance.
2. Register it in `src/cstation/main.py`:
   ```python
   from .commands.<group>.main import <group_app>
   app.add_typer(<group_app>)
   ```

**SSH layer** — `src/cstation/ssh.py` (`SSHManager`) wraps Fabric/Paramiko. The critical method is `run_batch()`: it bundles multiple shell commands into a single SSH round-trip using `==CS_SEP==` as a separator. All fact collection is built on top of this to minimise latency.

**Config flow** — `src/cstation/config.py`. `ConfigManager` merges YAML configs from `./etc/`, `/etc/cstation/`, and `~/.config/cstation/` — the user config (`~/.config/cstation/`) has **highest** precedence (local-first), then `/etc/cstation/`, then `./etc/` (lowest). `initialize_configuration()` is called from the main callback (quiet unless `--verbose`; load-once per process). Per the recent flatten (2026-07-07), live state lives under `~/.config/cstation/` — do not reintroduce legacy config paths (the `./config/` fallbacks were removed).

**Models** — `src/cstation/models.py`. Pydantic models for `VPSConfig`, `ContainerConfig`, `DockerImageConfig`, `DNSConfig`, `GitHubConfig`. `ContainerConfig` uses `extra = "allow"` to support service-specific fields (`odoo_conf`, `traefik`, `static_config`). Every load boundary must catch `ValidationError` and render location + message per error to the user.

**Providers** — `src/cstation/providers/`. Cloud adapters (`hetzner`, `vultr`, `netcup`) plus a `static` SSH-only provider. All implement the interface in `base.py`. The `static` provider handles any server with SSH access (no cloud API needed) and is the default for `server add` / `server init` when no provider prefix is supplied.

**Fact caching** — `src/cstation/facts.py`. `load_cached_facts()` / `save_cached_facts()` read/write `.facts.json` in each VPS config directory with a `_cached_at` timestamp. `format_facts_summary()` produces the one-line display used by `server list`. This is what makes `server list` and `server status` respond in under 100 ms.

## Key patterns
- All config paths resolve under `~/.config/cstation/` — VPS configs at `vps/<hostname>/vps.yaml`, container fragments as sibling YAML files, images at `images/<name>/image.yaml`.
- SSH commands should use `run_batch()` when multiple facts need collecting in one call. Single commands use `ssh.run()`.
- Dry-run is implemented via a `dry_run=True` parameter threaded into each `_apply_*` function — there is no separate code path.
- Pydantic `ValidationError` is caught at config-load boundaries and rendered to the user with location + message per error.

## Server & VPS Management (Local-First)
Canonical command group: `cstation server` (permanent alias: `cstation vps`). YAML source of truth: `~/.config/cstation/vps/` (or SQLite `mod_server_nodes` after `cstation migrate`).

| Command | Behaviour |
|---------|-----------|
| `server list` | Lists server / VPS instances from configured cloud providers (`hetzner`/`vultr`/`netcup`) plus `static` config-dir entries, in parallel (cached facts only via `.facts.json` for `status`). |
| `server status <host>` | Shows live Load Avg, Memory, Disk, Docker stats. `--refresh` forces live collection. |
| `server add [name]` | Add a new server interactively, via flags, offline (`--skip-facts`), or from cloud providers. |
| `server init <host>` | Legacy alias for `server add`. |
| `server plan <host>` | Dry-run of `apply` — shows what would change. |
| `server apply <host>` | Executes the 13-phase setup pipeline over SSH. |
| `server remove <host>` / `server rm` | Deletes local config directory (`~/.config/cstation/vps/<host>/`) and secrets. |

### `server apply` phase order
Phases run in this order (matches `commands/vps/main.py:_apply_*` calls in `plan`/`apply`):

1. `upgrade_all` — upgrade all installed packages (when enabled)
2. `packages` — install baseline apt/dnf/apk packages
3. `shell` — shell config (`.bashrc`, PATH, motd)
4. `terminal` — TTY / locale settings
5. `sshd` — `sshd_config` hardening
6. `firewall` — UFW / nftables rules
7. `swap` — swap file creation
8. `tuning` — sysctl + `journald` tuning
9. `fail2ban` — jail config
10. `hostname` — set system hostname
11. `docker_daemon` — `daemon.json` (log driver, etc.)
12. `docker_networks` — create declared networks
13. `docker_directories` — create declared bind-mount dirs

Each phase accepts a `dry_run: bool` and reports what it *would* do without executing when `dry_run=True`.

## Container Management (Declarative)
Canonical command group: `cstation container` (permanent alias: `cstation docker`). Supports pluggable `docker` (default) and `podman` runtimes.
- `container import <server> <container>` — scans a running container on the server and emits a local YAML fragment.
- `container apply <server>` — deploys all enabled fragments under `vps/<server>/`.
- `container status <server>` — shows the state of managed containers on the server.

## Image Management
- `image list` — enumerates available image configs in `config/images/`.
- `image build <name>` — builds a multi-arch image from `config/images/<name>/` (Dockerfile + `image.yaml`) and pushes to the configured registry.
- Auto-detects **podman** vs **docker** at runtime; for multi-arch podman builds, creates a manifest and adds per-platform images.

Images are defined by `config/images/<name>/image.yaml`. See `config/images/synercatalyst-odoo.13.0/` for a full example (Python compatibility patches, dummy deb packages, pip pinning).

## VPS YAML Schema
```yaml
apiVersion: cstation/v1
kind: VPS
identity: { name, stage, region, provider }
access:   { host, user, port, key }
facts:    { os, cpu, memory, disks, disk_usage, load_avg, docker_summary }
os:
  baseline: { packages, sshd, firewall, swap, tuning, fail2ban, hostname, journald }
docker:
  daemon:      { log_driver, log_opts, … }
  networks:    [PW_NET]
  directories: [/srv/data/…]
```

## Command Separation
- `cstation server apply` (alias: `cstation vps apply`) — OS + Docker infrastructure setup.
- `cstation container apply` (alias: `cstation docker apply`) — Container deployment (depends on `server apply` having run first).
- `cstation image build` — Build and push Docker images (depends on Docker buildx / podman + registry credentials).

## Docker Image Build — Known Compatibility Issues (Odoo 13 on Python 3.10)
Full context: `docs/specs/2026-05-03-odoo-13-docker-image.md`.

| Issue | Root Cause | Fix |
|-------|-----------|-----|
| `werkzeug.contrib` not found | Removed in werkzeug 1.0+ | Pin `werkzeug<1.0` via pip, delete system werkzeug |
| `setrlimit` TypeError (float) | Python 3.10 requires `int` | Patch `server.py`: cast args with `int()` |
| `inspect.formatargspec` removed | Python 3.12+ | Use Ubuntu 22.04 (Python 3.10) |
| `python3-vatnumber` missing | pip `vatnumber` uses `use_2to3` | Dummy deb via `equivs` |
| `reportlab.graphics.barcode` missing | Minimal system package | Install `reportlab` via pip |

## AI Agent JSON Tooling Contract
`cstation` is designed to be seamlessly invoked as a CLI tool by autonomous coding agents (Hermes, Antigravity, Claude Code, cron fleets). When writing code or invoking CLI commands from subagents:

1. **Structured Output First**:
   - Always append `--output json` to inspection/read commands (`server list`, `server status`, `container status`, `dns zones`, `dns records`, `hindsight status`, `state audit`, `state history`, `doctor`, `module list`).
   - The CLI guarantees that `--output json` outputs valid, machine-parseable JSON on stdout with zero ASCII banners, color codes, or human-oriented prefixes.
   - Example agent call:
     ```bash
     cstation server status prod-app --output json
     cstation state audit --limit 50 --output json
     ```

2. **Non-Interactive Execution**:
   - Mutating commands (`server apply`, `container apply`, `config import`) must never block on interactive confirmations in automated environments.
   - Use `--force` for non-interactive config overwrites (e.g., `cstation config import backup.tar.gz --force`).
   - Use dry-run modes (`cstation server plan <server>`, `cstation config import <file> --dry-run`) before destructive changes to inspect expected mutations.

3. **Config vs. State Separation**:
   - **Declarative Desired State (YAML)**: Config files reside in `~/.config/cstation/` (`vps/<host>/vps.yaml`, `vps/<host>/*.yaml`, `images/<name>/image.yaml`). Agents should read and edit these YAML files directly or bundle them via `cstation config export/import`.
   - **Runtime Operational State (SQLite)**: Dynamic metrics, audit trails, and execution records reside in `~/.config/cstation/state.db`. Never edit this SQLite file directly; query it using `cstation state audit` and `cstation state history`.

4. **Error Handling & Exit Codes**:
   - `0`: Success.
   - `1` or non-zero: Failure. Error descriptions are printed to stderr or formatted as JSON errors when `--output json` is supported.

