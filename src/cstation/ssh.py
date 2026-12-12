"""Backward-compatible re-export of core SSHManager."""

from __future__ import annotations

from cstation.core.ssh import SSHManager, _load_pkey_from_pem, console

__all__ = ["SSHManager", "_load_pkey_from_pem", "console"]
