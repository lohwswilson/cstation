"""ContainerModule plugin implementation registering migrations, CLI, MCP tools, and extensions."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from cstation.core.extensions import ExtensionRegistry
from cstation.core.modules import ModuleContext, ModuleManifest


def _docker_runtime_factory():
    from .runtimes import DockerRuntime

    return DockerRuntime()


def _podman_runtime_factory():
    from .runtimes import PodmanRuntime

    return PodmanRuntime()


def _image_service_factory():
    from cstation.commands.docker.services.image_service import ImageService

    return ImageService


def _traefik_service_factory():
    from cstation.commands.docker.services.traefik import TraefikService

    return TraefikService


def _portainer_service_factory():
    from cstation.commands.docker.services.portainer import PortainerService

    return PortainerService


def _stalwart_service_factory():
    from cstation.commands.docker.services.stalwart import StalwartService

    return StalwartService


def _odoo_service_factory():
    from cstation.commands.docker.services.odoo import OdooService

    return OdooService


def _container_units_health_check(ctx: ModuleContext) -> dict[str, Any]:
    from .repository import ContainerRepository

    units = ContainerRepository(ctx.db).list_containers(ctx.workspace_id)
    if not units:
        return {
            "check": "container_units",
            "status": "info",
            "detail": f"0 container(s) in workspace '{ctx.workspace_id}'",
            "hint": "Run 'cstation container import <server> --all' or 'cstation migrate'",
        }

    by_runtime: dict[str, int] = {}
    for u in units:
        rt = u.get("runtime") or "docker"
        by_runtime[rt] = by_runtime.get(rt, 0) + 1
    breakdown = ", ".join(f"{k}={v}" for k, v in sorted(by_runtime.items()))
    return {
        "check": "container_units",
        "status": "ok",
        "detail": f"{len(units)} container(s) in workspace '{ctx.workspace_id}' ({breakdown})",
        "hint": "",
    }


class ContainerModule:
    """Official Declarative Container Runtime module (Docker / Podman)."""

    def __init__(self, manifest: Optional[ModuleManifest] = None) -> None:
        self.manifest = manifest or ModuleManifest.from_file(
            Path(__file__).parent / "manifest.json",
            source="builtin",
        )

    def get_migrations_dir(self) -> Path:
        return Path(__file__).parent / "migrations"

    def get_cli_app(self) -> Any:
        from .cli import container_app

        return container_app

    def get_api_router(self) -> Any:
        return None

    def get_mcp_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "list_containers",
                "description": "List declarative container units in the active workspace.",
                "read_only": True,
            },
            {
                "name": "get_container_status",
                "description": "Inspect live or cached runtime status of containers on a server.",
                "read_only": True,
            },
            {
                "name": "plan_containers",
                "description": "Run a non-mutating container diff plan for a server.",
                "read_only": True,
            },
        ]

    def register_extensions(self, registry: ExtensionRegistry) -> None:
        mod_id = self.manifest.id
        registry.register("container_runtimes", "docker", _docker_runtime_factory, module_id=mod_id)
        registry.register("container_runtimes", "podman", _podman_runtime_factory, module_id=mod_id)

        adapters = {
            "image": _image_service_factory,
            "traefik": _traefik_service_factory,
            "portainer": _portainer_service_factory,
            "stalwart": _stalwart_service_factory,
            "odoo": _odoo_service_factory,
        }
        for name, factory in adapters.items():
            registry.register("container_service_adapters", name, factory, module_id=mod_id)
            registry.register("docker_service_adapters", name, factory, module_id=mod_id)

        registry.register(
            "doctor_checks",
            "container_units_health",
            _container_units_health_check,
            module_id=mod_id,
        )
