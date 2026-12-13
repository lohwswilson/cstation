"""Unit tests for the canonical `container` module (repository, runtimes, service, plugin, and CLI parity)."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from cstation.core.db import CoreDB
from cstation.core.runtime import CoreRuntime
from cstation.core.vault import ENV_MASTER_KEY, EnvKeyProvider, SecretsVault, generate_master_key
from cstation.main import app
from cstation.modules.container.repository import ContainerRepository
from cstation.modules.container.runtimes import DockerRuntime, PodmanRuntime, get_builtin_runtime
from cstation.modules.container.service import ContainerService
from cstation.modules.server.repository import ServerRepository

runner = CliRunner()


def _sample_server(name: str = "sg01", host: str = "10.0.0.10") -> dict:
    return {
        "apiVersion": "cstation/v1",
        "kind": "VPS",
        "identity": {"name": name, "stage": "prod", "region": "sin", "provider": "hetzner"},
        "access": {"host": host, "user": "root", "port": 22},
    }


def _sample_container(
    name: str = "SG01_DB",
    image: str = "postgres:18",
    *,
    runtime: str | None = None,
    extra: dict | None = None,
) -> dict:
    spec: dict = {
        "apiVersion": "cstation/v1",
        "kind": "Container",
        "name": name,
        "image": image,
        "ports": ["5432:5432"],
        "volumes": ["/var/lib/sg01_db:/var/lib/postgresql/data"],
        "networks": ["PW_NET"],
        "env": {"POSTGRES_USER": "odoo"},
    }
    if runtime is not None:
        spec["runtime"] = runtime
    if extra:
        spec.update(extra)
    return spec


def test_container_repository_crud_isolation_fk_cascade_and_status(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    staging_id = db.create_workspace("staging", description="Staging")["id"]

    srv_repo = ServerRepository(db)
    srv = srv_repo.upsert_node("default", _sample_server("sg01"))
    repo = ContainerRepository(db)

    created = repo.upsert_container(
        "default",
        "sg01",
        _sample_container("SG01_DB", "postgres:18"),
        fragment_name="01_SG01_DB",
        sort_order=1,
        actor="desktop",
    )
    assert created["name"] == "SG01_DB"
    assert created["fragment_name"] == "01_SG01_DB"
    assert created["server_id"] == srv["id"]
    assert created["runtime"] == "docker"
    assert created["service_type"] == "image"
    assert created["enabled"] is True

    updated = repo.upsert_container(
        "default",
        "sg01",
        _sample_container("SG01_DB", "postgres:18.1", runtime="podman"),
        fragment_name="01_SG01_DB",
        sort_order=1,
        actor="cli",
    )
    assert updated["id"] == created["id"]
    assert updated["runtime"] == "podman"
    assert updated["image"] == "postgres:18.1"

    revs = db.list_revisions("default", entity_type="container", entity_id=created["id"])
    assert [r["action"] for r in revs] == ["update", "create"]

    # Invalid runtime rejected
    with pytest.raises(ValueError, match="Unsupported container runtime"):
        repo.upsert_container("default", "sg01", _sample_container("BAD", "alpine", runtime="lxc"))

    # Workspace isolation
    assert repo.list_containers(staging_id) == []
    repo.upsert_container(staging_id, "sg01", _sample_container("SG01_DB", "postgres:16"))
    assert repo.get_container(staging_id, "sg01", "SG01_DB")["image"] == "postgres:16"

    # Status cache
    assert repo.save_status("default", "sg01", "01_SG01_DB", {"running": True, "state": "up"}) is True
    assert repo.get_container("default", "sg01", "SG01_DB")["last_status"] == {"running": True, "state": "up"}

    # Runtime filtering
    assert len(repo.list_containers("default", server_name="sg01", runtime="podman")) == 1
    assert repo.list_containers("default", server_name="sg01", runtime="docker") == []

    # FK cascade when parent server node is deleted
    assert srv_repo.delete_node("default", "sg01") is True
    assert repo.list_containers("default", server_name="sg01") == []

    # Orphan container without parent server row also works cleanly and supports delete
    orphan = repo.upsert_container("default", "unregistered", _sample_container("TMP", "alpine:latest"))
    assert orphan["server_id"] is None
    assert repo.delete_container("default", "unregistered", "TMP") is True
    assert repo.get_container("default", "unregistered", "TMP") is None


def test_pluggable_runtimes_and_podman_quadlet():
    docker = get_builtin_runtime("docker")
    podman = get_builtin_runtime("podman")
    assert isinstance(docker, DockerRuntime)
    assert isinstance(podman, PodmanRuntime)

    assert docker.is_available_cmd() == "command -v docker"
    assert podman.is_available_cmd() == "command -v podman"
    assert "docker ps -a" in docker.ps_cmd("odoo")
    assert "podman ps -a" in podman.ps_cmd("odoo")
    assert docker.compose_up_cmd("/var/lib/sg01") == "cd /var/lib/sg01 && docker compose up -d"
    assert podman.compose_up_cmd("/var/lib/sg01") == "cd /var/lib/sg01 && podman compose up -d"
    assert podman.compose_down_cmd("/var/lib/sg01", volumes=True) == "cd /var/lib/sg01 && podman compose down -v"
    assert docker.compose_pull_cmd("/var/lib/sg01") == "cd /var/lib/sg01 && docker compose pull"
    assert podman.logs_cmd("app", tail=50, follow=True) == "podman logs --tail 50 -f app"
    assert docker.inspect_cmd("app", fmt="{{.State.Status}}") == "docker inspect --format '{{.State.Status}}' app"

    quadlet = PodmanRuntime.render_quadlet_unit(_sample_container("SG01_DB", "postgres:18"))
    assert "[Container]" in quadlet
    assert "ContainerName=SG01_DB" in quadlet
    assert "Image=postgres:18" in quadlet
    assert "PublishPort=5432:5432" in quadlet
    assert "Network=PW_NET" in quadlet
    assert "Environment=POSTGRES_USER=odoo" in quadlet

    with pytest.raises(ValueError, match="Unknown container runtime"):
        get_builtin_runtime("containerd")


def test_container_service_secrets_adapters_migration_and_export(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())
    db = CoreDB(tmp_path / "cstation.db")
    vault = SecretsVault(db, key_provider=EnvKeyProvider())
    rt = CoreRuntime(db=db, vault=vault)
    rt.activate_workspace_modules(["server", "container"])

    svc = ContainerService.from_context(rt.module_context())
    assert svc.get_runtime("docker").binary == "docker"
    assert svc.get_runtime("podman").binary == "podman"

    # Vault secrets resolution
    vault.set_secret("default", "container", "sg01/SG01_DB", "POSTGRES_PASSWORD", "s3cr3t")
    assert svc.resolve_secrets("sg01", "SG01_DB", ["POSTGRES_PASSWORD", "MISSING"]) == {
        "POSTGRES_PASSWORD": "s3cr3t"
    }

    # Service adapter resolution
    assert svc.resolve_adapter(_sample_container("traefik", "traefik:v3")).__class__.__name__ == "TraefikService"
    assert svc.resolve_adapter(
        _sample_container("sg01_odoo", "odoo:18", extra={"odoo_conf": {"db_host": "db"}})
    ).__class__.__name__ == "OdooService"
    assert svc.resolve_adapter(_sample_container("app", "nginx:alpine")).__class__.__name__ == "ImageService"

    # Legacy VPS dir migration & deterministic export
    legacy_vps = tmp_path / "legacy" / "vps"
    node_dir = legacy_vps / "sg01"
    node_dir.mkdir(parents=True)
    (node_dir / "vps.yaml").write_text("identity:\n  name: sg01\naccess:\n  host: 1.2.3.4\n", encoding="utf-8")
    (node_dir / "01_db.yaml").write_text(
        "name: SG01_DB\nimage: postgres:18\nruntime: podman\n", encoding="utf-8"
    )
    (node_dir / "02_traefik.yaml").write_text(
        "name: SG01_TRAEFIK\nimage: traefik:v3\n", encoding="utf-8"
    )

    dry = svc.migrate_from_legacy_vps_dir(legacy_vps, dry_run=True)
    assert dry["containers"] == 2
    assert svc.list_containers() == []

    real = svc.migrate_from_legacy_vps_dir(legacy_vps, dry_run=False)
    assert real["containers"] == 2
    units = svc.list_containers(server_name="sg01")
    assert [u["fragment_name"] for u in units] == ["01_db", "02_traefik"]
    assert units[0]["runtime"] == "podman"
    assert units[1]["service_type"] == "traefik"

    export_dir = tmp_path / "export"
    assert svc.export_yaml(export_dir) == 2
    assert (export_dir / "vps" / "sg01" / "01_db.yaml").is_file()
    assert (export_dir / "vps" / "sg01" / "02_traefik.yaml").is_file()


def test_container_module_activation_and_extensions(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    rt = CoreRuntime(db=db)
    activated = rt.activate_workspace_modules(["container"])
    assert activated == ["server", "container"]

    runtimes = rt.extensions.get("container_runtimes")
    assert set(runtimes.keys()) >= {"docker", "podman"}

    adapters = rt.extensions.get("container_service_adapters")
    assert {"image", "traefik", "portainer", "stalwart", "odoo"}.issubset(set(adapters.keys()))
    legacy_adapters = rt.extensions.get("docker_service_adapters")
    assert {"image", "traefik", "portainer", "stalwart", "odoo"}.issubset(set(legacy_adapters.keys()))

    doctor_hooks = rt.extensions.get("doctor_checks")
    assert "container_units_health" in doctor_hooks
    check = doctor_hooks["container_units_health"](rt.module_context())
    assert check["check"] == "container_units"


def test_container_and_docker_cli_parity():
    r_ctr = runner.invoke(app, ["container", "--help"])
    r_doc = runner.invoke(app, ["docker", "--help"])
    assert r_ctr.exit_code == 0
    assert r_doc.exit_code == 0
    for sub in ("plan", "apply", "upgrade", "rollback", "status", "import", "rm"):
        assert sub in r_ctr.output
        assert sub in r_doc.output
