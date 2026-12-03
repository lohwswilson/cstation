from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import typer

from cstation.commands.github import repo as repo_mod
from cstation.models import GitHubConfig, GitHubGlobalConfig, GitHubRepoConfig


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(path: Path, branch: str = "main", origin: str = "https://github.com/ansis-ai/test.git") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], capture_output=True, text=True, check=True)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial commit")
    if origin:
        _git(path, "remote", "add", "origin", origin)
    return path


def _make_config(repos: list[GitHubRepoConfig]) -> GitHubConfig:
    return GitHubConfig(
        github=GitHubGlobalConfig(username="lohwswilson", default_directory="/tmp/pw"),
        repositories=repos,
    )


def test_github_repo_config_mirror_default_and_true():
    default_repo = GitHubRepoConfig(name="r1", local_path="/tmp/r1")
    mirror_repo = GitHubRepoConfig(name="r2", local_path="/tmp/r2", mirror=True)
    assert default_repo.mirror is False
    assert mirror_repo.mirror is True


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:ansis-ai/odoo.git", "ansis-ai/odoo"),
        ("git@github.com:ansis-ai/odoo", "ansis-ai/odoo"),
        ("ssh://git@github.com/OCA/OpenUpgrade.git", "OCA/OpenUpgrade"),
        ("https://github.com/odoo/odoo.git", "odoo/odoo"),
        ("https://github.com/OCA/OpenUpgrade/", "OCA/OpenUpgrade"),
        ("git@gitlab.com:perfectwork-app/perfectwork.git", None),
        ("https://gitlab.com/group/proj.git", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_github_slug(url, expected):
    assert repo_mod._parse_github_slug(url) == expected


def test_is_dirty_worktree_ignores_untracked_files(tmp_path):
    repo_dir = _init_git_repo(tmp_path / "repo")
    # Untracked file (like AGENTS.md symlink in /opt/PW/PW.*) should NOT be marked dirty
    (repo_dir / "AGENTS.md").write_text("untracked\n", encoding="utf-8")
    assert repo_mod._is_dirty_worktree(str(repo_dir)) is False

    # Modifying a tracked file MUST be marked dirty
    (repo_dir / "README.md").write_text("modified\n", encoding="utf-8")
    assert repo_mod._is_dirty_worktree(str(repo_dir)) is True


def test_sync_single_repository_uses_gh_repo_sync_when_mirror(tmp_path, monkeypatch):
    local_dir = tmp_path / "PW.18.0"
    local_dir.mkdir()
    repo_cfg = GitHubRepoConfig(
        name="PW.18.0",
        branch="18.0",
        auto_sync=True,
        mirror=True,
        local_path=str(local_dir),
        upstream_url="git@github.com:odoo/odoo.git",
    )
    cfg = _make_config([repo_cfg])

    monkeypatch.setattr(repo_mod, "_has_gh_cli", lambda: True)
    monkeypatch.setattr(repo_mod, "_is_dirty_worktree", lambda p: False)
    monkeypatch.setattr(repo_mod, "_is_shallow_repo", lambda p: True)
    shas = iter(["aaa1111", "bbb2222"])
    monkeypatch.setattr(repo_mod, "_get_head_short_sha", lambda p: next(shas))

    calls: list[list[str]] = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        calls.append(cmd)
        if cmd[:3] == ["gh", "repo", "sync"]:
            return subprocess.CompletedProcess(cmd, 0, "Synced\n", "")
        if "branch" in cmd and "--show-current" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "18.0\n", "")
        if "remote" in cmd and "get-url" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "git@github.com:ansis-ai/odoo.git\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(repo_mod.subprocess, "run", fake_run)

    result = repo_mod._sync_single_repository(cfg, repo_cfg, None, None)

    assert result["status"] == "ok"
    assert result["mode"] == "gh-sync"
    assert result["detail"] == "aaa1111 → bbb2222"
    assert ["gh", "repo", "sync", "ansis-ai/odoo", "-b", "18.0", "--force"] in calls
    assert any("fetch" in c and "origin" in c and "--depth=1" in c for c in calls)
    assert not any("push" in c for c in calls)


def test_sync_single_repository_refuses_reset_when_not_mirror(tmp_path, monkeypatch):
    local_dir = tmp_path / "custom_repo"
    local_dir.mkdir()
    repo_cfg = GitHubRepoConfig(
        name="custom_repo",
        branch="18.0",
        auto_sync=True,
        mirror=False,
        local_path=str(local_dir),
        upstream_url="git@github.com:odoo/odoo.git",
    )
    cfg = _make_config([repo_cfg])

    monkeypatch.setattr(repo_mod, "_has_gh_cli", lambda: True)
    monkeypatch.setattr(repo_mod, "_is_dirty_worktree", lambda p: False)
    monkeypatch.setattr(repo_mod, "_is_shallow_repo", lambda p: False)
    monkeypatch.setattr(repo_mod, "_get_head_short_sha", lambda p: "aaa1111")

    calls: list[list[str]] = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        calls.append(cmd)
        if cmd[:3] == ["gh", "repo", "sync"]:
            assert "--force" not in cmd
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "branch" in cmd and "--show-current" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "18.0\n", "")
        if "remote" in cmd and "get-url" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "git@github.com:ansis-ai/odoo.git\n", "")
        if "merge" in cmd and "--ff-only" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: Not possible to fast-forward, aborting.")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(repo_mod.subprocess, "run", fake_run)

    result = repo_mod._sync_single_repository(cfg, repo_cfg, None, None)

    assert result["status"] == "error"
    assert "cannot fast-forward" in result["detail"]
    assert not any("reset" in c for c in calls)


def test_sync_single_repository_skips_dirty_worktree(tmp_path, monkeypatch):
    local_dir = tmp_path / "dirty_repo"
    local_dir.mkdir()
    repo_cfg = GitHubRepoConfig(
        name="dirty_repo",
        branch="18.0",
        auto_sync=True,
        mirror=True,
        local_path=str(local_dir),
        upstream_url="git@github.com:odoo/odoo.git",
    )
    cfg = _make_config([repo_cfg])

    monkeypatch.setattr(repo_mod, "_is_dirty_worktree", lambda p: True)

    calls: list[list[str]] = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        calls.append(cmd)
        if "branch" in cmd and "--show-current" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "18.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(repo_mod.subprocess, "run", fake_run)

    result = repo_mod._sync_single_repository(cfg, repo_cfg, None, None)

    assert result["status"] == "skipped"
    assert "dirty tracked files" in result["detail"]
    assert not any("fetch" in c or "reset" in c or "push" in c or "gh" in c for c in calls)


def test_sync_single_repository_local_fallback_respects_mirror_flag(tmp_path, monkeypatch):
    local_dir = tmp_path / "fallback_repo"
    local_dir.mkdir()

    def _run_with_mirror(mirror_flag: bool):
        repo_cfg = GitHubRepoConfig(
            name="fallback_repo",
            branch="18.0",
            auto_sync=True,
            mirror=mirror_flag,
            local_path=str(local_dir),
            upstream_url="git@github.com:odoo/odoo.git",
        )
        cfg = _make_config([repo_cfg])
        calls: list[list[str]] = []

        def fake_run(cmd, capture_output=True, text=True, timeout=None):
            calls.append(cmd)
            if "branch" in cmd and "--show-current" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "18.0\n", "")
            if "remote" in cmd and "get-url" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "git@github.com:ansis-ai/odoo.git\n", "")
            if "merge" in cmd and "--ff-only" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "fatal: refusing to merge unrelated histories")
            if "push" in cmd and "--force" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "! [rejected] non-fast-forward")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(repo_mod, "_has_gh_cli", lambda: False)
        monkeypatch.setattr(repo_mod, "_is_dirty_worktree", lambda p: False)
        monkeypatch.setattr(repo_mod, "_get_head_short_sha", lambda p: "1111111")
        monkeypatch.setattr(repo_mod.subprocess, "run", fake_run)
        return repo_mod._sync_single_repository(cfg, repo_cfg, None, None), calls

    res_non_mirror, calls_non_mirror = _run_with_mirror(False)
    assert res_non_mirror["status"] == "error"
    assert "cannot fast-forward" in res_non_mirror["detail"]
    assert not any("reset" in c for c in calls_non_mirror)

    res_mirror, calls_mirror = _run_with_mirror(True)
    assert res_mirror["status"] == "ok"
    assert any("reset" in c and "--hard" in c for c in calls_mirror)
    assert any("push" in c and "--force" in c for c in calls_mirror)


def test_sync_repositories_parallel_and_exits_on_error(monkeypatch):
    r1 = GitHubRepoConfig(name="r1", branch="18.0", auto_sync=True, mirror=True, local_path="/tmp/r1")
    r2 = GitHubRepoConfig(name="r2", branch="19.0", auto_sync=True, mirror=True, local_path="/tmp/r2")
    cfg = _make_config([r1, r2])

    seen = []

    def fake_single(config, repo, target_dir, github_user, dry_run=False, gh_locks=None, gh_locks_guard=None):
        seen.append(repo.name)
        if repo.name == "r2":
            return repo_mod._sync_result(repo.name, repo.branch, "gh-sync", "error", "boom")
        return repo_mod._sync_result(repo.name, repo.branch, "gh-sync", "ok", "already up-to-date")

    monkeypatch.setattr(repo_mod, "_sync_single_repository", fake_single)
    monkeypatch.setattr(repo_mod, "console", MagicMock())

    with pytest.raises(typer.Exit) as exc_info:
        repo_mod._sync_repositories(cfg, None, None, None, workers=2, dry_run=False)

    assert exc_info.value.exit_code == 1
    assert set(seen) == {"r1", "r2"}


def test_discover_and_sync_discovered_repos(tmp_path, monkeypatch):
    # Clean repo at depth 2
    clean_repo = _init_git_repo(tmp_path / "ansis" / "base_platform", branch="18.0")
    # Nested .git inside an existing repo must NOT be treated as a separate repo
    nested_ignored = clean_repo / "sub_module" / ".git"
    nested_ignored.mkdir(parents=True)

    # Dirty repo at depth 2
    dirty_repo = _init_git_repo(tmp_path / "customers" / "sg_ansis", branch="18.0")
    (dirty_repo / "README.md").write_text("dirty edit\n", encoding="utf-8")

    # Detached HEAD repo at depth 1
    detached_repo = _init_git_repo(tmp_path / "moneta_wealth", branch="18.0")
    head_sha = _git(detached_repo, "rev-parse", "HEAD").stdout.strip()
    _git(detached_repo, "checkout", "--detach", head_sha)

    # Depth 4 (beyond max_depth=3) should not be discovered
    _init_git_repo(tmp_path / "a" / "b" / "c" / "too_deep", branch="18.0")

    discovered = repo_mod._discover_git_repos(tmp_path, max_depth=3)
    assert discovered == sorted([clean_repo, dirty_repo, detached_repo])

    captured_results = []
    monkeypatch.setattr(
        repo_mod,
        "_render_sync_summary",
        lambda title, results: captured_results.extend(results) or False,
    )
    monkeypatch.setattr(repo_mod, "console", MagicMock())

    repo_mod._sync_discovered_repos(tmp_path, workers=2, dry_run=True)

    by_name = {r["name"]: r for r in captured_results}
    assert by_name["ansis/base_platform"]["status"] == "dry-run"
    assert by_name["customers/sg_ansis"]["status"] == "skipped"
    assert by_name["customers/sg_ansis"]["detail"] == "dirty tracked files"
    assert by_name["moneta_wealth"]["status"] == "skipped"
    assert by_name["moneta_wealth"]["detail"] == "detached HEAD"
