#!/usr/bin/env python3
"""
CStation - Infrastructure Management CLI Package

Local-first DevOps CLI and Infrastructure-as-Code orchestrator.
"""

from __future__ import annotations

from typing import Any

__author__ = "WS Loh"
__email__ = "wsloh@perfectwork.com"

__all__ = ["app", "initialize_configuration", "get_config", "__version__"]


def __getattr__(name: str) -> Any:
    """Lazily resolve package-level exports to keep CLI startup fast."""
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version as pkg_version

        try:
            return pkg_version("cstation")
        except PackageNotFoundError:
            return "dev"
    if name == "app":
        from .main import app

        return app
    if name in ("initialize_configuration", "get_config"):
        from . import config

        return getattr(config, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
