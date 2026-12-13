"""CLI tests for `cstation workspace`, `cstation secret`, global `-w`, and upgraded `doctor`."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from cstation.core.db import CoreDB
from cstation.core.vault import ENV_MASTER_KEY, generate_master_key
from cstation.main import app

runner = CliRunner()


def test_workspace_cli_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("CSTATION_DB", str(tmp_path / "cstation.db"))

    r_list = runner.invoke(app, ["workspace", "list", "--output", "json"])
    assert r_list.exit_code == 0
    assert json.loads(r_list.output)[0]["name"] == "default"

    r_create = runner.invoke(
        app, ["workspace", "create", "ANSIS", "-d", "ANSIS Prod", "--default", "--output", "json"]
    )
    assert r_create.exit_code == 0
    assert json.loads(r_create.output)["workspace"]["is_default"] == 1

    r_use = runner.invoke(app, ["workspace", "use", "default", "--output", "json"])
    assert r_use.exit_code == 0
    assert json.loads(r_use.output)["workspace"]["name"] == "default"

    # Removing without --yes in JSON mode requires confirmation
    assert runner.invoke(app, ["workspace", "rm", "ANSIS", "--output", "json"]).exit_code == 1
    r_rm = runner.invoke(app, ["workspace", "rm", "ANSIS", "--yes", "--output", "json"])
    assert r_rm.exit_code == 0
    assert json.loads(r_rm.output)["removed"] == "ANSIS"


def test_secret_cli_and_global_workspace_flag(tmp_path, monkeypatch):
    db_path = tmp_path / "cstation.db"
    monkeypatch.setenv("CSTATION_DB", str(db_path))
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())

    # init-key --print-only
    r_init = runner.invoke(app, ["secret", "init-key", "--print-only", "--output", "json"])
    assert r_init.exit_code == 0
    assert json.loads(r_init.output)["env_var"] == ENV_MASTER_KEY

    # Create second workspace and write secret using global -w
    assert runner.invoke(app, ["workspace", "create", "Staging"]).exit_code == 0
    r_set = runner.invoke(
        app,
        ["-w", "Staging", "secret", "set", "api_token", "--value", "tok-staging", "-s", "provider", "-r", "cloudflare", "--output", "json"],
    )
    assert r_set.exit_code == 0

    # List must never expose plaintext
    r_list = runner.invoke(app, ["-w", "Staging", "secret", "list", "--output", "json"])
    assert r_list.exit_code == 0
    assert "tok-staging" not in r_list.output
    items = json.loads(r_list.output)
    assert len(items) == 1
    assert items[0]["has_value"] is True

    # Default get is masked; --reveal decrypts and logs audit event
    r_masked = runner.invoke(
        app, ["-w", "Staging", "secret", "get", "api_token", "-s", "provider", "-r", "cloudflare", "--output", "json"]
    )
    assert r_masked.exit_code == 0
    assert json.loads(r_masked.output)["value"] == "********"

    r_rev = runner.invoke(
        app,
        ["-w", "Staging", "secret", "get", "api_token", "-s", "provider", "-r", "cloudflare", "--reveal", "--output", "json"],
    )
    assert r_rev.exit_code == 0
    assert json.loads(r_rev.output)["value"] == "tok-staging"

    db = CoreDB(db_path)
    ws_id = db.get_workspace("Staging")["id"]
    audits = db.list_audit(workspace_id=ws_id, command="secret reveal")
    assert len(audits) == 1

    # Delete secret
    r_rm = runner.invoke(
        app, ["-w", "Staging", "secret", "rm", "api_token", "-s", "provider", "-r", "cloudflare", "--output", "json"]
    )
    assert r_rm.exit_code == 0


def test_doctor_reports_core_db_vault_key_and_modules(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    db_path = tmp_path / "cstation.db"
    CoreDB(db_path)

    monkeypatch.setenv("CSTATION_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CSTATION_DB", str(db_path))
    monkeypatch.setenv("CSTATION_STATE_DB", str(cfg / "state.db"))
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())

    r = runner.invoke(app, ["doctor", "--output", "json"])
    assert r.exit_code == 0
    checks = {c["check"]: c for c in json.loads(r.output)["checks"]}
    assert checks["core_db"]["status"] == "ok"
    assert checks["vault_key"]["status"] == "ok"
    assert checks["modules"]["status"] == "ok"
    assert "7 module(s)" in checks["modules"]["detail"]
    assert checks["server_nodes"]["status"] == "info"
    assert checks["container_units"]["status"] == "info"
