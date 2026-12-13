from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Optional

import typer
import yaml
from rich.console import Console
from rich.table import Table

from cstation.ssh import SSHManager
from cstation.config import CSTATION_VPS_DIR, get_vps_secrets
from cstation.models import VPSConfig, ContainerConfig
from cstation.modules.container.models import extract_runtime
from cstation.modules.container.runtimes import get_builtin_runtime
from cstation.output import OutputFormat, print_formatted
from cstation.completions import complete_vps_name, complete_container_name
from cstation.commands.vps.main import _resolve_vps_dir, _load_vps_config, _ssh_from_config
from .services.registry import get_service, available_services
from .services.image_service import ImageService
from .services import TraefikService, PortainerService  # noqa: F401 — auto-register

console = Console()


class _CStationYamlDumper(yaml.SafeDumper):
    pass


def _yaml_represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.nodes.ScalarNode:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_CStationYamlDumper.add_representer(str, _yaml_represent_str)


docker_app = typer.Typer(
    name="docker",
    help="Docker container service management",
    invoke_without_command=True,
)


def _discover_fragments(vps_dir: Path) -> list[Path]:
    return sorted(p for p in vps_dir.glob("*.yaml") if p.name != "vps.yaml")


def _load_fragments(vps_dir: Path, container_filter: Optional[str] = None) -> list[tuple[str, ContainerConfig, str]]:
    from pydantic import ValidationError

    fragments = []
    for frag_path in _discover_fragments(vps_dir):
        with frag_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict):
            continue
        kind = data.get("kind", "")
        if kind not in ("Container", "Stack"):
            continue

        try:
            config = ContainerConfig(**data)
            name = config.name
            if container_filter and name != container_filter:
                continue

            status = "enabled" if config.enabled else "disabled"
            fragments.append((name, config, status))
        except ValidationError as e:
            console.print(f"[red]✗[/red] Schema validation failed for {frag_path}:")
            for error in e.errors():
                loc = ".".join(str(l) for l in error["loc"])
                msg = error["msg"]
                console.print(f"  - [bold]{loc}[/bold]: {msg}")
            # Skip invalid fragments instead of crashing
            continue

    return fragments


def _try_get_container_service():
    """Return a ContainerService if CoreDB is configured or initialized, else None (never creates cstation.db)."""
    from cstation.core.db import get_core_db_path

    if not os.environ.get("CSTATION_DB") and not get_core_db_path().is_file():
        return None
    try:
        from cstation.core.runtime import CoreRuntime
        from cstation.modules.container.service import ContainerService

        rt = CoreRuntime()
        rt.activate_workspace_modules(["server", "container"])
        return ContainerService.from_context(rt.module_context())
    except Exception:
        return None


def _resolve_server_context(vps: str, container_svc=None) -> tuple[Optional[Path], VPSConfig, str]:
    """Resolve a server from local YAML directory or CoreDB mod_server_nodes."""
    vps_arg = Path(vps)
    direct = vps_arg if vps_arg.is_dir() else None
    cfg_candidate = CSTATION_VPS_DIR / str(vps_arg)
    disk_dir = direct or (cfg_candidate if cfg_candidate.is_dir() else None)

    if disk_dir is not None and (disk_dir / "vps.yaml").is_file():
        vps_data = _load_vps_config(disk_dir)
        identity_name = vps_data.identity.name or disk_dir.name
        return disk_dir, vps_data, identity_name

    if container_svc is not None:
        from cstation.modules.server.repository import ServerRepository

        node = ServerRepository(container_svc.db).get_node(container_svc.workspace_id, str(vps))
        if node is not None:
            vps_data = VPSConfig.model_validate(node["spec"])
            return disk_dir, vps_data, node["name"]

    vps_dir = _resolve_vps_dir(vps_arg)
    vps_data = _load_vps_config(vps_dir)
    identity_name = vps_data.identity.name or vps_dir.name
    return vps_dir, vps_data, identity_name


def _validate_runtime_override(runtime: Optional[str]) -> Optional[str]:
    if runtime is None:
        return None
    try:
        return extract_runtime({}, override=runtime)
    except ValueError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1)


def _load_fragments_for_server(
    vps_dir: Optional[Path],
    server_name: str,
    container_filter: Optional[str] = None,
    container_svc=None,
    runtime_override: Optional[str] = None,
) -> list[tuple[str, ContainerConfig, str]]:
    """Load container fragments from YAML directory first, falling back to CoreDB mod_container_units."""
    eff_override = _validate_runtime_override(runtime_override)
    fragments: list[tuple[str, ContainerConfig, str]] = []

    if vps_dir is not None and vps_dir.is_dir():
        fragments = _load_fragments(vps_dir, container_filter)

    if not fragments and container_svc is not None:
        from pydantic import ValidationError

        units = container_svc.list_containers(server_name=server_name)
        for unit in units:
            if container_filter and container_filter not in (unit["name"], unit["fragment_name"]):
                continue
            try:
                spec = dict(unit["spec"])
                spec.setdefault("name", unit["name"])
                if unit.get("runtime"):
                    spec.setdefault("runtime", unit["runtime"])
                config = ContainerConfig.model_validate(spec)
                status = "enabled" if unit.get("enabled", True) else "disabled"
                fragments.append((config.name or unit["name"], config, status))
            except ValidationError as exc:
                console.print(f"[red]✗[/red] Schema validation failed for SQLite unit '{unit['name']}': {exc}")
                continue

    if eff_override is not None:
        for _name, config, _status in fragments:
            config.runtime = eff_override
    else:
        for _name, config, _status in fragments:
            try:
                config.runtime = extract_runtime(config)
            except ValueError as exc:
                console.print(f"[red]✗[/red] {exc}")
                raise typer.Exit(1)

    return fragments


def _required_runtimes(
    fragments: list[tuple[str, ContainerConfig, str]],
    runtime_override: Optional[str] = None,
) -> list[str]:
    eff_override = _validate_runtime_override(runtime_override)
    if eff_override is not None:
        return [eff_override]
    runtimes = {extract_runtime(cfg) for _name, cfg, status in fragments if status == "enabled"}
    return sorted(runtimes) if runtimes else ["docker"]


def _preflight_check(ssh: SSHManager, vps_data: VPSConfig, runtime: str = "docker") -> bool:
    rt = get_builtin_runtime(runtime)
    server_ref = vps_data.identity.name or "<server>"

    result = ssh.run(rt.info_check_cmd(), hide=True, sudo=True)
    status = getattr(result, "stdout", "").strip() if result else "missing"
    if status != "ok":
        if rt.name == "podman":
            console.print("[red]✗[/red] Podman is not available or not running on the server.")
        else:
            console.print("[red]✗[/red] Docker daemon is not running on the VPS.")
        console.print(f"[dim]Run 'cstation server apply {server_ref}' first.[/dim]")
        return False

    result = ssh.run(rt.compose_version_check_cmd(), hide=True, sudo=True)
    status = getattr(result, "stdout", "").strip() if result else "missing"
    if status != "ok":
        if rt.name == "podman":
            console.print("[red]✗[/red] Podman Compose is not installed on the server.")
            console.print("[dim]Install 'podman-compose' or 'podman compose' provider on the server first.[/dim]")
        else:
            console.print("[red]✗[/red] Docker Compose (v2) is not installed on the VPS.")
            console.print(
                f"[dim]Run 'cstation server apply {server_ref}' or install 'docker-compose-v2' on the server first.[/dim]"
            )
        return False

    result = ssh.run(rt.network_ls_cmd(), hide=True, sudo=True)
    networks = set()
    if result and getattr(result, "stdout", "").strip():
        networks = {line.strip() for line in result.stdout.strip().splitlines() if line.strip()}

    required_network = vps_data.docker.networks[0] if vps_data.docker.networks else "PW_NET"
    if required_network not in networks:
        rt_label = "Podman" if rt.name == "podman" else "Docker"
        loc_label = "server" if rt.name == "podman" else "VPS"
        console.print(f"[red]✗[/red] {rt_label} network {required_network} does not exist on the {loc_label}.")
        console.print(f"[dim]Run 'cstation server apply {server_ref}' first.[/dim]")
        return False
    return True


def _check_port_collisions(ssh: SSHManager, fragments: list[tuple[str, ContainerConfig, str]]) -> list[str]:
    declared_ports: dict[str, str] = {}
    for name, config, status in fragments:
        if status == "disabled":
            continue
        for port_spec in config.ports:
            parts = port_spec.split(":")
            host_port = parts[-2] if len(parts) >= 2 else parts[0]
            if host_port in declared_ports:
                return [f"Port {host_port} declared by both {declared_ports[host_port]} and {name}"]
            declared_ports[host_port] = name
    return []


def _get_service_instance(name: str, kind: str, config: ContainerConfig | dict | None = None):
    if isinstance(config, dict):
        from .services.image_service import _ensure_config

        config = _ensure_config(config)

    try:
        svc_cls = get_service(name)
        return svc_cls()
    except ValueError:
        pass

    if config and config.image:
        image_lower = config.image.lower()
        for svc_name in available_services():
            if svc_name in image_lower:
                try:
                    svc_cls = get_service(svc_name)
                    svc = svc_cls()
                    svc.name = name
                    svc.kind = kind
                    return svc
                except ValueError:
                    pass

    if config and config.odoo_conf:
        from .services.odoo import OdooService

        svc = OdooService()
    else:
        from .services.image_service import ImageService

        svc = ImageService()

    svc.name = name
    svc.kind = kind
    return svc


def _resolve_secrets(
    vps_name: str,
    fragments: list[tuple[str, ContainerConfig, str]],
    container_svc=None,
) -> list[tuple[str, ContainerConfig, str]]:
    resolved_fragments = []
    for name, config, status in fragments:
        if status == "enabled" and config.secrets:
            merged: dict[str, str] = {}
            source = ""

            legacy = get_vps_secrets(vps_name, name)
            if not legacy and getattr(config, "container_name", None):
                legacy = get_vps_secrets(vps_name, config.container_name)
            if legacy:
                merged.update(legacy)
                source = "config"

            if container_svc is not None:
                try:
                    vault_secrets = container_svc.resolve_secrets(vps_name, name, config.secrets)
                    if not vault_secrets and getattr(config, "container_name", None):
                        vault_secrets = container_svc.resolve_secrets(
                            vps_name, config.container_name, config.secrets
                        )
                    if vault_secrets:
                        merged.update(vault_secrets)
                        source = "vault"
                except Exception:
                    pass

            if merged:
                setattr(config, "_resolved_secrets", merged)
                setattr(config, "_secrets_source", source)
        resolved_fragments.append((name, config, status))
    return resolved_fragments


@docker_app.command("plan")
def docker_plan(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: Optional[str] = typer.Option(
        None,
        "--container",
        "-c",
        "--service",
        "-s",
        help="Plan a single container",
        autocompletion=complete_container_name,
    ),
    runtime: Optional[str] = typer.Option(
        None,
        "--runtime",
        "-r",
        help="Container runtime override: docker or podman",
    ),
    detailed_exitcode: bool = typer.Option(
        False,
        "--detailed-exitcode",
        help="Exit with code 2 if changes are detected (0 = no changes, 1 = error)",
    ),
) -> None:
    """Dry-run: show what would change for container services."""
    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)
    display_name = vps_dir.name if vps_dir is not None else identity_name
    loc_label = f"{vps_dir}/" if vps_dir is not None else "sqlite"

    console.print(f"\n[bold]Container Plan: {display_name}[/bold] [dim]({loc_label})[/dim]\n")

    ssh = _ssh_from_config(vps_data)

    fragments = _load_fragments_for_server(
        vps_dir, identity_name, container, container_svc, runtime_override=runtime
    )
    fragments = _resolve_secrets(identity_name, fragments, container_svc)

    for rt_name in _required_runtimes(fragments, runtime):
        if not _preflight_check(ssh, vps_data, runtime=rt_name):
            raise typer.Exit(1)

    if not fragments:
        console.print("[dim]No enabled container fragments found.[/dim]")
        raise typer.Exit(0)

    collisions = _check_port_collisions(ssh, fragments)
    if collisions:
        for c in collisions:
            console.print(f"[red]✗[/red] Port collision: {c}")
        raise typer.Exit(1)

    all_fragments = _load_fragments_for_server(
        vps_dir, identity_name, None, container_svc, runtime_override=runtime
    )
    for name, data, status in all_fragments:
        if status == "enabled" and "traefik" in name.lower():
            svc = _get_service_instance(name, data.kind, data)
            if hasattr(svc, "_resolve_and_cache_traefik_conf_dir"):
                svc._resolve_and_cache_traefik_conf_dir(data)
            break

    has_changes = False
    for name, data, status in fragments:
        if status == "disabled":
            console.print(f"[dim]{name}: disabled (skipped)[/dim]")
            continue
        kind = data.kind
        svc = _get_service_instance(name, kind, data)
        actions = svc.plan(ssh, data)
        if actions:
            has_changes = True
            console.print(f"[yellow]{name}[/yellow] (kind: {kind}):")
            for a in actions:
                console.print(f"  [yellow]⟳[/yellow] {a}")
        else:
            console.print(f"[green]✓[/green] {name}: already configured")

    if not has_changes:
        console.print("\n[green]✓ All services configured — no changes needed.[/green]")

    ImageService.reset_traefik_conf_dir()
    console.print(f"\n[dim]Run 'cstation container apply {display_name}' to deploy changes.[/dim]")
    if detailed_exitcode and has_changes:
        raise typer.Exit(2)


@docker_app.command("apply")
def docker_apply(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: Optional[str] = typer.Option(
        None,
        "--container",
        "-c",
        "--service",
        "-s",
        help="Deploy a single container",
        autocompletion=complete_container_name,
    ),
    runtime: Optional[str] = typer.Option(
        None,
        "--runtime",
        "-r",
        help="Container runtime override: docker or podman",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    prune: bool = typer.Option(False, "--prune", help="Remove undeclared running containers"),
) -> None:
    """Deploy container services declared in fragment files."""
    if prune and container:
        console.print("[red]✗[/red] --prune cannot be combined with --container/--service filter.")
        raise typer.Exit(1)

    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)
    loc_label = f"{vps_dir}/" if vps_dir is not None else "sqlite"

    console.print(f"\n[bold]Container Apply: {identity_name}[/bold] [dim]({loc_label})[/dim]\n")

    ssh = _ssh_from_config(vps_data)

    fragments = _load_fragments_for_server(
        vps_dir, identity_name, container, container_svc, runtime_override=runtime
    )
    fragments = _resolve_secrets(identity_name, fragments, container_svc)

    active_runtimes = _required_runtimes(fragments, runtime)
    for rt_name in active_runtimes:
        if not _preflight_check(ssh, vps_data, runtime=rt_name):
            raise typer.Exit(1)

    if not fragments:
        console.print("[dim]No enabled container fragments found.[/dim]")
        raise typer.Exit(0)

    collisions = _check_port_collisions(ssh, fragments)
    if collisions:
        for c in collisions:
            console.print(f"[red]✗[/red] Port collision: {c}")
        raise typer.Exit(1)

    all_fragments = _load_fragments_for_server(
        vps_dir, identity_name, None, container_svc, runtime_override=runtime
    )
    for name, data, status in all_fragments:
        if status == "enabled" and "traefik" in name.lower():
            svc = _get_service_instance(name, data.kind, data)
            if hasattr(svc, "_resolve_and_cache_traefik_conf_dir"):
                svc._resolve_and_cache_traefik_conf_dir(data)
            break

    enabled_fragments = [(n, d) for n, d, s in fragments if s == "enabled"]
    if not enabled_fragments and not prune:
        console.print("[dim]No enabled services to deploy.[/dim]")
        raise typer.Exit(0)

    if not yes and enabled_fragments:
        console.print("[yellow]⚠[/yellow] This will deploy/modify containers on the remote VPS:")
        for name, data in enabled_fragments:
            kind = data.kind
            image = data.image
            console.print(f"  {name} (kind: {kind}, image: {image})")
        confirm = typer.confirm("\nProceed?", default=False)
        if not confirm:
            console.print("[dim]Aborted.[/dim]")
            raise typer.Exit(0)
        console.print()

    for name, data in enabled_fragments:
        kind = data.kind
        svc = _get_service_instance(name, kind, data)
        svc.apply(ssh, data)
        console.print()

    ImageService.reset_traefik_conf_dir()

    if prune:
        declared_names: set[str] = set()
        for name, data, status in all_fragments:
            if status == "enabled":
                declared_names.add(name)
                if data.container_name:
                    declared_names.add(data.container_name)

        for rt_name in active_runtimes:
            rt = get_builtin_runtime(rt_name)
            ps_res = ssh.run(rt.ps_names_cmd(all=False), hide=True, sudo=True)
            ps_out = getattr(ps_res, "stdout", "").strip() if ps_res else ""
            if not ps_out:
                continue
            running_names = [line.split("\t")[0].strip() for line in ps_out.splitlines() if line.strip()]
            undeclared = [c for c in running_names if c and c not in declared_names]
            if not undeclared:
                console.print(f"[dim]No undeclared running {rt_name} containers to prune.[/dim]")
                continue

            console.print(f"[yellow]⚠[/yellow] Undeclared running {rt_name} container(s):")
            for c in undeclared:
                console.print(f"  • {c}")
            if not yes:
                if not typer.confirm("\nStop and remove these undeclared containers?", default=False):
                    console.print("[dim]Prune skipped.[/dim]")
                    continue
            for c in undeclared:
                ssh.run(rt.stop_cmd(c), sudo=True)
                rm_res = ssh.run(rt.rm_cmd(c, force=True), sudo=True)
                if rm_res is None or getattr(rm_res, "exited", 0) == 0:
                    console.print(f"  [green]✓[/green] pruned {c} ({rt_name})")
                else:
                    console.print(f"  [red]✗[/red] failed to prune {c} ({rt_name})")

    console.print(f"[green]✓[/green] Container apply complete for [bold]{identity_name}[/bold]")


@docker_app.command("upgrade")
def docker_upgrade(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: Optional[str] = typer.Option(
        None,
        "--container",
        "-c",
        "--service",
        "-s",
        help="Upgrade a single container",
        autocompletion=complete_container_name,
    ),
    runtime: Optional[str] = typer.Option(
        None,
        "--runtime",
        "-r",
        help="Container runtime override: docker or podman",
    ),
    backup: bool = typer.Option(
        True, "--backup/--no-backup", help="Snapshot image and declared backup_paths before upgrading"
    ),
    max_backup_mb: int = typer.Option(
        500, "--max-backup-mb", help="Maximum total size (MB) for cold data backups"
    ),
    keep_snapshots: int = typer.Option(
        3, "--keep-snapshots", help="Number of rollback snapshots to keep per container"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show actions without executing"),
) -> None:
    """Pull latest images and recreate declared container services."""
    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)
    loc_label = f"{vps_dir}/" if vps_dir is not None else "sqlite"
    console.print(f"\n[bold]Container Upgrade: {identity_name}[/bold] [dim]({loc_label})[/dim]\n")

    fragments = _load_fragments_for_server(
        vps_dir, identity_name, container, container_svc, runtime_override=runtime
    )
    if not fragments:
        if container:
            console.print(f"[red]✗[/red] Container '{container}' not found on '{identity_name}'")
            raise typer.Exit(1)
        console.print("[dim]No enabled container fragments found.[/dim]")
        raise typer.Exit(0)

    enabled_fragments = [(n, d) for n, d, s in fragments if s == "enabled"]
    if not enabled_fragments:
        console.print("[dim]No enabled services to upgrade.[/dim]")
        raise typer.Exit(0)

    if dry_run:
        console.print("[bold yellow]Dry-run mode — actions that would be performed:[/bold yellow]")
        for name, data in enabled_fragments:
            svc = _get_service_instance(name, data.kind, data)
            svc.upgrade(
                None,
                data,
                dry_run=True,
                backup=backup,
                max_backup_mb=max_backup_mb,
                keep_snapshots=keep_snapshots,
            )
        return

    ssh = _ssh_from_config(vps_data)
    for rt_name in _required_runtimes(fragments, runtime):
        if not _preflight_check(ssh, vps_data, runtime=rt_name):
            raise typer.Exit(1)

    if not yes:
        console.print("[yellow]⚠[/yellow] This will pull latest images and recreate containers on the remote VPS:")
        for name, data in enabled_fragments:
            console.print(f"  {name} (kind: {data.kind}, image: {data.image})")
        confirm = typer.confirm("\nProceed?", default=False)
        if not confirm:
            console.print("[dim]Aborted.[/dim]")
            raise typer.Exit(0)
        console.print()

    failed: list[str] = []
    for name, data in enabled_fragments:
        svc = _get_service_instance(name, data.kind, data)
        ok = svc.upgrade(
            ssh,
            data,
            backup=backup,
            max_backup_mb=max_backup_mb,
            keep_snapshots=keep_snapshots,
        )
        if ok is False:
            failed.append(name)
        console.print()

    if failed:
        console.print(f"[red]✗[/red] Container upgrade failed for: {', '.join(failed)}")
        raise typer.Exit(1)

    console.print(f"[green]✓[/green] Container upgrade complete for [bold]{identity_name}[/bold]")


@docker_app.command("rollback")
def docker_rollback(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: str = typer.Option(
        ...,
        "--container",
        "-c",
        "--service",
        "-s",
        help="Container service name to roll back",
        autocompletion=complete_container_name,
    ),
    runtime: Optional[str] = typer.Option(
        None,
        "--runtime",
        "-r",
        help="Container runtime override: docker or podman",
    ),
    snapshot: Optional[str] = typer.Option(
        None, "--snapshot", help="Specific snapshot timestamp to restore (defaults to latest)"
    ),
    list_snapshots: bool = typer.Option(
        False, "--list", "-l", help="List available rollback snapshots"
    ),
    output: OutputFormat = typer.Option(
        OutputFormat.TABLE, "--output", "-o", help="Output format for --list: table, json, or yaml"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show actions without executing"),
) -> None:
    """List snapshots or roll back a container to a previous upgrade snapshot."""
    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)

    fragments = _load_fragments_for_server(
        vps_dir, identity_name, container, container_svc, runtime_override=runtime
    )
    if not fragments:
        if list_snapshots and output == OutputFormat.JSON:
            import json as jsonlib

            print(jsonlib.dumps({"error": f"Container '{container}' not found on '{identity_name}'"}))
        else:
            console.print(f"[red]✗[/red] Container '{container}' not found on '{identity_name}'")
        raise typer.Exit(1)

    name, data, _status = fragments[0]
    svc = _get_service_instance(name, data.kind, data)
    ssh = _ssh_from_config(vps_data)

    if list_snapshots:
        snaps = svc.list_snapshots(ssh, data)

        def render_snapshots_table():
            table = Table(title=f"Rollback Snapshots: {container} on {identity_name}")
            table.add_column("Timestamp", style="cyan")
            table.add_column("Image")
            table.add_column("Rollback Tag")
            table.add_column("Data Backups")
            for s in snaps:
                paths = s.get("backed_up_paths") or []
                paths_desc = f"{len(paths)}: " + ", ".join(p.get("host_path", "") for p in paths) if paths else "none"
                table.add_row(
                    s.get("timestamp", ""),
                    s.get("image", ""),
                    s.get("rollback_image_tag", "") or s.get("previous_image_id", "")[:19],
                    paths_desc,
                )
            console.print(table)

        print_formatted(snaps, format_type=output, table_renderer=render_snapshots_table)
        return

    console.print(f"\n[bold]Container Rollback: {container} on {identity_name}[/bold]\n")

    if dry_run:
        console.print("[bold yellow]Dry-run mode — actions that would be performed:[/bold yellow]")
        ok = svc.rollback(ssh, data, snapshot=snapshot, dry_run=True)
        if not ok:
            raise typer.Exit(1)
        return

    for rt_name in _required_runtimes(fragments, runtime):
        if not _preflight_check(ssh, vps_data, runtime=rt_name):
            raise typer.Exit(1)

    if not yes:
        console.print(
            f"[yellow]⚠[/yellow] This will stop [bold]{container}[/bold] on [bold]{identity_name}[/bold] "
            f"and restore snapshot [bold]{snapshot or 'latest'}[/bold]."
        )
        confirm = typer.confirm("\nProceed with rollback?", default=False)
        if not confirm:
            console.print("[dim]Aborted.[/dim]")
            raise typer.Exit(0)
        console.print()

    ok = svc.rollback(ssh, data, snapshot=snapshot, dry_run=False)
    if not ok:
        raise typer.Exit(1)

    console.print(f"\n[green]✓[/green] Rollback complete for [bold]{container}[/bold] on [bold]{identity_name}[/bold]")


@docker_app.command("status")
def docker_status(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: Optional[str] = typer.Option(
        None,
        "--container",
        "-c",
        "--service",
        "-s",
        help="Show a single container",
        autocompletion=complete_container_name,
    ),
    runtime: Optional[str] = typer.Option(
        None,
        "--runtime",
        "-r",
        help="Container runtime override: docker or podman",
    ),
    output: OutputFormat = typer.Option(
        OutputFormat.TABLE,
        "--output",
        "-o",
        help="Output format: table, json, or yaml",
    ),
) -> None:
    """Show container service state on the VPS."""
    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)

    ssh = _ssh_from_config(vps_data)
    fragments = _load_fragments_for_server(
        vps_dir, identity_name, container, container_svc, runtime_override=runtime
    )

    services_data = []
    for name, data, status in fragments:
        kind = data.kind
        enabled = status
        image = data.image
        rt_name = extract_runtime(data)
        if status == "disabled":
            state_val = "disabled"
        else:
            svc = _get_service_instance(name, kind, data)
            state_res = svc.status(ssh, data)
            state_val = state_res.get("state", "unknown") if isinstance(state_res, dict) else str(state_res)
            if container_svc is not None and isinstance(state_res, dict):
                container_svc.save_status(identity_name, name, state_res)

        services_data.append(
            {
                "service": name,
                "kind": kind,
                "runtime": rt_name,
                "enabled": enabled,
                "state": state_val,
                "image": image,
            }
        )

    def render_docker_table():
        table = Table(title=f"Container Services: {identity_name}")
        table.add_column("Service", style="cyan")
        table.add_column("Kind")
        table.add_column("Runtime")
        table.add_column("Enabled")
        table.add_column("State")
        table.add_column("Image")
        for s in services_data:
            table.add_row(s["service"], s["kind"], s["runtime"], str(s["enabled"]), s["state"], s["image"] or "")
        console.print(table)

    print_formatted(services_data, format_type=output, table_renderer=render_docker_table)


def _import_single_container(
    container: str,
    vps_dir: Optional[Path],
    ssh: SSHManager,
    name: Optional[str] = None,
    force: bool = False,
    runtime: str = "docker",
    container_svc=None,
    server_name: Optional[str] = None,
) -> bool:
    import json as jsonlib

    rt = get_builtin_runtime(runtime)
    result = ssh.run(f"{rt.binary} inspect {shlex.quote(container)}", hide=True, sudo=True)
    if not result or not result.stdout.strip():
        console.print(f"[red]✗[/red] Could not find container '{container}'")
        return False

    try:
        inspect_data = jsonlib.loads(result.stdout)[0]
    except (jsonlib.JSONDecodeError, IndexError, KeyError):
        console.print(f"[red]✗[/red] Failed to parse {rt.binary} inspect output for '{container}'")
        return False

    c_name = inspect_data.get("Name", "").lstrip("/")
    short_name = name or c_name

    config = inspect_data.get("Config", {})
    host_config = inspect_data.get("HostConfig", {})

    ports = []
    port_bindings = host_config.get("PortBindings", {}) or {}
    for c_port_proto, host_bindings in port_bindings.items():
        if host_bindings:
            host_port = host_bindings[0].get("HostPort")
            c_port = c_port_proto.split("/")[0]
            ports.append(f"{host_port}:{c_port}")

    volumes = []
    mounts = inspect_data.get("Mounts", [])
    for m in mounts:
        src = m.get("Source")
        dst = m.get("Destination")
        if src and dst:
            volumes.append(f"{src}:{dst}")

    env = {}
    env_list = config.get("Env", [])
    for e in env_list:
        if "=" in e:
            k, v = e.split("=", 1)
            if k not in ("PATH", "HOME", "HOSTNAME", "PWD"):
                env[k] = v

    networks = inspect_data.get("NetworkSettings", {}).get("Networks", {})
    network = list(networks.keys())[0] if networks else "PW_NET"

    payload = {
        "apiVersion": "cstation/v1",
        "kind": "Container",
        "name": short_name,
        "runtime": rt.name,
        "enabled": True,
        "image": config.get("Image"),
        "container_name": c_name,
        "network": network,
    }
    if ports:
        payload["ports"] = ports
    if volumes:
        payload["volumes"] = volumes
    if env:
        payload["env"] = env
    if host_config.get("RestartPolicy", {}).get("Name"):
        payload["restart_policy"] = host_config["RestartPolicy"]["Name"]

    if vps_dir is not None:
        out_path = vps_dir / f"{short_name}.yaml"
        if out_path.exists() and not force:
            console.print(f"[yellow]⚠[/yellow] Fragment file already exists: {out_path.name} (use --force to overwrite)")
            return False

        with out_path.open("w", encoding="utf-8") as f:
            yaml.dump(payload, f, sort_keys=False, Dumper=_CStationYamlDumper)
        console.print(f"[green]✓[/green] Imported [bold]{c_name}[/bold] as [bold]{out_path}[/bold]")
    elif container_svc is not None and server_name:
        existing = container_svc.get_container(server_name, short_name)
        if existing is not None and not force:
            console.print(
                f"[yellow]⚠[/yellow] Container unit already exists in SQLite: {short_name} (use --force to overwrite)"
            )
            return False
        console.print(f"[green]✓[/green] Imported [bold]{c_name}[/bold] into SQLite as [bold]{short_name}[/bold]")
    else:
        console.print("[red]✗[/red] No target YAML directory or SQLite workspace available for import.")
        return False

    if container_svc is not None and server_name:
        container_svc.upsert_container(
            server_name,
            payload,
            fragment_name=short_name,
            runtime=rt.name,
            actor="cli",
        )
    return True


@docker_app.command("import")
def docker_import(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: Optional[str] = typer.Argument(
        None, help="Container name or ID to import", autocompletion=complete_container_name
    ),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Name for the generated fragment file"),
    runtime: str = typer.Option("docker", "--runtime", "-r", help="Container runtime: docker or podman"),
    force: bool = typer.Option(False, "--force", help="Overwrite existing fragment file"),
    all: bool = typer.Option(False, "--all", help="Import all running containers"),
) -> None:
    """Import a running container from the VPS as a declarative fragment."""
    eff_runtime = _validate_runtime_override(runtime) or "docker"
    rt = get_builtin_runtime(eff_runtime)
    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)
    ssh = _ssh_from_config(vps_data)

    if not container:
        result = ssh.run(rt.ps_names_cmd(all=False), hide=True, sudo=True)
        if not result or not result.stdout.strip():
            console.print("[yellow]⚠[/yellow] No running containers found on the VPS.")
            return

        if all:
            console.print("[bold]Importing all containers...[/bold]\n")
            container_names = [line.split("\t")[0] for line in result.stdout.strip().splitlines()]
            imported = []
            skipped = []
            for c in container_names:
                ok = _import_single_container(
                    c,
                    vps_dir,
                    ssh,
                    name=None,
                    force=force,
                    runtime=eff_runtime,
                    container_svc=container_svc,
                    server_name=identity_name,
                )
                if ok:
                    imported.append(c)
                else:
                    skipped.append(c)
            console.print(f"\n[green]✓[/green] Imported [bold]{len(imported)}[/bold] container(s)")
            if skipped:
                console.print(
                    f"[yellow]⚠[/yellow] Skipped [bold]{len(skipped)}[/bold] (use --force to overwrite): {', '.join(skipped)}"
                )
            return

        console.print("\n[bold]Running Containers:[/bold]")
        table = Table()
        table.add_column("Name", style="cyan")
        table.add_column("Image")
        table.add_column("ID")
        for line in result.stdout.strip().splitlines():
            table.add_row(*line.split("\t"))
        console.print(table)
        console.print("\n[dim]Run 'cstation container import <vps> <container_name>' to import one.[/dim]")
        console.print("[dim]Use --all to import all containers at once.[/dim]")
        return

    ok = _import_single_container(
        container,
        vps_dir,
        ssh,
        name=name,
        force=force,
        runtime=eff_runtime,
        container_svc=container_svc,
        server_name=identity_name,
    )
    if not ok:
        raise typer.Exit(1)
    console.print("[dim]Review the file to move any sensitive environment variables to 'secrets'.[/dim]")


@docker_app.callback()
def docker_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        rprint(ctx.get_help())
        raise typer.Exit(0)


def rprint(help_text):
    console.print(help_text)


def _remove_container_secrets(vps_name: str, container_name: str) -> bool:
    config_path = Path.home() / ".config" / "cstation" / "config.yaml"
    if not config_path.exists():
        return False
    try:
        with config_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        return False
    vps_secrets = data.get("vps", {}).get("secrets", {}).get(vps_name, {})
    if container_name not in vps_secrets:
        return False
    del vps_secrets[container_name]
    if not vps_secrets:
        data.get("vps", {}).get("secrets", {}).pop(vps_name, None)
    try:
        with config_path.open("w", encoding="utf-8") as f:
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)
        return True
    except Exception:
        return False


def _find_container_yaml(vps_dir: Path, container: str) -> Optional[Path]:
    # Exact filename match
    exact = vps_dir / f"{container}.yaml"
    if exact.exists():
        return exact
    exact_disabled = vps_dir / f"{container}.yaml.disabled"
    if exact_disabled.exists():
        return exact_disabled

    # Search by metadata name inside files
    for p in vps_dir.glob("*.yaml*"):
        if p.name == "vps.yaml":
            continue
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            c_name = raw.get("name") or raw.get("container_name") or p.stem
            if c_name == container or p.stem == container or p.stem.replace(".yaml", "") == container:
                return p
        except Exception:
            continue
    return None


@docker_app.command("rm")
@docker_app.command("remove", hidden=True)
def docker_remove(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: str = typer.Argument(..., help="Container service name to remove", autocompletion=complete_container_name),
    runtime: Optional[str] = typer.Option(
        None,
        "--runtime",
        "-r",
        help="Container runtime override: docker or podman",
    ),
    volumes: bool = typer.Option(
        False, "--volumes", "-v", help="Also remove named volumes associated with the container stack"
    ),
    purge_local: bool = typer.Option(True, "--purge-local/--keep-local", help="Delete local YAML configuration file"),
    archive_local: bool = typer.Option(False, "--archive", help="Rename local YAML to .disabled instead of deleting"),
    clean_secrets: bool = typer.Option(
        True, "--clean-secrets/--keep-secrets", help="Purge container secrets from config.yaml and SecretsVault"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show actions without executing"),
) -> None:
    """
    Stop and remove a container service on the remote VPS, and clean up local configs.
    """
    eff_override = _validate_runtime_override(runtime)
    container_svc = _try_get_container_service()
    vps_dir, vps_data, identity_name = _resolve_server_context(vps, container_svc)

    console.print(f"\n[bold]Container Remove: {container} on {identity_name}[/bold]\n")

    yaml_file = _find_container_yaml(vps_dir, container) if vps_dir is not None else None
    config_obj: Optional[ContainerConfig] = None
    kind = "generic"

    if yaml_file and yaml_file.exists():
        try:
            raw_data = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
            config_obj = ContainerConfig.model_validate(raw_data)
            kind = config_obj.kind or "generic"
        except Exception:
            pass

    if config_obj is None and container_svc is not None:
        unit = container_svc.get_container(identity_name, container)
        if unit is not None:
            try:
                config_obj = ContainerConfig.model_validate(unit["spec"])
                kind = config_obj.kind or unit.get("kind") or "generic"
            except Exception:
                pass

    if dry_run:
        console.print("[bold yellow]Dry-run mode — actions that would be performed:[/bold yellow]")
        console.print(f"  • Connect via SSH to {identity_name} ({vps_data.access.host}:{vps_data.access.port})")
        console.print(f"  • Stop and remove container service '{container}' (volumes purge: {volumes})")
        if yaml_file:
            if archive_local:
                console.print(f"  • Archive local file '{yaml_file.name}' to '{yaml_file.stem}.yaml.disabled'")
            elif purge_local:
                console.print(f"  • Delete local file '{yaml_file.name}'")
        if container_svc is not None and purge_local and not archive_local:
            console.print(f"  • Delete SQLite container unit '{container}' for '{identity_name}'")
        if clean_secrets:
            console.print(f"  • Remove secrets for '{container}' from ~/.config/cstation/config.yaml and SecretsVault")
        return

    if not yes:
        console.print(
            f"[yellow]⚠[/yellow] This will stop and remove container [bold]{container}[/bold] on remote VPS [bold]{identity_name}[/bold]."
        )
        if volumes:
            console.print("  [bold red]WARNING: Remote volumes and data will also be purged (-v)![/bold red]")
        if yaml_file and purge_local:
            if archive_local:
                console.print(f"  Local config will be archived to: [dim]{yaml_file.stem}.yaml.disabled[/dim]")
            else:
                console.print(f"  Local config will be deleted: [dim]{yaml_file}[/dim]")

        confirm = typer.confirm("\nProceed with removal?", default=False)
        if not confirm:
            console.print("[dim]Aborted.[/dim]")
            raise typer.Exit(0)
        console.print()

    # 1. Remote Teardown
    try:
        ssh = _ssh_from_config(vps_data)
        if config_obj is None:
            # Fallback ContainerConfig if yaml was already gone
            config_obj = ContainerConfig(name=container, kind=kind)
        if eff_override is not None:
            config_obj.runtime = eff_override

        svc = _get_service_instance(container, kind, config_obj)
        svc.remove(ssh, config_obj, purge=volumes)
    except Exception as e:
        console.print(f"[red]✗[/red] Remote removal encountered an error: {e}")
        if not typer.confirm("Continue with local cleanup anyway?", default=True):
            raise typer.Exit(1)

    # 2. Local YAML & SQLite Cleanup
    if yaml_file and yaml_file.exists() and purge_local:
        try:
            if archive_local:
                new_path = yaml_file.parent / f"{yaml_file.stem}.yaml.disabled"
                yaml_file.rename(new_path)
                console.print(f"  [green]✓[/green] Archived local file to {new_path.name}")
            else:
                yaml_file.unlink()
                console.print(f"  [green]✓[/green] Deleted local file {yaml_file.name}")
        except Exception as e:
            console.print(f"  [yellow]![/yellow] Could not clean up {yaml_file}: {e}")

    if container_svc is not None and purge_local and not archive_local:
        if container_svc.remove_container(identity_name, container, actor="cli"):
            console.print(f"  [green]✓[/green] Removed SQLite container unit '{container}'")

    # 3. Clean up Secrets (config.yaml + SecretsVault)
    if clean_secrets:
        if _remove_container_secrets(identity_name, container):
            console.print(f"  [green]✓[/green] Removed secrets for {container} from config.yaml")
        if container_svc is not None:
            deleted_count = container_svc.delete_secrets(identity_name, container)
            if config_obj and config_obj.container_name and config_obj.container_name != container:
                deleted_count += container_svc.delete_secrets(identity_name, config_obj.container_name)
            if deleted_count:
                console.print(f"  [green]✓[/green] Removed {deleted_count} vault secret(s) for {container}")

    console.print(f"\n[bold green]✓ Container '{container}' successfully removed from {identity_name}.[/bold green]")
