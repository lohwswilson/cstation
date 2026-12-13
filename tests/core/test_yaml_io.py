"""Unit tests for deterministic GitOps YAML export/import excluding secrets."""

from __future__ import annotations

from cstation.core.db import CoreDB
from cstation.core.modules import ModuleRegistry
from cstation.core.vault import ENV_MASTER_KEY, EnvKeyProvider, SecretsVault, generate_master_key
from cstation.core.yaml_io import export_workspace_yaml, import_workspace_yaml


def test_yaml_export_import_roundtrip_excludes_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())
    db1 = CoreDB(tmp_path / "db1.db")
    ws = db1.create_workspace("prod-org", description="Production Org")
    ws_id = ws["id"]

    reg1 = ModuleRegistry(db=db1, external_dir=tmp_path / "ext", include_entry_points=False)
    reg1.ensure_workspace_defaults(ws_id)
    reg1.disable_module(ws_id, "github")

    db1.kv_set(ws_id, "vps", "node:sg01", {"apiVersion": "cstation/v1", "kind": "VPS", "identity": {"name": "sg01"}})
    db1.kv_set(ws_id, "docker", "container:sg01:SG01_DB", {"apiVersion": "cstation/v1", "kind": "Container", "name": "SG01_DB"})
    db1.kv_set(ws_id, "dns", "zone:example.com", {"apiVersion": "cstation/v1", "kind": "DNS", "domain": "example.com"})
    db1.kv_set(ws_id, "image", "recipe:odoo18", {"name": "odoo18", "image": "synercatalyst/odoo.18.0:latest"})

    vault = SecretsVault(db1, key_provider=EnvKeyProvider())
    vault.set_secret(ws_id, "provider", "cloudflare", "api_token", "SUPER-SECRET-SHOULD-NOT-EXPORT")

    export_dir = tmp_path / "gitops_export"
    exp = export_workspace_yaml(db1, export_dir, workspace="prod-org")
    assert exp["secrets_exported"] == 0
    assert exp["counts"]["vps_nodes"] == 1
    assert exp["counts"]["containers"] == 1
    assert exp["counts"]["dns_zones"] == 1
    assert exp["counts"]["image_recipes"] == 1

    # Verify secret plaintext never appears anywhere in exported files
    for f in export_dir.rglob("*"):
        if f.is_file():
            assert "SUPER-SECRET-SHOULD-NOT-EXPORT" not in f.read_text(encoding="utf-8")

    # Import into a brand new database
    db2 = CoreDB(tmp_path / "db2.db")
    dry = import_workspace_yaml(db2, export_dir, dry_run=True)
    assert dry["counts"]["vps_nodes"] == 1
    assert db2.get_workspace("prod-org") is None

    imp = import_workspace_yaml(db2, export_dir)
    assert imp["counts"]["vps_nodes"] == 1
    ws2 = db2.get_workspace("prod-org")
    assert ws2 is not None
    assert db2.kv_get(ws2["id"], "vps", "node:sg01")["identity"]["name"] == "sg01"

    from cstation.modules.container.repository import ContainerRepository

    ctr2 = ContainerRepository(db2).get_container(ws2["id"], "sg01", "SG01_DB")
    assert ctr2 is not None
    assert ctr2["spec"]["name"] == "SG01_DB"

    mods2 = {m["id"]: m for m in ModuleRegistry(db=db2, external_dir=tmp_path / "ext", include_entry_points=False).list_modules(ws2["id"])}
    assert mods2["github"]["enabled"] is False
