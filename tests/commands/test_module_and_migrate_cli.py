"""CLI tests for `cstation module` and `cstation migrate`."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from cstation.core.db import CoreDB
from cstation.core.vault import ENV_MASTER_KEY, EnvKeyProvider, SecretsVault, generate_master_key
from cstation.main import app

runner = CliRunner()


def _write(p: Path, content: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_module_cli_list_info_enable_disable_scaffold(tmp_path, monkeypatch):
    monkeypatch.setenv("CSTATION_DB", str(tmp_path / "cstation.db"))
    monkeypatch.setenv("CSTATION_MODULES_DIR", str(tmp_path / "ext_modules"))

    r_list = runner.invoke(app, ["module", "list", "--output", "json"])
    assert r_list.exit_code == 0
    items = json.loads(r_list.output)
    by_id = {m["id"]: m for m in items}
    assert "server" in by_id and "container" in by_id and "odoo" in by_id
    assert "ansible" not in by_id

    r_info = runner.invoke(app, ["module", "info", "odoo", "--output", "json"])
    assert r_info.exit_code == 0
    assert json.loads(r_info.output)["depends"] == ["server", "container"]

    # Reverse-dependency guard blocks disabling container while odoo/hindsight are enabled
    r_bad = runner.invoke(app, ["module", "disable", "container", "--output", "json"])
    assert r_bad.exit_code == 1

    # Disable & re-enable an independent module (github)
    r_dis = runner.invoke(app, ["module", "disable", "github", "--output", "json"])
    assert r_dis.exit_code == 0
    assert json.loads(r_dis.output)["enabled"] is False

    r_en = runner.invoke(app, ["module", "enable", "github", "--output", "json"])
    assert r_en.exit_code == 0
    assert "github" in json.loads(r_en.output)["newly_enabled"]

    # Scaffold custom module
    r_scaf = runner.invoke(
        app,
        ["module", "scaffold", "proxmox", "--name", "Proxmox VE", "--depend", "vps", "--output", "json"],
    )
    assert r_scaf.exit_code == 0
    scaf_data = json.loads(r_scaf.output)
    assert scaf_data["module_id"] == "proxmox"
    assert (Path(scaf_data["path"]) / "manifest.json").is_file()


def test_migrate_cli_dry_run_and_idempotent_import(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy_cfg"
    _write(
        legacy / "config.yaml",
        "cloudflare:\n  api_token: cf-tok-123\nvps:\n  secrets:\n    sg01:\n      SG01_DB:\n        POSTGRES_PASSWORD: pw1\n",
    )
    _write(legacy / ".env", "HETZNER_TOKEN=htz-999\n")
    _write(legacy / "netcup-oauth.json", '{"refresh_token": "nc-abc"}\n')
    _write(
        legacy / "vps" / "sg01" / "vps.yaml",
        "apiVersion: cstation/v1\nkind: VPS\nidentity:\n  name: sg01\naccess:\n  host: 1.2.3.4\n",
    )
    _write(
        legacy / "vps" / "sg01" / "SG01_DB.yaml",
        "apiVersion: cstation/v1\nkind: Container\nname: SG01_DB\nimage: postgres:18\n",
    )
    _write(legacy / "vps" / "sg01" / ".facts.json", '{"load_avg": "0.1"}\n')
    _write(legacy / "dns" / "example.com.yaml", "apiVersion: cstation/v1\nkind: DNS\ndomain: example.com\n")
    _write(legacy / "images" / "odoo18" / "image.yaml", "name: odoo18\nimage: synercatalyst/odoo.18.0:latest\n")
    _write(legacy / "github" / "repos.yml", "github:\n  username: wsloh\nrepositories: []\n")

    # Seed legacy state.db
    legacy_db = legacy / "state.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY, timestamp TEXT, command TEXT, target TEXT, status TEXT, duration_ms INTEGER, message TEXT);
        CREATE TABLE vps_metrics (id INTEGER PRIMARY KEY, vps_name TEXT, timestamp TEXT, load_avg TEXT, memory_used_mb INTEGER, memory_total_mb INTEGER, memory_pct REAL, disk_used_gb REAL, disk_total_gb REAL, disk_pct REAL, docker_running INTEGER, docker_total INTEGER, facts_json TEXT);
        INSERT INTO audit_log VALUES (1, '2026-12-01T00:00:00Z', 'vps apply', 'sg01', 'success', 120, 'ok');
        INSERT INTO vps_metrics VALUES (1, 'sg01', '2026-12-01T00:00:00Z', '0.1', 512, 2048, 25.0, 10.0, 50.0, 20.0, 3, 3, '{}');
        """
    )
    conn.commit()
    conn.close()

    db_path = tmp_path / "target" / "cstation.db"
    monkeypatch.setenv("CSTATION_DB", str(db_path))
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())

    # 1. Dry-run does not create DB records or alter legacy dir
    r_dry = runner.invoke(app, ["migrate", "--source", str(legacy), "--dry-run", "--output", "json"])
    assert r_dry.exit_code == 0
    dry_report = json.loads(r_dry.output)
    assert dry_report["dry_run"] is True
    assert dry_report["counts"]["vps_nodes"] == 1
    assert dry_report["counts"]["containers"] == 1
    assert dry_report["counts"]["secrets"] == 4
    assert dry_report["counts"]["audit_log"] == 1
    assert dry_report["counts"]["vps_metrics"] == 1

    # 2. Real migration
    r_run = runner.invoke(app, ["migrate", "--source", str(legacy), "--output", "json"])
    assert r_run.exit_code == 0
    report = json.loads(r_run.output)
    assert report["counts"]["vps_nodes"] == 1
    assert report["counts"]["secrets"] == 4
    assert report["counts"]["audit_log"] == 1
    assert report["counts"]["vps_metrics"] == 1

    # Legacy files remain completely untouched
    assert (legacy / "config.yaml").is_file()
    assert (legacy / "vps" / "sg01" / "vps.yaml").is_file()

    # Verify encrypted secrets decrypt accurately
    db = CoreDB(db_path)
    vault = SecretsVault(db, key_provider=EnvKeyProvider())
    assert vault.get_secret("default", "provider", "cloudflare", "api_token") == "cf-tok-123"
    assert vault.get_secret("default", "container", "sg01/SG01_DB", "POSTGRES_PASSWORD") == "pw1"
    assert vault.get_secret("default", "global", "dotenv", "HETZNER_TOKEN") == "htz-999"

    # Verify normalized mod_server_nodes and mod_container_units rows were written
    from cstation.modules.container.repository import ContainerRepository
    from cstation.modules.server.repository import ServerRepository

    node = ServerRepository(db).get_node("default", "sg01")
    assert node is not None
    assert node["host"] == "1.2.3.4"
    assert node["facts"] == {"load_avg": "0.1"}

    unit = ContainerRepository(db).get_container("default", "sg01", "SG01_DB")
    assert unit is not None
    assert unit["image"] == "postgres:18"
    assert unit["runtime"] == "docker"
    assert unit["server_id"] == node["id"]

    # 3. Second run must not duplicate audit_log / vps_metrics rows
    r_rerun = runner.invoke(app, ["migrate", "--source", str(legacy), "--output", "json"])
    assert r_rerun.exit_code == 0
    rerun = json.loads(r_rerun.output)
    assert rerun["counts"]["audit_log"] == 0
    assert rerun["counts"]["vps_metrics"] == 0
