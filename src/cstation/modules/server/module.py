"""ServerModule plugin implementation registering migrations, CLI, MCP tools, and extensions."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from cstation.core.extensions import ExtensionRegistry
from cstation.core.modules import ModuleContext, ModuleManifest


def _static_provider_factory():
    from cstation.providers.static import StaticProvider

    return StaticProvider


def _hetzner_provider_factory():
    from cstation.providers.hetzner import HetznerProvider

    return HetznerProvider


def _vultr_provider_factory():
    from cstation.providers.vultr import VultrProvider

    return VultrProvider


def _netcup_provider_factory():
    from cstation.providers.netcup import NetcupProvider

    return NetcupProvider


def _server_nodes_health_check(ctx: ModuleContext) -> dict[str, Any]:
    from .repository import ServerRepository

    nodes = ServerRepository(ctx.db).list_nodes(ctx.workspace_id)
    return {
        "check": "server_nodes",
        "status": "ok" if nodes else "info",
        "detail": f"{len(nodes)} server(s) in workspace '{ctx.workspace_id}'",
        "hint": "" if nodes else "Run 'cstation server add' or 'cstation migrate'",
    }


class ServerModule:
    """Official Server & VPS Infrastructure module."""

    def __init__(self, manifest: Optional[ModuleManifest] = None) -> None:
        self.manifest = manifest or ModuleManifest.from_file(
            Path(__file__).parent / "manifest.json",
            source="builtin",
        )

    def get_migrations_dir(self) -> Path:
        return Path(__file__).parent / "migrations"

    def get_cli_app(self) -> Any:
        from .cli import server_app

        return server_app

    def get_api_router(self) -> Any:
        return None

    def get_mcp_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "list_servers",
                "description": "List all managed servers and VPS nodes in the active workspace.",
                "read_only": True,
            },
            {
                "name": "get_server_status",
                "description": "Inspect cached or live telemetry for a managed server.",
                "read_only": True,
            },
            {
                "name": "plan_server",
                "description": "Run a non-mutating 13-phase OS baseline plan for a server.",
                "read_only": True,
            },
        ]

    def register_extensions(self, registry: ExtensionRegistry) -> None:
        mod_id = self.manifest.id
        registry.register("vps_cloud_providers", "static", _static_provider_factory, module_id=mod_id)
        registry.register("vps_cloud_providers", "hetzner", _hetzner_provider_factory, module_id=mod_id)
        registry.register("vps_cloud_providers", "vultr", _vultr_provider_factory, module_id=mod_id)
        registry.register("vps_cloud_providers", "netcup", _netcup_provider_factory, module_id=mod_id)
        registry.register("doctor_checks", "server_nodes_health", _server_nodes_health_check, module_id=mod_id)
