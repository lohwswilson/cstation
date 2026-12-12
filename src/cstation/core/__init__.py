"""Sealed Core Kernel for CStation CLI, MCP, and Desktop Engine."""

from __future__ import annotations

from .db import CORE_TABLES, CoreDB, CoreDBError, get_core_data_dir, get_core_db_path
from .extensions import EXTENSION_POINTS, ExtensionEntry, ExtensionRegistry
from .jobs import JobError, JobRecord, JobRunner, TargetLockedError
from .modules import (
    CStationModule,
    ModuleContext,
    ModuleDependencyError,
    ModuleError,
    ModuleManifest,
    ModuleNotFoundError,
    ModuleRegistry,
)
from .runtime import CoreRuntime, get_active_workspace, set_active_workspace
from .vault import (
    ENV_MASTER_KEY,
    SecretsVault,
    VaultError,
    VaultKeyUnavailableError,
    generate_master_key,
)

__all__ = [
    "CORE_TABLES",
    "CoreDB",
    "CoreDBError",
    "get_core_data_dir",
    "get_core_db_path",
    "EXTENSION_POINTS",
    "ExtensionEntry",
    "ExtensionRegistry",
    "JobError",
    "JobRecord",
    "JobRunner",
    "TargetLockedError",
    "CStationModule",
    "ModuleContext",
    "ModuleDependencyError",
    "ModuleError",
    "ModuleManifest",
    "ModuleNotFoundError",
    "ModuleRegistry",
    "CoreRuntime",
    "get_active_workspace",
    "set_active_workspace",
    "ENV_MASTER_KEY",
    "SecretsVault",
    "VaultError",
    "VaultKeyUnavailableError",
    "generate_master_key",
]
