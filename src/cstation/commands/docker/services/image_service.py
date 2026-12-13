from __future__ import annotations

import base64
import json as jsonlib
import re
import shlex
from datetime import datetime, timezone
from typing import Any, Union

import yaml
from rich.console import Console

from cstation.ssh import SSHManager
from cstation.models import ContainerConfig
from cstation.modules.container.models import extract_runtime
from cstation.modules.container.runtimes import ContainerRuntime, get_builtin_runtime

from .registry import register_service
from ..compose.render import render_compose
from ..compose.env_writer import render_env, render_secrets_env

console = Console()

_COMPOSE_BASE_DIR = "/var/lib"
_BACKUP_BASE_DIR = "/var/backups/cstation"
_DEFAULT_MAX_BACKUP_MB = 500
_DEFAULT_KEEP_SNAPSHOTS = 3
_SNAP_SEPARATOR = "==CS_SNAP_SEP=="


def _ensure_config(config: Union[ContainerConfig, dict]) -> ContainerConfig:
    if isinstance(config, ContainerConfig):
        return config
    if isinstance(config, dict):
        c = config.copy()
        resolved = c.pop("_resolved_secrets", None)
        model = ContainerConfig(**c)
        if resolved is not None:
            setattr(model, "_resolved_secrets", resolved)
        return model
    return config


class ImageService:
    kind: str = "Container"
    name: str = ""
    subdirs: list[str] = []
    compose_subdir: str = ""
    _traefik_conf_dir: str | None = None

    def __post_init_subclass__(self) -> None:
        if self.name:
            register_service(self.name, self.__class__)

    @classmethod
    def set_traefik_conf_dir(cls, path: str) -> None:
        cls._traefik_conf_dir = path

    @classmethod
    def reset_traefik_conf_dir(cls) -> None:
        cls._traefik_conf_dir = None

    @staticmethod
    def _resolve_host_path(config: Union[ContainerConfig, dict], container_path: str) -> str | None:
        cfg = _ensure_config(config)
        best_host = None
        best_cont_len = 0
        for volume in cfg.volumes:
            if not isinstance(volume, str) or ":" not in volume:
                continue
            host, cont = volume.split(":", 1)
            if cont == container_path:
                return host
            if container_path.startswith(cont + "/"):
                if len(cont) > best_cont_len:
                    best_cont_len = len(cont)
                    best_host = host + container_path[len(cont) :]
        return best_host

    def _runtime(self, config: Union[ContainerConfig, dict]) -> ContainerRuntime:
        cfg = _ensure_config(config)
        return get_builtin_runtime(extract_runtime(cfg))

    @staticmethod
    def _compose_prefix_str(rt: ContainerRuntime) -> str:
        return " ".join(rt.compose_prefix)

    @property
    def service_dir(self) -> str:
        return f"{_COMPOSE_BASE_DIR}/{self.name}"

    @property
    def compose_path(self) -> str:
        d = self.compose_subdir or self.service_dir
        return f"{d}/docker-compose.yml"

    @property
    def env_path(self) -> str:
        d = self.compose_subdir or self.service_dir
        return f"{d}/.env"

    def _data_volume_path(self, config: Union[ContainerConfig, dict]) -> str | None:
        cfg = _ensure_config(config)
        for vol in cfg.volumes:
            if isinstance(vol, str) and ":/var/lib/odoo" in vol:
                return vol.split(":")[0]
        return None

    def _render_compose(self, config: Union[ContainerConfig, dict]) -> str:
        cfg = _ensure_config(config)
        network = cfg.network or "PW_NET"
        service_def: dict[str, Any] = {
            "image": cfg.image,
        }
        if cfg.container_name or True:
            service_def["container_name"] = cfg.container_name or self.name
        if cfg.restart or cfg.restart_policy:
            service_def["restart"] = cfg.restart_policy or cfg.restart
        if cfg.ports:
            service_def["ports"] = cfg.ports
        if cfg.volumes:
            service_def["volumes"] = cfg.volumes
        if cfg.env:
            if isinstance(cfg.env, dict):
                service_def["environment"] = {
                    k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in cfg.env.items()
                }
            elif isinstance(cfg.env, list):
                service_def["environment"] = cfg.env

        if getattr(cfg, "privileged", None) is not None:
            service_def["privileged"] = cfg.privileged

        if cfg.env_file:
            service_def["env_file"] = cfg.env_file
        elif cfg.secrets or cfg.env:
            service_def["env_file"] = ".env"

        if cfg.command:
            service_def["command"] = cfg.command

        if cfg.labels:
            service_def["labels"] = cfg.labels

        if getattr(cfg, "extra_hosts", None):
            service_def["extra_hosts"] = cfg.extra_hosts

        for key in ("shm_size", "mem_limit", "mem_reservation", "cpus"):
            val = getattr(cfg, key, None)
            if val is not None and val != "":
                service_def[key] = val

        if getattr(cfg, "ulimits", None):
            service_def["ulimits"] = cfg.ulimits

        service_def["networks"] = [network]
        compose = {
            "services": {self.name: service_def},
            "networks": {network: {"external": True}},
        }
        return render_compose(compose)

    def _render_env(self, config: Union[ContainerConfig, dict]) -> str | None:
        cfg = _ensure_config(config)
        env = cfg.env or {}
        resolved = getattr(cfg, "_resolved_secrets", {})
        if resolved:
            merged = {**env, **resolved}
        else:
            if cfg.secrets:
                merged = {**env, **{k: "REPLACE_ME" for k in cfg.secrets}}
            elif env:
                merged = env
            else:
                return None
        return render_env(merged)

    def _create_dirs(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> list[str]:
        cfg = _ensure_config(config)
        dirs = [self.compose_subdir or self.service_dir]
        subdirs = cfg.subdirs or self.subdirs
        for sd in subdirs:
            dirs.append(f"{self.service_dir}/{sd}")
        for d in cfg.extra_dirs:
            dirs.append(d)
        return dirs

    def _traefik_conf_path(self, config: Union[ContainerConfig, dict]) -> str:
        cfg = _ensure_config(config)
        name = cfg.container_name or self.name
        if ImageService._traefik_conf_dir:
            return f"{ImageService._traefik_conf_dir}/{name}.yml"
        return f"/var/lib/traefik/conf/{name}.yml"

    def _write_static_configs(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> list[str]:
        cfg = _ensure_config(config)
        written = []
        if cfg.traefik:
            traefik_conf_path = self._traefik_conf_path(cfg)
            content = yaml.dump(cfg.traefik, sort_keys=False, default_flow_style=False)
            encoded = base64.b64encode(content.encode()).decode()
            sudo_prefix = "" if getattr(ssh, "host", "") in ("127.0.0.1", "localhost") else "sudo "
            ssh.run(
                f"echo {encoded} | base64 -d | {sudo_prefix}tee {traefik_conf_path} > /dev/null",
            )
            console.print(f"  [green]✓[/green] wrote {traefik_conf_path}")
            written.append(traefik_conf_path)
        return written

    def _plan_static_configs(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> list[str]:
        cfg = _ensure_config(config)
        actions = []
        if cfg.traefik:
            traefik_conf_path = self._traefik_conf_path(cfg)
            desired = yaml.dump(cfg.traefik, sort_keys=False, default_flow_style=False).strip()
            result = ssh.run(f"cat {traefik_conf_path} 2>/dev/null", hide=True, sudo=True)
            current = getattr(result, "stdout", "").strip() if result else ""
            if current != desired:
                actions.append(f"would write {traefik_conf_path}")
        return actions

    def _render_secrets_env(self, config: Union[ContainerConfig, dict]) -> str | None:
        cfg = _ensure_config(config)
        resolved = getattr(cfg, "_resolved_secrets", {})
        if not resolved and not cfg.secrets:
            return None
        if resolved:
            return render_secrets_env(resolved)
        return render_secrets_env({k: "REPLACE_ME" for k in cfg.secrets})

    def _apply_compose_dir(self, cfg: ContainerConfig) -> None:
        if getattr(cfg, "compose_dir", None):
            self.compose_subdir = cfg.compose_dir

    def plan(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> list[str]:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        actions: list[str] = []
        dirs = self._create_dirs(ssh, cfg)
        for d in dirs:
            result = ssh.run(f"test -d {d} && echo exists || echo missing", hide=True)
            status = getattr(result, "stdout", "").strip() if result else "missing"
            if status != "exists":
                actions.append(f"would create directory {d}")

        desired_compose = self._render_compose(cfg)
        result = ssh.run(f"cat {self.compose_path} 2>/dev/null", hide=True, sudo=True)
        current_compose = getattr(result, "stdout", "").strip() if result else ""
        if current_compose != desired_compose.strip():
            actions.append(f"would write {self.compose_path}")

        desired_env = self._render_env(cfg)
        secrets_env = self._render_secrets_env(cfg)
        desired_env = secrets_env if secrets_env is not None else desired_env
        if desired_env is not None:
            result = ssh.run(f"cat {self.env_path} 2>/dev/null", hide=True)
            current_env = getattr(result, "stdout", "").strip() if result else ""
            if current_env != desired_env.strip():
                actions.append(f"would write {self.env_path}")

        resolved = getattr(cfg, "_resolved_secrets", {})
        if cfg.secrets and not resolved:
            result = ssh.run(f"cat {self.env_path} 2>/dev/null", hide=True)
            env_content = getattr(result, "stdout", "") if result else ""
            missing = [k for k in cfg.secrets if f"{k}=REPLACE_ME" in env_content or k not in env_content]
            if missing:
                actions.append(f"[yellow]⚠[/yellow] secrets not configured in vault or config.yaml: {', '.join(missing)}")

        static_actions = self._plan_static_configs(ssh, cfg)
        actions.extend(static_actions)

        if cfg.owner:
            actions.append(f"would chown -R {cfg.owner} {self.service_dir}")

        if cfg.chmod:
            data_path = self._data_volume_path(cfg)
            if data_path:
                actions.append(f"would chmod -R {cfg.chmod} {data_path}")

        rt = self._runtime(cfg)
        result = ssh.run(rt.compose_cmd(self.compose_path, "ps -q 2>/dev/null"), hide=True, sudo=True)
        running = getattr(result, "stdout", "").strip() if result else ""
        if not running:
            actions.append(f"would run: {self._compose_prefix_str(rt)} up -d ({self.name})")

        return actions

    def _start(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> None:
        cfg = _ensure_config(config)
        rt = self._runtime(cfg)
        prefix = self._compose_prefix_str(rt)
        result = ssh.run(rt.compose_cmd(self.compose_path, "up -d"), sudo=True)
        if result and getattr(result, "exited", 0) == 0:
            console.print(f"  [green]✓[/green] {prefix} up -d ({self.name})")
        else:
            stderr = getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
            console.print(
                f"  [red]✗[/red] {prefix} up -d failed ({self.name}){': ' + stderr.strip() if stderr else ''}"
            )

    def apply(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> None:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        console.print(f"  [bold]Applying {self.name}[/bold] (kind: Container)")

        dirs = self._create_dirs(ssh, cfg)
        for d in dirs:
            ssh.run(f"mkdir -p {d}", sudo=True)
            console.print(f"  [green]✓[/green] created directory {d}")

        sudo_prefix = "" if getattr(ssh, "host", "") in ("127.0.0.1", "localhost") else "sudo "
        desired_compose = self._render_compose(cfg)
        encoded_compose = base64.b64encode(desired_compose.encode()).decode()
        ssh.run(f"echo {encoded_compose} | base64 -d | {sudo_prefix}tee {self.compose_path} > /dev/null", sudo=True)
        console.print(f"  [green]✓[/green] wrote {self.compose_path}")

        desired_env = self._render_env(cfg)
        secrets_env = self._render_secrets_env(cfg)
        desired_env = secrets_env if secrets_env is not None else desired_env
        if desired_env is not None:
            encoded_env = base64.b64encode(desired_env.encode()).decode()
            ssh.run(f"echo {encoded_env} | base64 -d | {sudo_prefix}tee {self.env_path} > /dev/null", sudo=True)
            resolved = getattr(cfg, "_resolved_secrets", {})
            secrets_source = getattr(cfg, "_secrets_source", "config")
            if resolved:
                src_label = "vault" if secrets_source == "vault" else "config"
                console.print(f"  [green]✓[/green] wrote {self.env_path} (secrets from {src_label})")
            elif cfg.secrets:
                console.print(
                    f"  [green]✓[/green] wrote {self.env_path} (secrets template — set via cstation secret or config.yaml)"
                )
            else:
                console.print(f"  [green]✓[/green] wrote {self.env_path}")

        self._write_static_configs(ssh, cfg)

        if cfg.owner:
            ssh.run(f"chown -R {cfg.owner} {self.service_dir}", sudo=True)
            console.print(f"  [green]✓[/green] chown {self.service_dir} to {cfg.owner}")

        if cfg.chmod:
            data_path = self._data_volume_path(cfg)
            if data_path:
                ssh.run(f"chmod -R {cfg.chmod} {data_path}", sudo=True)
                console.print(f"  [green]✓[/green] chmod {cfg.chmod} {data_path}")

        self._start(ssh, cfg)

    def status(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> dict:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        rt = self._runtime(cfg)
        # 1. Try compose first (managed state)
        result = ssh.run(rt.compose_cmd(self.compose_path, "ps --format json 2>/dev/null"), hide=True, sudo=True)
        containers = []
        if result and getattr(result, "stdout", "").strip():
            for line in result.stdout.strip().splitlines():
                try:
                    containers.append(jsonlib.loads(line))
                except (jsonlib.JSONDecodeError, ValueError):
                    pass

        if containers:
            running_count = sum(1 for c in containers if c.get("State") in ("running", "Up"))
            state = "running" if running_count > 0 else "stopped"
            return {
                "name": self.name,
                "kind": self.kind,
                "runtime": rt.name,
                "enabled": cfg.enabled,
                "state": state,
                "containers": len(containers),
                "running": running_count,
                "managed": True,
            }

        # 2. Fallback to raw container inspect (imported/unmanaged state)
        c_name = cfg.container_name or self.name
        result = ssh.run(f"{rt.binary} inspect --format '{{{{.State.Status}}}}' {c_name} 2>/dev/null", hide=True, sudo=True)
        raw_state = getattr(result, "stdout", "").strip() if result else ""

        if raw_state:
            state = "running" if raw_state == "running" else "stopped"
            return {
                "name": self.name,
                "kind": self.kind,
                "runtime": rt.name,
                "enabled": cfg.enabled,
                "state": f"{state} (unmanaged)",
                "containers": 1,
                "running": 1 if state == "running" else 0,
                "managed": False,
            }

        return {
            "name": self.name,
            "kind": self.kind,
            "runtime": rt.name,
            "enabled": cfg.enabled,
            "state": "missing",
            "containers": 0,
            "running": 0,
            "managed": False,
        }

    def stop(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> None:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        rt = self._runtime(cfg)
        ssh.run(rt.compose_cmd(self.compose_path, "stop"), sudo=True)
        console.print(f"  [green]✓[/green] stopped {self.name}")

    def restart(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> None:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        rt = self._runtime(cfg)
        ssh.run(rt.compose_cmd(self.compose_path, "restart"), sudo=True)
        console.print(f"  [green]✓[/green] restarted {self.name}")

    def remove(self, ssh: SSHManager, config: Union[ContainerConfig, dict], purge: bool = False) -> None:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        rt = self._runtime(cfg)
        if purge:
            ssh.run(rt.compose_cmd(self.compose_path, "down -v"), sudo=True)
            ssh.run(f"rm -rf {self.service_dir}", sudo=True)
            console.print(f"  [green]✓[/green] removed {self.name} (purge)")
        else:
            ssh.run(rt.compose_cmd(self.compose_path, "down "), sudo=True)
            console.print(f"  [green]✓[/green] removed {self.name}")

    @staticmethod
    def _rollback_repo(name: str) -> str:
        return f"cstation-rollback/{re.sub(r'[^a-z0-9._-]', '-', name.lower())}"

    def _backup_root(self) -> str:
        return f"{_BACKUP_BASE_DIR}/{self.name}"

    def _prune_snapshots(
        self,
        ssh: SSHManager,
        keep: int,
        rt: ContainerRuntime | None = None,
    ) -> None:
        if keep <= 0:
            return
        runtime = rt or get_builtin_runtime("docker")
        q_root = shlex.quote(self._backup_root())
        res = ssh.run(f"ls -1 {q_root} 2>/dev/null | sort", hide=True, sudo=True)
        stdout = getattr(res, "stdout", "") if res else ""
        dirs = [line.strip() for line in stdout.splitlines() if line.strip()]
        if len(dirs) <= keep:
            return
        for old_ts in dirs[:-keep]:
            old_dir = f"{self._backup_root()}/{old_ts}"
            q_manifest = shlex.quote(f"{old_dir}/manifest.json")
            m_res = ssh.run(f"cat {q_manifest} 2>/dev/null", hide=True, sudo=True)
            m_out = getattr(m_res, "stdout", "").strip() if m_res else ""
            if m_out:
                try:
                    manifest = jsonlib.loads(m_out)
                    tag = manifest.get("rollback_image_tag", "")
                    if tag:
                        ssh.run(f"{runtime.rmi_cmd(tag)} >/dev/null 2>&1 || true", hide=True, sudo=True)
                except (jsonlib.JSONDecodeError, TypeError, AttributeError):
                    pass
            ssh.run(f"rm -rf {shlex.quote(old_dir)}", hide=True, sudo=True)

    def upgrade(
        self,
        ssh: SSHManager,
        config: Union[ContainerConfig, dict],
        *,
        dry_run: bool = False,
        backup: bool = True,
        max_backup_mb: int = _DEFAULT_MAX_BACKUP_MB,
        keep_snapshots: int = _DEFAULT_KEEP_SNAPSHOTS,
    ) -> bool:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        rt = self._runtime(cfg)
        prefix = self._compose_prefix_str(rt)
        backup_paths = list(cfg.backup_paths) if backup else []

        if dry_run:
            console.print(f"  [yellow]⟳[/yellow] would pull {cfg.image or self.name} and recreate via {self.compose_path}")
            if backup:
                console.print(f"  [dim]• would tag current image as {self._rollback_repo(self.name)}:<timestamp>[/dim]")
                if backup_paths:
                    console.print(
                        f"  [dim]• would cold-backup (cap {max_backup_mb} MB): {', '.join(backup_paths)}[/dim]"
                    )
            return True

        console.print(f"  [bold]Upgrading {self.name}[/bold] ({cfg.image or 'unknown image'})")
        c_name = cfg.container_name or self.name
        prev_image_id = ""
        if backup:
            ins_res = ssh.run(
                f"{rt.binary} inspect --format '{{{{.Image}}}}' {shlex.quote(c_name)} 2>/dev/null",
                hide=True,
                sudo=True,
            )
            prev_image_id = getattr(ins_res, "stdout", "").strip() if ins_res else ""

        existing_paths: list[tuple[str, int]] = []
        total_mb = 0
        if backup and backup_paths:
            for host_path in backup_paths:
                qp = shlex.quote(host_path)
                sock_res = ssh.run(
                    f"test -S {qp} && echo socket || (test -e {qp} && echo ok || echo missing)",
                    hide=True,
                    sudo=True,
                )
                p_state = getattr(sock_res, "stdout", "").strip() if sock_res else ""
                if p_state == "socket":
                    console.print(f"  [red]✗[/red] refusing to back up socket path: {host_path}")
                    return False
                if p_state == "missing":
                    console.print(f"  [yellow]⚠[/yellow] backup path does not exist yet (skipping): {host_path}")
                    continue
                du_res = ssh.run(f"du -sm {qp} 2>/dev/null | awk '{{print $1}}'", hide=True, sudo=True)
                size_str = getattr(du_res, "stdout", "").strip() if du_res else ""
                size_mb = int(size_str) if size_str.isdigit() else 0
                total_mb += size_mb
                existing_paths.append((host_path, size_mb))

            if total_mb > max_backup_mb:
                console.print(
                    f"  [red]✗[/red] backup paths total {total_mb} MB exceeds --max-backup-mb {max_backup_mb} "
                    f"(use --max-backup-mb or --no-backup)"
                )
                return False

            df_res = ssh.run("df -Pm /var/backups 2>/dev/null | awk 'NR==2 {print $4}'", hide=True, sudo=True)
            free_str = getattr(df_res, "stdout", "").strip() if df_res else ""
            if free_str.isdigit() and int(free_str) < total_mb + 100:
                console.print(
                    f"  [red]✗[/red] insufficient disk space on /var/backups "
                    f"({free_str} MB free, need {total_mb + 100} MB)"
                )
                return False

        ts = ""
        rollback_tag = ""
        if backup and prev_image_id:
            ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            rollback_tag = f"{self._rollback_repo(self.name)}:{ts}"
            tag_res = ssh.run(rt.tag_cmd(prev_image_id, rollback_tag), sudo=True)
            if not tag_res or getattr(tag_res, "exited", 0) != 0:
                console.print(f"  [red]✗[/red] failed to tag rollback image ({self.name})")
                return False
            console.print(f"  [green]✓[/green] tagged rollback image {rollback_tag}")

        pull_res = ssh.run(rt.compose_cmd(self.compose_path, "pull"), sudo=True)
        if not pull_res or getattr(pull_res, "exited", 0) != 0:
            stderr = (getattr(pull_res, "stderr", "") or getattr(pull_res, "stdout", "") or "") if pull_res else ""
            console.print(
                f"  [red]✗[/red] {prefix} pull failed ({self.name}){': ' + stderr.strip() if stderr else ''}"
            )
            return False
        console.print(f"  [green]✓[/green] pulled image ({self.name})")

        snapshot_created = False
        if backup and (prev_image_id or existing_paths):
            if not ts:
                ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            snap_dir = f"{self._backup_root()}/{ts}"
            backed_up: list[dict[str, Any]] = []
            ssh.run(f"mkdir -p {shlex.quote(snap_dir)}", sudo=True)

            if existing_paths:
                stop_res = ssh.run(rt.compose_cmd(self.compose_path, "stop"), sudo=True)
                if not stop_res or getattr(stop_res, "exited", 0) != 0:
                    console.print(f"  [red]✗[/red] failed to stop {self.name} for cold backup")
                    return False
                ssh.run(f"mkdir -p {shlex.quote(snap_dir + '/paths')}", sudo=True)
                for idx, (host_path, size_mb) in enumerate(existing_paths):
                    rel = f"paths/{idx}"
                    cp_res = ssh.run(
                        f"cp -a {shlex.quote(host_path)} {shlex.quote(f'{snap_dir}/{rel}')}",
                        sudo=True,
                    )
                    if not cp_res or getattr(cp_res, "exited", 0) != 0:
                        console.print(f"  [red]✗[/red] backup copy failed for {host_path}; restarting container")
                        ssh.run(rt.compose_cmd(self.compose_path, "start"), sudo=True)
                        return False
                    backed_up.append({"host_path": host_path, "backup_rel": rel, "size_mb": size_mb})
                console.print(f"  [green]✓[/green] backed up {len(backed_up)} path(s) to {snap_dir}")

            manifest = {
                "timestamp": ts,
                "service": self.name,
                "container_name": c_name,
                "runtime": rt.name,
                "compose_path": self.compose_path,
                "image": cfg.image or "",
                "previous_image_id": prev_image_id,
                "rollback_image_tag": rollback_tag if prev_image_id else "",
                "backed_up_paths": backed_up,
            }
            manifest_json = jsonlib.dumps(manifest, indent=2) + "\n"
            encoded_manifest = base64.b64encode(manifest_json.encode()).decode()
            sudo_prefix = "" if getattr(ssh, "host", "") in ("127.0.0.1", "localhost") else "sudo "
            ssh.run(
                f"echo {encoded_manifest} | base64 -d | {sudo_prefix}tee {shlex.quote(snap_dir + '/manifest.json')} > /dev/null",
                sudo=True,
            )
            snapshot_created = True

        up_res = ssh.run(rt.compose_cmd(self.compose_path, "up -d"), sudo=True)
        if not up_res or getattr(up_res, "exited", 0) != 0:
            stderr = (getattr(up_res, "stderr", "") or getattr(up_res, "stdout", "") or "") if up_res else ""
            console.print(
                f"  [red]✗[/red] {prefix} up -d failed ({self.name}){': ' + stderr.strip() if stderr else ''}"
            )
            if snapshot_created:
                console.print(
                    f"  [yellow]ℹ[/yellow] Rollback available: cstation container rollback <vps> -c {self.name} --snapshot {ts}"
                )
            return False

        st_res = ssh.run(
            f"{rt.binary} inspect --format '{{{{.State.Status}}}}' {shlex.quote(c_name)} 2>/dev/null",
            hide=True,
            sudo=True,
        )
        post_state = getattr(st_res, "stdout", "").strip() if st_res else ""
        if post_state and post_state != "running":
            console.print(f"  [red]✗[/red] container {c_name} state after upgrade is '{post_state}'")
            if snapshot_created:
                console.print(
                    f"  [yellow]ℹ[/yellow] Rollback available: cstation container rollback <vps> -c {self.name} --snapshot {ts}"
                )
            return False

        if backup and keep_snapshots > 0 and snapshot_created:
            self._prune_snapshots(ssh, keep=keep_snapshots, rt=rt)

        console.print(f"  [green]✓[/green] upgraded {self.name}")
        return True

    def list_snapshots(self, ssh: SSHManager, config: Union[ContainerConfig, dict]) -> list[dict[str, Any]]:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        root = shlex.quote(self._backup_root())
        res = ssh.run(
            f'for f in {root}/*/manifest.json; do [ -f "$f" ] && cat "$f" && echo \'{_SNAP_SEPARATOR}\'; done',
            hide=True,
            sudo=True,
        )
        stdout = getattr(res, "stdout", "") if res else ""
        if not stdout.strip():
            return []
        snapshots: list[dict[str, Any]] = []
        for chunk in stdout.split(_SNAP_SEPARATOR):
            text = chunk.strip()
            if not text:
                continue
            try:
                data = jsonlib.loads(text)
                if isinstance(data, dict):
                    snapshots.append(data)
            except jsonlib.JSONDecodeError:
                continue
        snapshots.sort(key=lambda d: d.get("timestamp", ""), reverse=True)
        return snapshots

    def rollback(
        self,
        ssh: SSHManager,
        config: Union[ContainerConfig, dict],
        *,
        snapshot: str | None = None,
        dry_run: bool = False,
    ) -> bool:
        cfg = _ensure_config(config)
        self._apply_compose_dir(cfg)
        rt = self._runtime(cfg)
        prefix = self._compose_prefix_str(rt)
        snapshots = self.list_snapshots(ssh, cfg)
        if not snapshots:
            console.print(f"  [red]✗[/red] No rollback snapshots found for {self.name}")
            return False

        target: dict[str, Any] | None = None
        if snapshot:
            for s in snapshots:
                if s.get("timestamp") == snapshot:
                    target = s
                    break
            if target is None:
                avail = ", ".join(s.get("timestamp", "?") for s in snapshots)
                console.print(f"  [red]✗[/red] Snapshot '{snapshot}' not found for {self.name} (available: {avail})")
                return False
        else:
            target = snapshots[0]

        ts = target["timestamp"]
        snap_dir = f"{self._backup_root()}/{ts}"
        rollback_ref = target.get("rollback_image_tag") or target.get("previous_image_id") or ""
        target_image = cfg.image or target.get("image") or ""
        backed_up_paths = target.get("backed_up_paths") or []

        if dry_run:
            console.print(f"  [yellow]⟳[/yellow] would roll back {self.name} to snapshot {ts}")
            if rollback_ref and target_image:
                console.print(f"  [dim]• would restore image {target_image} from {rollback_ref}[/dim]")
            for entry in backed_up_paths:
                console.print(
                    f"  [dim]• would restore {entry['host_path']} from {snap_dir}/{entry['backup_rel']}[/dim]"
                )
            console.print(f"  [dim]• would run {rt.compose_cmd(self.compose_path, 'up -d')}[/dim]")
            return True

        if rollback_ref:
            img_res = ssh.run(
                rt.image_inspect_check_cmd(rollback_ref),
                hide=True,
                sudo=True,
            )
            img_state = getattr(img_res, "stdout", "").strip() if img_res else "missing"
            if img_state != "ok" and target.get("previous_image_id") and rollback_ref != target["previous_image_id"]:
                alt_ref = target["previous_image_id"]
                alt_res = ssh.run(
                    rt.image_inspect_check_cmd(alt_ref),
                    hide=True,
                    sudo=True,
                )
                if getattr(alt_res, "stdout", "").strip() == "ok":
                    rollback_ref = alt_ref
                    img_state = "ok"
            if img_state != "ok":
                console.print(f"  [red]✗[/red] rollback image '{rollback_ref}' not found locally on VPS")
                return False

        stop_res = ssh.run(rt.compose_cmd(self.compose_path, "stop"), sudo=True)
        if not stop_res or getattr(stop_res, "exited", 0) != 0:
            console.print(f"  [red]✗[/red] failed to stop {self.name} for rollback")
            return False

        for entry in backed_up_paths:
            src = f"{snap_dir}/{entry['backup_rel']}"
            host_path = entry["host_path"]
            tmp_path = f"{host_path}.pre-rollback-{ts}"
            q_src = shlex.quote(src)
            q_host = shlex.quote(host_path)
            q_tmp = shlex.quote(tmp_path)
            restore_cmd = (
                f"test -e {q_src} && "
                f"(if [ -e {q_host} ]; then mv {q_host} {q_tmp}; fi) && "
                f"(cp -a {q_src} {q_host} && rm -rf {q_tmp} || "
                f"(rm -rf {q_host}; if [ -e {q_tmp} ]; then mv {q_tmp} {q_host}; fi; exit 1))"
            )
            rest_res = ssh.run(restore_cmd, sudo=True)
            if not rest_res or getattr(rest_res, "exited", 0) != 0:
                console.print(f"  [red]✗[/red] failed to restore {host_path} from {src}")
                return False
            console.print(f"  [green]✓[/green] restored {host_path}")

        if rollback_ref and target_image:
            tag_res = ssh.run(rt.tag_cmd(rollback_ref, target_image), sudo=True)
            if not tag_res or getattr(tag_res, "exited", 0) != 0:
                console.print(f"  [red]✗[/red] failed to restore image {target_image} from {rollback_ref}")
                return False
            console.print(f"  [green]✓[/green] restored image {target_image} from {rollback_ref}")

        up_res = ssh.run(rt.compose_cmd(self.compose_path, "up -d"), sudo=True)
        if not up_res or getattr(up_res, "exited", 0) != 0:
            stderr = (getattr(up_res, "stderr", "") or getattr(up_res, "stdout", "") or "") if up_res else ""
            console.print(
                f"  [red]✗[/red] {prefix} up -d failed after rollback ({self.name})"
                f"{': ' + stderr.strip() if stderr else ''}"
            )
            return False

        console.print(f"  [green]✓[/green] rolled back {self.name} to snapshot {ts}")
        return True
