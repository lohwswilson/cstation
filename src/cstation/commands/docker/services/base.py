from __future__ import annotations

from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from cstation.ssh import SSHManager
    from cstation.models import ContainerConfig


class ContainerService(Protocol):
    name: str
    kind: str

    def plan(self, ssh: SSHManager, config: ContainerConfig) -> list[str]: ...

    def apply(self, ssh: SSHManager, config: ContainerConfig) -> None: ...

    def status(self, ssh: SSHManager, config: ContainerConfig) -> dict: ...

    def stop(self, ssh: SSHManager, config: ContainerConfig) -> None: ...

    def restart(self, ssh: SSHManager, config: ContainerConfig) -> None: ...

    def remove(self, ssh: SSHManager, config: ContainerConfig, purge: bool = False) -> None: ...

    def upgrade(
        self,
        ssh: SSHManager,
        config: ContainerConfig,
        *,
        dry_run: bool = False,
        backup: bool = True,
        max_backup_mb: int = 500,
        keep_snapshots: int = 3,
    ) -> bool: ...

    def list_snapshots(self, ssh: SSHManager, config: ContainerConfig) -> list[dict]: ...

    def rollback(
        self,
        ssh: SSHManager,
        config: ContainerConfig,
        *,
        snapshot: str | None = None,
        dry_run: bool = False,
    ) -> bool: ...
