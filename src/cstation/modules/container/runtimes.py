"""Pluggable container runtime abstraction (Docker default, Podman + systemd Quadlet helper)."""

from __future__ import annotations

import shlex
from typing import Any, Optional, Protocol


class ContainerRuntime(Protocol):
    """Runtime interface for building remote container & compose shell commands."""

    name: str
    binary: str
    compose_prefix: tuple[str, ...]

    def is_available_cmd(self) -> str: ...

    def ps_cmd(self, name_filter: Optional[str] = None) -> str: ...

    def inspect_cmd(self, container_name: str, fmt: Optional[str] = None) -> str: ...

    def logs_cmd(self, container_name: str, *, tail: int = 100, follow: bool = False) -> str: ...

    def compose_up_cmd(self, compose_dir: str, *, detach: bool = True) -> str: ...

    def compose_down_cmd(self, compose_dir: str, *, volumes: bool = False) -> str: ...

    def compose_pull_cmd(self, compose_dir: str) -> str: ...


class _BaseCLIRuntime:
    """Shared CLI command builders parameterized by binary & compose subcommand."""

    name: str = ""
    binary: str = ""
    compose_prefix: tuple[str, ...] = ()

    def is_available_cmd(self) -> str:
        return f"command -v {shlex.quote(self.binary)}"

    def ps_cmd(self, name_filter: Optional[str] = None) -> str:
        cmd = f"{self.binary} ps -a --format '{{{{json .}}}}'"
        if name_filter:
            cmd += f" --filter {shlex.quote(f'name={name_filter}')}"
        return cmd

    def inspect_cmd(self, container_name: str, fmt: Optional[str] = None) -> str:
        parts = [self.binary, "inspect"]
        if fmt:
            parts.extend(["--format", shlex.quote(fmt)])
        parts.append(shlex.quote(container_name))
        return " ".join(parts)

    def logs_cmd(self, container_name: str, *, tail: int = 100, follow: bool = False) -> str:
        parts = [self.binary, "logs", "--tail", str(int(tail))]
        if follow:
            parts.append("-f")
        parts.append(shlex.quote(container_name))
        return " ".join(parts)

    def _compose_in_dir(self, compose_dir: str, args: list[str]) -> str:
        prefix = " ".join(self.compose_prefix)
        tail = " ".join(args)
        return f"cd {shlex.quote(compose_dir)} && {prefix} {tail}"

    def compose_up_cmd(self, compose_dir: str, *, detach: bool = True) -> str:
        args = ["up"]
        if detach:
            args.append("-d")
        return self._compose_in_dir(compose_dir, args)

    def compose_down_cmd(self, compose_dir: str, *, volumes: bool = False) -> str:
        args = ["down"]
        if volumes:
            args.append("-v")
        return self._compose_in_dir(compose_dir, args)

    def compose_pull_cmd(self, compose_dir: str) -> str:
        return self._compose_in_dir(compose_dir, ["pull"])


class DockerRuntime(_BaseCLIRuntime):
    """Standard Docker Engine + Docker Compose v2 runtime."""

    name = "docker"
    binary = "docker"
    compose_prefix = ("docker", "compose")


class PodmanRuntime(_BaseCLIRuntime):
    """Red Hat Podman daemonless/rootless runtime with systemd Quadlet rendering."""

    name = "podman"
    binary = "podman"
    compose_prefix = ("podman", "compose")

    @staticmethod
    def render_quadlet_unit(spec: dict[str, Any]) -> str:
        """Render a declarative systemd Quadlet .container unit file from a container spec."""
        name = str(spec.get("container_name") or spec.get("name") or "container")
        image = str(spec.get("image") or "")
        restart = str(spec.get("restart") or spec.get("restart_policy") or "always")

        lines = [
            "[Unit]",
            f"Description=CStation Quadlet unit for {name}",
            "After=network-online.target",
            "",
            "[Container]",
            f"ContainerName={name}",
        ]
        if image:
            lines.append(f"Image={image}")
        for port in spec.get("ports") or []:
            lines.append(f"PublishPort={port}")
        for vol in spec.get("volumes") or []:
            lines.append(f"Volume={vol}")
        for net in spec.get("networks") or []:
            lines.append(f"Network={net}")
        if spec.get("network"):
            lines.append(f"Network={spec['network']}")
        env = spec.get("env") or {}
        if isinstance(env, dict):
            for k, v in env.items():
                lines.append(f"Environment={k}={v}")

        lines.extend(
            [
                "",
                "[Service]",
                f"Restart={restart}",
                "",
                "[Install]",
                "WantedBy=multi-user.target default.target",
                "",
            ]
        )
        return "\n".join(lines)


_BUILTIN_RUNTIMES: dict[str, type[_BaseCLIRuntime]] = {
    "docker": DockerRuntime,
    "podman": PodmanRuntime,
}


def get_builtin_runtime(name: str = "docker") -> ContainerRuntime:
    """Return an instantiated built-in ContainerRuntime by name ('docker' or 'podman')."""
    key = str(name or "docker").strip().lower()
    cls = _BUILTIN_RUNTIMES.get(key)
    if cls is None:
        raise ValueError(
            f"Unknown container runtime '{name}'. Available: {', '.join(sorted(_BUILTIN_RUNTIMES))}"
        )
    return cls()
