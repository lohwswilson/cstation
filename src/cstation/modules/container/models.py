"""Container module schemas, runtime helpers, and service-type inference."""

from __future__ import annotations

from typing import Any, Optional

from cstation.models import ContainerConfig

DEFAULT_RUNTIME = "docker"
VALID_RUNTIMES = ("docker", "podman")


def _as_dict(spec: dict[str, Any] | ContainerConfig) -> dict[str, Any]:
    if isinstance(spec, ContainerConfig):
        return spec.model_dump(exclude_none=False)
    return dict(spec)


def infer_service_type(spec: dict[str, Any] | ContainerConfig) -> str:
    """Infer logical service adapter type ('odoo', 'traefik', 'portainer', 'stalwart', or 'image')."""
    raw = _as_dict(spec)
    if raw.get("odoo_conf") is not None or raw.get("odoo_db") is not None:
        return "odoo"
    if raw.get("traefik") is not None or raw.get("static_config") is not None:
        return "traefik"

    haystack = " ".join(
        str(v or "").lower()
        for v in (raw.get("service_type"), raw.get("name"), raw.get("image"), raw.get("kind"))
    )
    for keyword in ("odoo", "traefik", "portainer", "stalwart"):
        if keyword in haystack:
            return keyword
    return "image"


def extract_runtime(
    spec: dict[str, Any] | ContainerConfig,
    override: Optional[str] = None,
) -> str:
    """Resolve and validate the target container runtime ('docker' or 'podman')."""
    if override is not None:
        candidate = str(override).strip().lower()
    else:
        raw = _as_dict(spec)
        candidate = str(raw.get("runtime") or DEFAULT_RUNTIME).strip().lower()
    if candidate not in VALID_RUNTIMES:
        raise ValueError(
            f"Unsupported container runtime '{candidate}'. Valid runtimes: {', '.join(VALID_RUNTIMES)}"
        )
    return candidate


__all__ = [
    "ContainerConfig",
    "DEFAULT_RUNTIME",
    "VALID_RUNTIMES",
    "extract_runtime",
    "infer_service_type",
]
