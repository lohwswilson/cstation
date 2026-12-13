"""Tests for CLI startup laziness, help panels, completions, doctor, stderr routing, and detailed exit codes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from typer.testing import CliRunner

from cstation.completions import (
    complete_container_name,
    complete_dns_domain,
    complete_image_name,
    complete_vps_name,
)
from cstation.config import config_manager, initialize_configuration
from cstation.main import app
from cstation.output import OutputFormat, print_error
from cstation.providers.cloudflare import DNSRecord

runner = CliRunner()


def _write(p: Path, content: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_lazy_import_isolation():
    code = (
        "import sys, cstation.main; "
        "heavy = [m for m in ('fabric', 'paramiko', 'pydantic', 'textual') if m in sys.modules]; "
        "assert not heavy, f'Unexpected heavy imports: {heavy}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_help_panels_and_typo_suggestion():
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for panel in ("Infrastructure", "Applications & Services", "Operations & State", "CLI Utilities"):
        assert panel in res.output
    assert "doctor" in res.output
    # Hidden aliases should not clutter top-level help
    assert "cloudflare" not in res.output
    assert "self-update" not in res.output

    typo = runner.invoke(app, ["servr"])
    assert typo.exit_code != 0
    assert "server" in typo.output
    assert "container" in res.output
    assert runner.invoke(app, ["server", "--help"]).exit_code == 0
    assert runner.invoke(app, ["vps", "--help"]).exit_code == 0
    assert runner.invoke(app, ["container", "--help"]).exit_code == 0
    assert runner.invoke(app, ["docker", "--help"]).exit_code == 0


def test_print_error_writes_stderr(capsys):
    print_error("boom", output_format=OutputFormat.JSON, code="E_FAIL")
    captured = capsys.readouterr()
    assert captured.out == ""
    payload = json.loads(captured.err.strip())
    assert payload == {"ok": False, "error": "boom", "code": "E_FAIL"}

    print_error("plain failure", output_format=OutputFormat.TABLE)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "plain failure" in captured.err


def test_shell_completion_callbacks(tmp_path, monkeypatch):
    cfg = tmp_path / "cstation"
    _write(cfg / "vps" / "sg01.example.com" / "vps.yaml", "apiVersion: cstation/v1\nkind: VPS\n")
    _write(cfg / "vps" / "sg01.example.com" / "SG01_DB.yaml", "apiVersion: cstation/v1\nkind: Container\n")
    _write(cfg / "vps" / "sg01.example.com" / "SG01_ODOO.yaml", "apiVersion: cstation/v1\nkind: Container\n")
    _write(cfg / "vps" / "us01.example.com" / "vps.yaml", "apiVersion: cstation/v1\nkind: VPS\n")
    _write(cfg / "vps" / "us01.example.com" / "US01_WEB.yaml", "apiVersion: cstation/v1\nkind: Container\n")
    _write(cfg / "dns" / "example.com.yaml", "apiVersion: cstation/v1\nkind: DNS\ndomain: example.com\n")
    _write(cfg / "dns" / "ansis.com.sg.yml", "apiVersion: cstation/v1\nkind: DNS\ndomain: ansis.com.sg\n")
    _write(cfg / "images" / "custom-odoo.18.0" / "image.yaml", "name: custom-odoo.18.0\n")

    monkeypatch.setenv("CSTATION_CONFIG_DIR", str(cfg))
    monkeypatch.chdir(tmp_path)

    assert complete_vps_name(None, None, "") == ["sg01.example.com", "us01.example.com"]
    assert complete_vps_name(None, None, "sg") == ["sg01.example.com"]

    ctx_scoped = SimpleNamespace(params={"vps": "sg01.example.com"})
    assert complete_container_name(ctx_scoped, None, "") == ["SG01_DB", "SG01_ODOO"]
    assert complete_container_name(ctx_scoped, None, "SG01_O") == ["SG01_ODOO"]
    assert complete_container_name(SimpleNamespace(params={}), None, "") == ["SG01_DB", "SG01_ODOO", "US01_WEB"]

    assert complete_dns_domain(None, None, "") == ["ansis.com.sg", "example.com"]
    assert complete_dns_domain(None, None, "ex") == ["example.com"]

    assert complete_image_name(None, None, "custom") == ["custom-odoo.18.0"]


def test_doctor_command_json_permissions_and_strict(tmp_path, monkeypatch):
    cfg = tmp_path / "cstation"
    cfg_yaml = cfg / "config.yaml"
    _write(cfg_yaml, "cloudflare:\n  api_token: tok\n")
    os.chmod(cfg_yaml, 0o644)

    missing_key = tmp_path / "missing_id_ed25519"
    _write(
        cfg / "vps" / "node1" / "vps.yaml",
        f"apiVersion: cstation/v1\nkind: VPS\nidentity:\n  name: node1\naccess:\n  host: 1.2.3.4\n  key: {missing_key}\n",
    )

    monkeypatch.setenv("CSTATION_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CSTATION_STATE_DB", str(cfg / "state.db"))

    r_json = runner.invoke(app, ["doctor", "--output", "json"])
    assert r_json.exit_code == 0
    report = json.loads(r_json.output)
    checks_by_name = {c["check"]: c for c in report["checks"]}
    assert checks_by_name["config_permissions"]["status"] == "warn"
    assert checks_by_name["ssh_keys"]["status"] == "warn"
    assert report["summary"]["warn"] >= 2

    # --strict must fail when warnings exist
    r_strict = runner.invoke(app, ["doctor", "--strict"])
    assert r_strict.exit_code == 1

    # Tightening permissions & creating key clears those warnings
    os.chmod(cfg_yaml, 0o600)
    missing_key.write_text("dummy-key", encoding="utf-8")
    r_clean = runner.invoke(app, ["doctor", "--output", "json"])
    assert r_clean.exit_code == 0
    clean_checks = {c["check"]: c for c in json.loads(r_clean.output)["checks"]}
    assert clean_checks["config_permissions"]["status"] == "ok"
    assert clean_checks["ssh_keys"]["status"] == "ok"


def test_vps_plan_detailed_exitcode(tmp_path, monkeypatch):
    vps_dir = tmp_path / "vps_node"
    _write(
        vps_dir / "vps.yaml",
        (
            "apiVersion: cstation/v1\n"
            "kind: VPS\n"
            "identity:\n  name: node1\n"
            "access:\n  host: 1.2.3.4\n  user: root\n  port: 22\n"
            "facts:\n  os:\n    id: ubuntu\n    package_manager: apt\n"
            "os:\n  baseline:\n    packages: [curl]\n"
        ),
    )

    class _Res:
        def __init__(self, stdout: str = "", exited: int = 0):
            self.stdout = stdout
            self.stderr = ""
            self.exited = exited

    # Missing package -> changes detected
    monkeypatch.setattr("cstation.commands.vps.main.SSHManager.run", lambda self, cmd, hide=True, sudo=False: _Res("1"))
    assert runner.invoke(app, ["vps", "plan", str(vps_dir)]).exit_code == 0
    assert runner.invoke(app, ["vps", "plan", str(vps_dir), "--detailed-exitcode"]).exit_code == 2

    # Package already installed & docker daemon/network already match -> no changes
    daemon_json = json.dumps(
        {"log-driver": "json-file", "log-opts": {"max-size": "10m", "max-file": "3"}, "live-restore": True}
    )

    def _synced_run(self, cmd, hide=True, sudo=False):
        if "dpkg -s" in cmd:
            return _Res("0")
        if "daemon.json" in cmd:
            return _Res(daemon_json)
        if "docker network ls" in cmd:
            return _Res("PW_NET\n")
        return _Res("")

    monkeypatch.setattr("cstation.commands.vps.main.SSHManager.run", _synced_run)
    assert runner.invoke(app, ["vps", "plan", str(vps_dir), "--detailed-exitcode"]).exit_code == 0


def test_docker_plan_detailed_exitcode(tmp_path, monkeypatch):
    vps_dir = tmp_path / "docker_node"
    _write(
        vps_dir / "vps.yaml",
        (
            "apiVersion: cstation/v1\n"
            "kind: VPS\n"
            "identity:\n  name: docker_node\n"
            "access:\n  host: 1.2.3.4\n  user: root\n  port: 22\n"
        ),
    )
    _write(
        vps_dir / "redis.yaml",
        (
            "apiVersion: cstation/v1\n"
            "kind: Container\n"
            "name: redis\n"
            "enabled: true\n"
            "image: redis:7\n"
            "container_name: redis\n"
        ),
    )

    class _Res:
        def __init__(self, stdout: str = "", exited: int = 0):
            self.stdout = stdout
            self.stderr = ""
            self.exited = exited

    monkeypatch.setattr("cstation.commands.docker.main.SSHManager.run", lambda self, cmd, hide=True, sudo=False: _Res(""))
    monkeypatch.setattr("cstation.commands.vps.main.SSHManager.run", lambda self, cmd, hide=True, sudo=False: _Res(""))

    with patch("cstation.commands.docker.main._preflight_check", return_value=True):
        with patch("cstation.commands.docker.services.image_service.ImageService.plan", return_value=["create compose"]):
            assert runner.invoke(app, ["docker", "plan", str(vps_dir)]).exit_code == 0
            assert runner.invoke(app, ["docker", "plan", str(vps_dir), "--detailed-exitcode"]).exit_code == 2

        with patch("cstation.commands.docker.services.image_service.ImageService.plan", return_value=[]):
            assert runner.invoke(app, ["docker", "plan", str(vps_dir), "--detailed-exitcode"]).exit_code == 0


def test_dns_plan_detailed_exitcode(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _write(home / ".config" / "cstation" / "config.yaml", "cloudflare:\n  api_token: test-token\n")
    _write(
        home / ".config" / "cstation" / "dns" / "example.com.yaml",
        (
            "apiVersion: cstation/v1\n"
            "kind: DNS\n"
            "domain: example.com\n"
            "records:\n"
            "  - name: app\n"
            "    type: A\n"
            "    value: 1.2.3.4\n"
            "    ttl: 300\n"
        ),
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    config_manager.config_data = {}
    config_manager.config_sources = []
    initialize_configuration()

    mock_provider = Mock()
    mock_provider.get_zone_id.return_value = "z1"

    # Drift: no remote record yet
    mock_provider.list_records.return_value = []
    with patch("cstation.commands.cloudflare.main.CloudflareProvider", return_value=mock_provider):
        assert runner.invoke(app, ["dns", "plan", "example.com"]).exit_code == 0
        assert runner.invoke(app, ["dns", "plan", "example.com", "--detailed-exitcode"]).exit_code == 2

    # In sync: matching remote record
    mock_provider.list_records.return_value = [
        DNSRecord(id="r1", name="app.example.com", type="A", content="1.2.3.4", ttl=300, proxied=False)
    ]
    with patch("cstation.commands.cloudflare.main.CloudflareProvider", return_value=mock_provider):
        assert runner.invoke(app, ["dns", "plan", "example.com", "--detailed-exitcode"]).exit_code == 0
