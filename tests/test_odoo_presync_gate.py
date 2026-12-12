from __future__ import annotations

import subprocess
from pathlib import Path
from typing import List

import pytest
from rich.console import Console
from typer.testing import CliRunner

from cstation.commands.odoo.main import odoo_app
from cstation.commands.pw import sync as pw_sync_mod
from cstation.commands.pw.sync import PWSync
from cstation.config import ConfigManager


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(path: Path, branch: str = "main", files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], capture_output=True, text=True, check=True)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    default_files = files or {"__manifest__.py": "{'name': 'Test'}\n", "models.py": "x = 1\n"}
    for rel, content in default_files.items():
        fpath = path / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial commit")
    return path


def _setup_pw_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    pw_src = _init_repo(tmp_path / "PW.18.0", files={"odoo-bin": "#!/usr/bin/env python3\n"})
    addons_dir = tmp_path / "PW_ADDONS.18.0"
    addons_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pw_sync_mod, "get_source_path", lambda version: pw_src)
    monkeypatch.setattr(pw_sync_mod, "get_addons_path", lambda version: addons_dir)
    return pw_src, addons_dir


def _spy_transport(monkeypatch: pytest.MonkeyPatch) -> List[list[str]]:
    """Delegate real git subprocesses while intercepting ssh/rsync calls."""
    real_run = pw_sync_mod.subprocess.run
    transport_calls: List[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] in ("ssh", "rsync"):
            transport_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(pw_sync_mod.subprocess, "run", fake_run)
    return transport_calls


def _make_sync() -> PWSync:
    return PWSync(ConfigManager(), Console(quiet=True))


def test_clean_repo_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    _init_repo(addons_dir / "customers" / "my_mod")
    transport_calls = _spy_transport(monkeypatch)

    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", module="my_mod")

    assert gate["passed"] is True
    assert gate["blocking"] == []
    assert gate["warnings"] == []
    assert gate["checked_repos"] == 1

    assert pw_sync.sync_files("sg07", "18.0", module="my_mod") is True
    assert any(cmd[0] == "rsync" for cmd in transport_calls)


def test_untracked_only_file_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pw_src, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    mod_repo = _init_repo(addons_dir / "customers" / "my_mod")
    (pw_src / "AGENTS.md").write_text("untracked guide\n", encoding="utf-8")
    (mod_repo / "odoo.conf").write_text("[options]\n", encoding="utf-8")

    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0")

    assert gate["passed"] is True
    assert gate["blocking"] == []
    assert gate["checked_repos"] == 2


def test_dirty_tracked_file_blocks_without_calling_rsync_or_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    mod_repo = _init_repo(addons_dir / "customers" / "dirty_mod")
    (mod_repo / "models.py").write_text("x = 2\n", encoding="utf-8")

    transport_calls = _spy_transport(monkeypatch)
    clean_called = []
    pw_sync = _make_sync()
    monkeypatch.setattr(pw_sync, "_clean_pycache", lambda *a, **kw: clean_called.append(True))

    gate = pw_sync.check_pre_sync("18.0", module="dirty_mod")
    assert gate["passed"] is False
    assert len(gate["blocking"]) == 1
    assert gate["blocking"][0]["code"] == "dirty_worktree"
    assert gate["blocking"][0]["count"] == 1
    assert "models.py" in gate["blocking"][0]["files"]

    assert pw_sync.sync_files("sg07", "18.0", module="dirty_mod") is False
    assert transport_calls == []
    assert clean_called == []


def test_force_bypasses_dirty_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    mod_repo = _init_repo(addons_dir / "customers" / "dirty_mod")
    (mod_repo / "models.py").write_text("x = 2\n", encoding="utf-8")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()

    assert pw_sync.sync_files("sg07", "18.0", module="dirty_mod", force=True) is True
    assert any(cmd[0] == "ssh" for cmd in transport_calls)
    assert any(cmd[0] == "rsync" for cmd in transport_calls)


def test_unpushed_commits_warn_without_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_remote)], capture_output=True, text=True, check=True)

    mod_repo = _init_repo(addons_dir / "customers" / "ahead_mod")
    _git(mod_repo, "remote", "add", "origin", str(bare_remote))
    _git(mod_repo, "push", "-u", "origin", "main")

    # Create a local commit ahead of origin/main
    (mod_repo / "models.py").write_text("x = 99\n", encoding="utf-8")
    _git(mod_repo, "add", "models.py")
    _git(mod_repo, "commit", "-m", "local ahead commit")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", module="ahead_mod")

    assert gate["passed"] is True
    assert gate["blocking"] == []
    assert any(w["code"] == "unpushed_commits" and w["count"] == 1 for w in gate["warnings"])

    assert pw_sync.sync_files("sg07", "18.0", module="ahead_mod") is True
    assert any(cmd[0] == "rsync" for cmd in transport_calls)


def test_broken_python_syntax_in_module_blocks_before_rsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    _init_repo(
        addons_dir / "customers" / "bad_syntax_mod",
        files={
            "__manifest__.py": "{'name': 'Bad'}\n",
            "models.py": "def broken(:\n    pass\n",
        },
    )

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", module="bad_syntax_mod")

    assert gate["passed"] is False
    assert any(b["code"] == "syntax_error" and b["file"].endswith("models.py") for b in gate["blocking"])

    assert pw_sync.sync_files("sg07", "18.0", module="bad_syntax_mod") is False
    assert transport_calls == []


def test_tracked_pyc_warns_without_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    mod_repo = _init_repo(addons_dir / "customers" / "pyc_mod")
    pycache_file = mod_repo / "__pycache__" / "models.cpython-313.pyc"
    pycache_file.parent.mkdir(parents=True, exist_ok=True)
    pycache_file.write_bytes(b"\x00\x00\x00\x00")
    _git(mod_repo, "add", "-f", str(pycache_file.relative_to(mod_repo)))
    _git(mod_repo, "commit", "-m", "track pyc")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", module="pyc_mod")

    assert gate["passed"] is True
    assert gate["blocking"] == []
    assert any(w["code"] == "tracked_bytecode" and w["count"] == 1 for w in gate["warnings"])

    assert pw_sync.sync_files("sg07", "18.0", module="pyc_mod") is True
    assert any(cmd[0] == "rsync" for cmd in transport_calls)


def test_detached_head_warns_without_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    mod_repo = _init_repo(addons_dir / "customers" / "detached_mod")
    _git(mod_repo, "checkout", "--detach", "HEAD")

    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", module="detached_mod")

    assert gate["passed"] is True
    assert gate["blocking"] == []
    assert any(w["code"] == "detached_head" for w in gate["warnings"])


def test_full_sync_ignores_venv_and_respects_depth_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    _init_repo(addons_dir / ".venv" / "ignored_repo")
    _init_repo(addons_dir / "node_modules" / "ignored_nm")
    _init_repo(addons_dir / "cat" / "sub" / "depth3_repo")
    _init_repo(addons_dir / "a" / "b" / "c" / "depth4_repo")

    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0")

    # PW.18.0 (1) + depth3_repo (1) = 2; .venv, node_modules, and depth 4 are ignored
    assert gate["passed"] is True
    assert gate["checked_repos"] == 2


def test_odoo_sync_cli_passes_force_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_sync_files(self, **kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(PWSync, "sync_files", fake_sync_files)

    runner = CliRunner()
    res = runner.invoke(odoo_app, ["sync", "sg07", "18.0", "-m", "my_mod", "--force"])
    assert res.exit_code == 0
    assert captured["force"] is True
    assert captured["module"] == "my_mod"
    assert captured["host"] == "sg07"
    assert captured["version"] == "18.0"


def test_full_sync_excludes_ansis_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    ansis_repo = _init_repo(addons_dir / "ansis" / "auth_oidc_singpass")
    (ansis_repo / "models.py").write_text("x = 999\n", encoding="utf-8")
    _init_repo(addons_dir / "customers" / "clean_mod")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0")

    assert gate["passed"] is True
    assert gate["blocking"] == []
    # PW.18.0 (1) + customers/clean_mod (1); ansis/* is excluded by default
    assert gate["checked_repos"] == 2

    assert pw_sync.sync_files("sg07", "18.0") is True
    rsync_cmds = [cmd for cmd in transport_calls if cmd[0] == "rsync"]
    assert len(rsync_cmds) == 2
    addons_cmd = rsync_cmds[1]
    assert "--exclude" in addons_cmd
    idx = addons_cmd.index("--exclude")
    assert any(
        addons_cmd[i] == "--exclude" and addons_cmd[i + 1] == "/ansis"
        for i in range(len(addons_cmd) - 1)
    )
    assert idx >= 0


def test_full_sync_no_default_excludes_checks_ansis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    ansis_repo = _init_repo(addons_dir / "ansis" / "auth_oidc_singpass")
    (ansis_repo / "models.py").write_text("x = 999\n", encoding="utf-8")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", no_default_excludes=True)

    assert gate["passed"] is False
    assert len(gate["blocking"]) == 1
    assert gate["blocking"][0]["code"] == "dirty_worktree"
    assert pw_sync.sync_files("sg07", "18.0", no_default_excludes=True) is False
    assert transport_calls == []


def test_full_sync_custom_exclude_skips_repo_and_passes_rsync_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    ansis_repo = _init_repo(addons_dir / "ansis" / "base_platform")
    (ansis_repo / "models.py").write_text("x = 2\n", encoding="utf-8")
    openeducat_repo = _init_repo(addons_dir / "openeducat")
    (openeducat_repo / "models.py").write_text("x = 3\n", encoding="utf-8")
    _init_repo(addons_dir / "OCA" / "clean_oca")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", exclude=["openeducat"])

    assert gate["passed"] is True
    assert gate["checked_repos"] == 2  # PW.18.0 + OCA/clean_oca

    assert pw_sync.sync_files("sg07", "18.0", exclude=["openeducat"]) is True
    rsync_cmds = [cmd for cmd in transport_calls if cmd[0] == "rsync"]
    assert len(rsync_cmds) == 2
    addons_cmd = rsync_cmds[1]
    exclude_pairs = [addons_cmd[i + 1] for i in range(len(addons_cmd) - 1) if addons_cmd[i] == "--exclude"]
    assert "/ansis" in exclude_pairs
    assert "/openeducat" in exclude_pairs


def test_folder_sync_oca_scopes_presync_and_rsync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pw_src, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    # Dirty PW.18.0 and dirty repo outside OCA should be ignored
    (pw_src / "odoo-bin").write_text("modified\n", encoding="utf-8")
    dirty_outside = _init_repo(addons_dir / "customers" / "sg_ansis")
    (dirty_outside / "models.py").write_text("dirty\n", encoding="utf-8")
    _init_repo(addons_dir / "OCA" / "account_commission")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", folder="OCA")

    assert gate["passed"] is True
    assert gate["checked_repos"] == 1

    assert pw_sync.sync_files("sg07", "18.0", folder="OCA") is True
    rsync_cmds = [cmd for cmd in transport_calls if cmd[0] == "rsync"]
    assert len(rsync_cmds) == 1
    assert rsync_cmds[0][-2] == f"{addons_dir / 'OCA'}/"
    assert rsync_cmds[0][-1].endswith("/PW_ADDONS.18.0/OCA/")


def test_folder_sync_blocks_when_repo_inside_folder_is_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    oca_repo = _init_repo(addons_dir / "OCA" / "dirty_oca")
    (oca_repo / "models.py").write_text("dirty\n", encoding="utf-8")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", folder="OCA")

    assert gate["passed"] is False
    assert len(gate["blocking"]) == 1
    assert gate["blocking"][0]["code"] == "dirty_worktree"
    assert pw_sync.sync_files("sg07", "18.0", folder="OCA") is False
    assert transport_calls == []


def test_folder_sync_explicit_ansis_works_despite_default_exclude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, addons_dir = _setup_pw_tree(tmp_path, monkeypatch)
    _init_repo(addons_dir / "ansis" / "base_platform")

    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()
    gate = pw_sync.check_pre_sync("18.0", folder="ansis")

    assert gate["passed"] is True
    assert gate["checked_repos"] == 1
    assert pw_sync.sync_files("sg07", "18.0", folder="ansis") is True
    rsync_cmds = [cmd for cmd in transport_calls if cmd[0] == "rsync"]
    assert len(rsync_cmds) == 1
    assert rsync_cmds[0][-1].endswith("/PW_ADDONS.18.0/ansis/")


def test_folder_sync_invalid_and_missing_folder_fail_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_pw_tree(tmp_path, monkeypatch)
    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()

    bad_gate = pw_sync.check_pre_sync("18.0", folder="../escape")
    assert bad_gate["passed"] is False
    assert bad_gate["blocking"][0]["code"] == "invalid_folder"
    assert pw_sync.sync_files("sg07", "18.0", folder="../escape") is False

    missing_gate = pw_sync.check_pre_sync("18.0", folder="nonexistent")
    assert missing_gate["passed"] is False
    assert missing_gate["blocking"][0]["code"] == "folder_not_found"
    assert pw_sync.sync_files("sg07", "18.0", folder="nonexistent") is False
    assert transport_calls == []


def test_module_and_folder_mutually_exclusive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_pw_tree(tmp_path, monkeypatch)
    transport_calls = _spy_transport(monkeypatch)
    pw_sync = _make_sync()

    assert pw_sync.sync_files("sg07", "18.0", module="my_mod", folder="OCA") is False
    assert transport_calls == []

    runner = CliRunner()
    res = runner.invoke(odoo_app, ["sync", "sg07", "18.0", "-m", "my_mod", "--folder", "OCA"])
    assert res.exit_code == 1
    assert "Cannot specify both" in res.output


def test_odoo_sync_cli_passes_folder_exclude_and_no_stray_error_1(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_sync_files(self, **kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(PWSync, "sync_files", fake_sync_files)

    runner = CliRunner()
    res = runner.invoke(
        odoo_app,
        [
            "sync",
            "sg07",
            "18.0",
            "--folder",
            "OCA",
            "--exclude",
            "legacy",
            "-x",
            "tmp",
            "--no-default-excludes",
        ],
    )
    assert res.exit_code == 0
    assert captured["folder"] == "OCA"
    assert captured["exclude"] == ["legacy", "tmp"]
    assert captured["no_default_excludes"] is True

    monkeypatch.setattr(PWSync, "sync_files", lambda self, **kwargs: False)
    fail_res = runner.invoke(odoo_app, ["sync", "sg07", "18.0"])
    assert fail_res.exit_code == 1
    assert "Sync failed for sg07" in fail_res.output
    assert "Error: 1" not in fail_res.output
