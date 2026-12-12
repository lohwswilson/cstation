"""Server module Pydantic schemas (re-exporting canonical VPSConfig as ServerConfig)."""

from __future__ import annotations

from cstation.models import (
    AccessConfig,
    DockerConfig,
    DockerDaemonConfig,
    IdentityConfig,
    OSBaseline,
    OSConfig,
    VPSConfig,
)

ServerConfig = VPSConfig

__all__ = [
    "AccessConfig",
    "DockerConfig",
    "DockerDaemonConfig",
    "IdentityConfig",
    "OSBaseline",
    "OSConfig",
    "ServerConfig",
    "VPSConfig",
]
