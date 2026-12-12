"""Unit tests for the canonical `server` module (repository, service, plugin, and CLI parity)."""

from __future__ import annotations

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from typer.testing import CliRunner

from cstation.core.db import CoreDB
from cstation.core.runtime import CoreRuntime
from cstation.core.vault import ENV_MASTER_KEY, EnvKeyProvider, SecretsVault, generate_master_key
from cstation.main import app
from cstation.modules.server.repository import ServerRepository
from cstation.modules.server.service import ServerService

runner = CliRunner()


def _sample_spec(name: str = "sg01", host: str = "10.0.0.10") -> dict:
    return {
        "apiVersion": "cstation/v1",
        "kind": "VPS",
        "identity": {"name": name, "stage": "prod", "region": "sin", "provider": "hetzner"},
        "access": {"host": host, "user": "root", "port": 22, "key": "~/.ssh/id_ed25519"},
        "os": {"hostname": name, "baseline": {"packages": ["curl", "ufw"]}},
    }


def test_server_repository_crud_facts_metrics_and_isolation(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    staging_id = db.create_workspace("staging", description="Staging")["id"]
    repo = ServerRepository(db)

    created = repo.upsert_node("default", _sample_spec("sg01", "1.1.1.1"), actor="desktop")
    assert created["name"] == "sg01"
    assert created["host"] == "1.1.1.1"
    assert created["provider"] == "hetzner"

    # Update existing node reuses ID & records update revision
    updated = repo.upsert_node("default", _sample_spec("sg01", "2.2.2.2"), actor="cli")
    assert updated["id"] == created["id"]
    assert updated["host"] == "2.2.2.2"
    revs = db.list_revisions("default", entity_type="server", entity_id=created["id"])
    assert [r["action"] for r in revs] == ["update", "create"]

    # Workspace isolation
    assert repo.list_nodes(staging_id) == []
    repo.upsert_node(staging_id, _sample_spec("sg01", "3.3.3.3"))
    assert repo.get_node(staging_id, "sg01")["host"] == "3.3.3.3"
    assert repo.get_node("default", "sg01")["host"] == "2.2.2.2"

    # Facts & metrics
    facts = {
        "load_avg": "0.25",
        "memory": {"used_mb": 1024, "total_mb": 4096},
        "disk_usage": {"used": "20G", "total": "100G", "percent": "20%"},
        "docker_summary": {"running": 4, "total": 5},
    }
    assert repo.save_facts("default", "sg01", facts, cached_at="2026-12-13T00:00:00Z") is True
    assert repo.get_node("default", "sg01")["facts"]["load_avg"] == "0.25"

    row_id = repo.record_metrics("default", "sg01", facts, timestamp="2026-12-13T00:00:00Z")
    assert row_id > 0
    metrics = repo.list_metrics("default", "sg01")
    assert len(metrics) == 1
    assert metrics[0]["memory_pct"] == 25.0
    assert metrics[0]["disk_pct"] == 20.0
    assert metrics[0]["docker_running"] == 4

    assert repo.delete_node("default", "sg01") is True
    assert repo.get_node("default", "sg01") is None


def test_server_service_build_ssh_path_and_vault_pem(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())
    db = CoreDB(tmp_path / "cstation.db")
    vault = SecretsVault(db, key_provider=EnvKeyProvider())
    svc = ServerService(db, workspace_id="default", vault=vault)

    # Path-based SSH key
    svc.upsert_server(_sample_spec("path-srv", "10.0.0.1"))
    ssh_path = svc.build_ssh("path-srv")
    assert ssh_path.host == "10.0.0.1"
    assert ssh_path.key_filename is not None
    assert ssh_path.private_key_pem is None

    # Vault-backed encrypted PEM key
    private_key = ed25519.Ed25519PrivateKey.generate()
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    vault.set_secret("default", "ssh_key", "vault-srv", "primary_pem", pem)
    svc.upsert_server(_sample_spec("vault-srv", "10.0.0.2"), ssh_key_secret_id="primary_pem")

    ssh_vault = svc.build_ssh("vault-srv")
    assert ssh_vault.host == "10.0.0.2"
    assert ssh_vault.private_key_pem == pem
    assert ssh_vault.connection.connect_kwargs["pkey"] is not None


def test_server_module_activation_and_extensions(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    rt = CoreRuntime(db=db)
    activated = rt.activate_workspace_modules(["server"])
    assert activated == ["server"]

    providers = rt.extensions.get("vps_cloud_providers")
    assert {"static", "hetzner", "vultr", "netcup"}.issubset(set(providers.keys()))

    doctor_hooks = rt.extensions.get("doctor_checks")
    assert "server_nodes_health" in doctor_hooks
    check_result = doctor_hooks["server_nodes_health"](rt.module_context())
    assert check_result["check"] == "server_nodes"


def test_server_and_vps_cli_parity():
    r_srv = runner.invoke(app, ["server", "--help"])
    r_vps = runner.invoke(app, ["vps", "--help"])
    assert r_srv.exit_code == 0
    assert r_vps.exit_code == 0
    for sub in ("list", "status", "plan", "apply", "add", "rm", "ssh"):
        assert sub in r_srv.output
        assert sub in r_vps.output
