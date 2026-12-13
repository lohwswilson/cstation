# CStation CLI Command Reference Manual 📖

`cstation` is a local-first DevOps CLI for managing VPS infrastructure, declarative Docker container stacks, DNS records, Odoo applications, Docker images, and GitHub repositories.

---

## 📑 Table of Contents

1. [Global Options](#global-options)
2. [`cstation server` - Server & VPS Lifecycle (alias: `vps`)](#1-cstation-server)
3. [`cstation container` - Declarative Container Stacks (alias: `docker`)](#2-cstation-container)
4. [`cstation odoo` - Odoo Application Workflows](#3-cstation-odoo)
5. [`cstation image` - Docker Image Build & Push](#4-cstation-image)
6. [`cstation dns` - DNS Zone & Record Management](#5-cstation-dns)
7. [`cstation github` - GitHub Repositories & SSH Keys](#6-cstation-github)
8. [`cstation check` / `cstation lint` - Pre-Flight Schema Validator](#7-cstation-check-cstation-lint)
9. [`cstation completion` - Shell Auto-Completion](#9-cstation-completion)
11. [`cstation tui` / `dashboard` - Interactive TUI & Command Palette](#11-cstation-tui-dashboard)
12. [`cstation config` - Configuration Portability & Migration](#12-cstation-config)
13. [`cstation state` - SQLite Runtime State, Audit & Metrics](#13-cstation-state)
14. [`cstation hindsight` - Hindsight AI Memory Service](#14-cstation-hindsight)
15. [`cstation doctor` - Environment & Config Diagnostics](#15-cstation-doctor)
16. [`cstation module` - Modular Capability Manager](#16-cstation-module)
17. [`cstation migrate` - Legacy YAML to SQLite Migration](#17-cstation-migrate)
18. [`cstation workspace` - Multi-Workspace Management](#18-cstation-workspace)
19. [`cstation secret` - AES-256-GCM Encrypted Secrets Vault](#19-cstation-secret)

---

## Global Options

```bash
cstation [OPTIONS] COMMAND [ARGS]...
```

- `--version`: Print CLI version and exit.
- `--verbose, -v`: Show detailed configuration loading steps and full tracebacks on errors.
- `--workspace, -w TEXT`: Active SQLite workspace name or ID (overrides `CSTATION_WORKSPACE`).
- `--help`: Show top-level help and list all registered command groups.
- `--install-completion` / `--show-completion`: Install or display shell completion scripts.

---

## 1. `cstation server`

Manage the lifecycle, security baseline, and OS-level configuration of remote servers (VPS, bare-metal, cloud). `cstation vps` is kept as a permanent backward-compatible alias for all subcommands.

### `cstation server list`
List all managed server / VPS instances with live or cached health metrics (load average, memory, disk, Docker status).

```bash
cstation server list [OPTIONS]
```
- `--refresh, -r`: Force live SSH connection and bypass `.facts.json` cache.
- `--output, -o [table|json|yaml]`: Output format (default: `table`). Use `json` for AI agents.

### `cstation server status`
Show detailed live or cached status for a specific server / VPS instance.

```bash
cstation server status <server-name-or-path> [OPTIONS]
```
- `--refresh, -r`: Fetch live metrics instead of using cached facts.
- `--output, -o [table|json|yaml]`: Output format (default: `table`). Use `json` for AI agents.

### `cstation server add`
Add a new remote server / VPS to CStation configuration. Supports interactive configuration wizards, declarative CLI flags, offline generation, and cloud provider discovery.

```bash
# Interactive configuration wizard
cstation server add

# Declarative non-interactive declaration
cstation server add prod-web-01 --host 107.155.65.47 --user root --port 22 --key ~/.ssh/id_ed25519 --stage prod

# Offline generation (no live SSH connection required)
cstation server add staging-app --host 198.51.100.5 --skip-facts

# Cloud provider discovery (Hetzner, Vultr, Netcup)
cstation server add hetzner/ANSIS:123456

# Machine-readable JSON output
cstation server add prod-web-01 --host 107.155.65.47 --skip-facts --output json
```
- `[name]`: Server identifier or cloud target (`<provider>/<account>:<id>`).
- `--host, -H TEXT`: Target hostname or IP address (defaults to name for static hosts).
- `--stage, -s [prod|staging|dev]`: Environment stage (default: `prod`).
- `--provider, -p [static|hetzner|vultr|netcup]`: Provider type (default: `static`).
- `--region, -r TEXT`: Server region code (e.g. `sin`, `fsn1`, `us-east`).
- `--user, -u TEXT`: SSH user (default: `root`).
- `--port, -P INT`: SSH port (default: `22`).
- `--key, -k PATH`: Path to private SSH key.
- `--skip-facts, --no-ssh, --offline`: Generate configuration without connecting to the remote host via SSH.
- `--force, -f`: Overwrite existing configuration if it already exists.
- `--out PATH`: Custom output YAML file path.
- `--interactive, -i`: Force interactive wizard.
- `--output, -o [text|json|yaml]`: Output format (default: `text`). Use `json` for AI agents.

### `cstation server init`
Initialize a new local server configuration by scanning a remote server via SSH (or cloud API). Legacy alias for `cstation server add`.

```bash
cstation server init <target> [OPTIONS]
```
- `<target>`: Server identifier (e.g. `sg01.synercatalyst.com` for static SSH, or `hetzner/ANSIS:123456`).
- `--port INT`: SSH port (default: 22).
- `--user TEXT`: SSH user (default: root).
- `--key PATH`: Path to private SSH key.
- `--force`: Overwrite existing local configuration directory.

### `cstation server plan`
Dry-run the 13-phase OS setup pipeline to inspect what changes will be applied.

```bash
cstation server plan <server-name-or-path> [OPTIONS]
```
- `--detailed-exitcode`: Exit with code `2` if changes are detected (`0` = no changes, `1` = error).

### `cstation server apply`
Execute the 13-phase setup pipeline over SSH to configure the remote server.

```bash
cstation server apply <server-name-or-path> [OPTIONS]
```
- `--yes, -y`: Skip confirmation prompt.
- `--phase TEXT`: Run only a specific phase (e.g. `packages`, `sshd`, `firewall`, `docker_daemon`).

### `cstation server ssh`
Open an interactive SSH shell or run a command directly on the remote server without manually specifying IP, port, or key.

```bash
# Open interactive TTY shell
cstation server ssh <server-name-or-path>

# Run a remote command
cstation server ssh <server-name-or-path> htop
```

### `cstation server remove` / `cstation server rm`
Delete a local server configuration directory (`~/.config/cstation/vps/<name>/`) and purge associated credentials from `config.yaml`.

```bash
# Interactive prompt (checks for running Docker containers first)
cstation server remove <server-name-or-path>

# Non-interactive / Scripted deletion
cstation server remove <server-name-or-path> --yes

# Offline deletion (bypass SSH container verification)
cstation server remove <server-name-or-path> --yes --skip-check

# Machine-readable JSON output
cstation server remove <server-name-or-path> --force --output json
```
- `--yes, -y` / `--force, -f`: Remove without interactive confirmation.
- `--skip-check`: Skip checking remote Docker containers before removal.
- `--output, -o [text|json|yaml]`: Output format (default: `text`). Use `json` for AI agents.

---

## 2. `cstation container`

Declarative container management across pluggable runtimes (**Docker** default, **Podman** supported) with automatic compose, `.env`, and reverse-proxy generation. `cstation docker` is kept as a permanent backward-compatible alias for all subcommands.

### `cstation container import`
Scrape running containers from a server into declarative YAML fragments and SQLite (`mod_container_units` when initialized).

```bash
cstation container import <server> [CONTAINER] [OPTIONS]
```
- `--all`: Import all running containers on the target server.
- `--name, -n TEXT`: Custom name for the generated fragment file.
- `--runtime, -r [docker|podman]`: Container runtime to inspect (`docker` default).
- `--force`: Overwrite existing fragment file or SQLite unit.

### `cstation container status`
Display running state vs declared state of all managed containers on the server (and persist status snapshots to SQLite when initialized).

```bash
cstation container status <server> [OPTIONS]
```
- `--service, -s TEXT` / `--container, -c TEXT`: Target a specific container only.
- `--runtime, -r [docker|podman]`: Override runtime for status inspection.
- `--output, -o [table|json|yaml]`: Output format (default: `table`). Use `json` for AI agents.

### `cstation container plan`
Dry-run container configurations and preview compose changes.

```bash
cstation container plan <server> [OPTIONS]
```
- `--service, -s TEXT` / `--container, -c TEXT`: Target a specific container only.
- `--runtime, -r [docker|podman]`: Override container runtime (`docker` or `podman`).
- `--detailed-exitcode`: Exit with code `2` if changes are detected (`0` = no changes, `1` = error).

### `cstation container apply`
Deploy, update, or restart declared container stacks on the remote server.

```bash
cstation container apply <server> [OPTIONS]
```
- `--service, -s TEXT` / `--container, -c TEXT`: Target a specific container only.
- `--runtime, -r [docker|podman]`: Override container runtime (`docker` or `podman`).
- `--prune`: Stop and remove undeclared running containers on the server (cannot be combined with `--service`/`--container`).
- `--yes, -y`: Skip interactive confirmation.

### `cstation container upgrade`
Pull latest images, snapshot the current image and optional `backup_paths`, and recreate declared container services.

```bash
cstation container upgrade <server> [OPTIONS]
```
- `--service, -s TEXT` / `--container, -c TEXT`: Target a specific container only.
- `--runtime, -r [docker|podman]`: Override container runtime (`docker` or `podman`).
- `--backup / --no-backup`: Snapshot current image and declared `backup_paths` before upgrading (default: enabled).
- `--max-backup-mb INT`: Maximum total size (MB) for cold data backups (default: `500`).
- `--keep-snapshots INT`: Number of rollback snapshots to retain per container (default: `3`).
- `--yes, -y`: Skip interactive confirmation.
- `--dry-run`: Preview upgrade actions without executing.

### `cstation container rollback`
List upgrade snapshots or roll back a container to a previous snapshot.

```bash
cstation container rollback <server> -c <container> [OPTIONS]
```
- `--container, -c TEXT` / `--service, -s TEXT`: Container service name to roll back (required).
- `--runtime, -r [docker|podman]`: Override container runtime (`docker` or `podman`).
- `--list, -l`: List available rollback snapshots.
- `--snapshot TEXT`: Specific snapshot timestamp to restore (defaults to latest).
- `--output, -o [table|json|yaml]`: Output format for `--list` (default: `table`).
- `--yes, -y`: Skip interactive confirmation.
- `--dry-run`: Preview rollback actions without executing.

### `cstation container rm` / `cstation container remove`
Stop and remove a container service on the remote server and clean up local YAML, SQLite units, and secrets.

```bash
cstation container rm <server> <container> [OPTIONS]
```
- `--runtime, -r [docker|podman]`: Override container runtime (`docker` or `podman`).
- `--volumes, -v`: Also remove named volumes associated with the container stack.
- `--purge-local / --keep-local`: Delete local YAML configuration and SQLite unit (default: `--purge-local`).
- `--archive`: Rename local YAML to `.yaml.disabled` instead of deleting.
- `--clean-secrets / --keep-secrets`: Purge container secrets from `config.yaml` and `SecretsVault` (default: `--clean-secrets`).
- `--yes, -y`: Skip interactive confirmation.
- `--dry-run`: Preview removal actions without executing.

---

## 3. `cstation odoo`

Enterprise Odoo codebase synchronization, auto-backup extraction, and database restoration.

### `cstation odoo update`
Run an Odoo database module upgrade or installation directly inside a remote container over SSH.

```bash
# Upgrade specific module on a database
cstation odoo update <vps> <container> -d <dbname> -m perfectwork_sg_be

# Upgrade all modules and restart container
cstation odoo update <vps> <container> -d <dbname> -m all

# Install new module without restarting
cstation odoo update <vps> <container> -d <dbname> -i my_new_module --no-restart
```

### `cstation odoo sync`
Synchronize local PerfectWork/Odoo source code and addons to a remote VPS using optimized delta rsync.

```bash
cstation odoo sync <host> <version> [OPTIONS]
```
- `<host>`: Target VPS hostname (e.g. `sg01`).
- `<version>`: Odoo/PW version (e.g. `3.0`, `5.0`, `7.0`, `18.0`).
- `--port, -p INT`: SSH port (default: 22).
- `--dry-run, -n`: Show what would be transferred without modifying remote files.
- `--verbose, -v`: Enable verbose transfer output.

#### `cstation odoo backup`
Download the latest automated backup zip from a remote Odoo container to your local machine, with optional server-side retention pruning.

```bash
cstation odoo backup <vps> <container> <dbname> [OPTIONS]
```
- `--keep, -k INT`: Number of recent backup archives to retain in the remote container (automatically deletes older archives).
- Automatically verifies internal `manifest.json` database metadata across timestamped archives.

### `cstation odoo restore`
Restore an Odoo backup zip (PostgreSQL SQL dump + filestore) to a target remote VPS. If `<backup_file.zip>` is omitted, CStation automatically scans the local directory and presents an interactive backup picker.

```bash
cstation odoo restore <vps> <container> [backup_file.zip] [OPTIONS]
```
- `[backup_file.zip]`: Local backup zip file path (optional; auto-prompts with available `.dump.zip` archives if omitted).
- `--dest-db, -d TEXT`: Target database name (defaults to database name from manifest).
- `--yes, -y`: Skip confirmation prompt.
- Includes automatic PostgreSQL `template1` collation self-healing and strict error assertions.

---

## 4. `cstation image`

Multi-architecture Docker and Podman image build and push automation.

### `cstation image list`
List all declared image build recipes in `~/.config/cstation/images/`.

```bash
cstation image list
```

### `cstation image build`
Build a multi-architecture Docker image and push it to the configured container registry.

```bash
cstation image build <image-name> [OPTIONS]
```
- `--push / --no-push`: Push to registry after successful build (default: push).
- `--platform TEXT`: Target platforms (e.g. `linux/amd64,linux/arm64`).

---

## 5. `cstation dns`

Declarative DNS zone and record management via Cloudflare API.

### `cstation dns zones`
List all active DNS zones accessible via configured Cloudflare credentials.

```bash
cstation dns zones [OPTIONS]
```
- `--output, -o [table|json|yaml]`: Output format (default: `table`). Use `json` for AI agents.

### `cstation dns plan`
Dry-run DNS record differences between local YAML definitions and Cloudflare live records.

```bash
cstation dns plan <zone-name> [OPTIONS]
```
- `--detailed-exitcode`: Exit with code `2` if DNS drift is detected (`0` = no changes, `1` = error).

### `cstation dns apply`
Synchronize declared DNS records to Cloudflare.

```bash
cstation dns apply <zone-name> [OPTIONS]
```
- `--yes, -y`: Skip confirmation prompt.

---

## 6. `cstation github`

GitHub repository management, fork synchronization, and fast selective cloning.

### `cstation github repo list`
Display the configured mapping of GitHub repositories and local target directories.

```bash
cstation github repo list
```

### `cstation github repo clone`
Perform fast, blobless (`--filter=blob:none`) clones of configured repositories in parallel.

```bash
cstation github repo clone [REPO_NAME] [OPTIONS]
```
- `[REPO_NAME]`: Optional single repository to clone.
- `--jobs, -j INT`: Number of parallel worker threads (default: 4).

### `cstation github repo sync`
Fetch upstream updates (e.g. `odoo/odoo`), merge changes, pull origin, and push to GitHub forks.

```bash
cstation github repo sync [REPO_NAME]
```

### `cstation github ssh`
Generate and install dedicated Ed25519 SSH deploy keys to target GitHub repositories.

```bash
cstation github ssh <repo-name>
```

---

## 7. `cstation check` / `cstation lint`

Offline pre-flight configuration linter, secret validator, and schema checker.

```bash
# Table format (default)
cstation check

# JSON output
cstation check -o json

# YAML output
cstation check -o yaml
```

---

## 9. `cstation completion`

Shell auto-completion configuration.

### `cstation completion install`
Auto-detects shell (`zsh`, `bash`, `fish`) and installs completion hooks into user rc files.

```bash
cstation completion install
```

### `cstation completion show [shell]`
Print raw completion script for shell evaluation.

```bash
cstation completion show zsh
```

---

## 11. `cstation tui` / `dashboard`

Interactive Terminal User Interface (TUI) dashboard with live VPS fleet health metrics, container stacks table, real-time execution logs, and a fuzzy Command Palette.

### Command Aliases
```bash
cstation tui
cstation dashboard
cstation ui
```

### Controls & Keybindings
* **`Ctrl + P`**: Open fuzzy Command Palette. Search across all VPS, Docker, Odoo, Hindsight, DNS, Config, State, and Image actions.
* **`:` (Colon)**: Open the interactive command runner bar at the bottom. Run server-aware commands (`uptime`, `free`, `df -h`, `docker ps`) or full CStation CLI commands (`vps apply`, `docker apply`, `state audit`).
* **`u`**: Instantly query live `uptime`, memory, and root disk usage on the selected VPS over SSH.
* **`s`**: Open a direct full interactive TTY SSH session on the selected VPS (temporarily suspends TUI and resumes automatically upon exit).
* **`Up` / `Down` / `j` / `k`**: Navigate between VPS nodes in the left panel.
* **`p`**: Run dry-run `docker plan` for the selected server.
* **`r`**: Refresh server fleet list and hardware telemetry.
* **`l`**: Run pre-flight configuration linter.
* **`c`**: Clear the execution logs pane.
* **`q`**: Quit the dashboard.
* **Container Row Selection**: Select or press `Enter` on any container service in the table to stream its live Docker logs (`docker logs --tail 40`).

---

## 12. `cstation config`

Export, import, inspect, and migrate CStation configuration bundles across machines.

### `cstation config path`
Display the active configuration directory and its status.

```bash
cstation config path
```

### `cstation config export`
Package `~/.config/cstation/` (VPS configs, container fragments, DNS zones, GitHub specs) into a portable `.tar.gz` archive.

```bash
# Default timestamped archive in current directory
cstation config export

# Custom output destination
cstation config export --out ~/Downloads/cstation-fleet.tar.gz

# Exclude sensitive secrets (.env, tokens) for sharing templates
cstation config export --no-secrets --out ~/Downloads/cstation-template.tar.gz
```

### `cstation config import`
Restore and validate CStation configuration from a `.tar.gz` bundle.

```bash
# Dry-run preview of files in archive
cstation config import archive.tar.gz --dry-run

# Import with confirmation
cstation config import archive.tar.gz

# Overwrite existing configuration without prompt
cstation config import archive.tar.gz --force
```
* **Rollback Safety**: Automatically creates a timestamped safety backup of existing `~/.config/cstation/` prior to extraction.
* **Validation**: Automatically runs `cstation lint` after import to verify configuration health.

---

## 13. `cstation state`

Inspect operational audit logs and historical VPS resource metrics stored in SQLite (`~/.config/cstation/state.db` in WAL mode).

### `cstation state audit`
View the operational audit trail of commands executed by users or AI agents.

```bash
# Human-readable table
cstation state audit

# Filter by command name
cstation state audit --command "docker"

# Retrieve specific limit
cstation state audit -n 50

# Machine-readable JSON output for AI agents
cstation state audit --output json
```

### `cstation state history`
View historical hardware resource snapshots (load avg, RAM, disk, container count) recorded during inspections.

```bash
# Table format
cstation state history sg05.ansis.com.sg

# Agent JSON format
cstation state history sg05.ansis.com.sg --output json
```

---

## 14. `cstation hindsight`

Operational workflows for self-hosted Hindsight vector memory services running on VPS targets.

### `cstation hindsight status`
Inspect running Hindsight container status, ports, and latest remote backup archive metadata.

```bash
# Table format
cstation hindsight status sg07.ansis.com.sg

# Agent JSON format
cstation hindsight status sg07.ansis.com.sg --output json
```

### `cstation hindsight backup`
Download remote PostgreSQL backup dump from VPS to local storage and prune older local archives.

```bash
# Download latest dump and keep 5 most recent local copies
cstation hindsight backup sg07.ansis.com.sg --dest ~/.hermes/backups/hindsight --keep 5
```

---

## 15. `cstation doctor`

Diagnose the local CLI environment, required binaries (`ssh`, `rsync`, `git`, `docker`/`podman`), `~/.config/cstation/` secret file permissions, configured SSH key paths, and `state.db` SQLite integrity.

```bash
# Human-readable diagnostic table
cstation doctor

# Machine-readable JSON report
cstation doctor --output json

# Fail with exit code 1 if any warnings are found
cstation doctor --strict
```
- `--output, -o [table|json|yaml]`: Output format (default: `table`).
- `--strict`: Exit with code `1` if any warnings (`warn`) are reported.

---

## 16. `cstation module`

Discover, enable/disable per workspace (with topological `depends` ordering and reverse-dependency guard), and scaffold external modules.

```bash
cstation module list --output json
cstation module info odoo
cstation module enable proxmox
cstation module disable github
cstation module scaffold tailscale --name "Tailscale Mesh" --depend server
```

---

## 17. `cstation migrate`

Non-destructively import legacy `~/.config/cstation/` YAML files, `.env`, `netcup-oauth.json`, `.facts.json`, and `state.db` into the SQLite WAL database.

```bash
cstation migrate --dry-run
cstation migrate --workspace default --output json
```

---

## 18. `cstation workspace`

Manage isolated infrastructure workspaces inside `cstation.db` (switch globally via `--workspace / -w` or `CSTATION_WORKSPACE`).

```bash
cstation workspace list
cstation workspace create ANSIS --description "ANSIS Production" --default
cstation workspace use default
cstation workspace rm ANSIS --yes
```

---

## 19. `cstation secret`

Manage AES-256-GCM encrypted credentials stored in SQLite (master key in OS Keychain or `CSTATION_MASTER_KEY`).

```bash
cstation secret init-key --print-only
cstation secret set api_token --scope provider --ref cloudflare
cstation secret list --output json
cstation secret get api_token --scope provider --ref cloudflare --reveal
cstation secret rm api_token --scope provider --ref cloudflare
```
