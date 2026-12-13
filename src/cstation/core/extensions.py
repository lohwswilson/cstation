"""Typed extension registry shared by Core Kernel and CStation modules."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

EXTENSION_POINTS = frozenset(
    {
        "container_runtimes",
        "container_service_adapters",
        "docker_service_adapters",
        "vps_cloud_providers",
        "doctor_checks",
        "lint_checks",
        "yaml_migrators",
        "ui_slots",
    }
)


@dataclass(frozen=True)
class ExtensionEntry:
    point: str
    name: str
    handler: Any
    module_id: str


class ExtensionRegistry:
    """In-memory registry for typed cross-module extension hooks."""

    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, ExtensionEntry]] = {pt: {} for pt in EXTENSION_POINTS}

    def register(self, point: str, name: str, handler: Any, *, module_id: str) -> None:
        if point not in self._buckets:
            raise ValueError(f"Unknown extension point '{point}'. Valid: {sorted(EXTENSION_POINTS)}")
        self._buckets[point][name] = ExtensionEntry(
            point=point,
            name=name,
            handler=handler,
            module_id=module_id,
        )

    def get(self, point: str) -> dict[str, Any]:
        if point not in self._buckets:
            raise ValueError(f"Unknown extension point '{point}'. Valid: {sorted(EXTENSION_POINTS)}")
        return {name: entry.handler for name, entry in self._buckets[point].items()}

    def entries(self, point: str) -> list[ExtensionEntry]:
        if point not in self._buckets:
            raise ValueError(f"Unknown extension point '{point}'. Valid: {sorted(EXTENSION_POINTS)}")
        return list(self._buckets[point].values())

    def unregister_module(self, module_id: str) -> int:
        removed = 0
        for bucket in self._buckets.values():
            to_del = [name for name, entry in bucket.items() if entry.module_id == module_id]
            for name in to_del:
                del bucket[name]
                removed += 1
        return removed
