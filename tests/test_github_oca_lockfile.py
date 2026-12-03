from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import typer
import yaml
from typer.testing import CliRunner

from cstation.commands.github import repo as repo_mod
from cstation.main import app


runner = CliRunner()


def _run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _create_bare_repo_with_modules(
    tmp_path: Path,
    repo_name: str,
    branch: str = "18.0",
    modules: dict[str, str] | None = None,
) -> tuple[Path, Path, str]:
    """Create a local bare repo + working checkout with initial commit, returning (bare, work, sha1)."""
    modules = modules or {"mod_a": "v1", "mod_unused": "unused_v1"}
    bare = tmp_path / f"{repo_name}.git"
    work = tmp_path / f"{repo_name}_work"
    subprocess.run(["git", "init", "--bare", "-b", branch, str(bare)], capture_output=True, text=True, check=True)
    subprocess.run(["git", "clone", str(bare), str(work)], capture_output=True, text=True, check=True)
    _run_git(work, "config", "user.email", "test@example.com")
    _run_git(work, "config", "user.name", "Test User")

    for mod_name, content in modules.items():
        mod_dir = work / mod_name
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "__manifest__.py").write_text(f"{{'version': '{content}'}}\n", encoding="utf-8")

    _run_git(work, "add", ".")
    _run_git(work, "commit", "-m", "initial modules")
    _run_git(work, "push", "origin", branch)
    sha1 = _run_git(work, "rev-parse", "HEAD")
    return bare, work, sha1


def _commit_module_update(work: Path, branch: str, mod_name: str, content: str) -> str:
    """Commit an update to a module in `work`, push to `origin`, and return the new commit SHA."""
    mod_dir = work / mod_name
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / "__manifest__.py").write_text(f"{{'version': '{content}'}}\n", encoding="utf-8")
    _run_git(work, "add", ".")
    _run_git(work, "commit", "-m", f"update {mod_name} to {content}")
    _run_git(work, "push", "origin", branch)
    return _run_git(work, "rev-parse", "HEAD")


def _write_oca_config(config_path: Path, repos: list[dict]) -> Path:
    payload = {
        "github": {
            "username": "testuser",
            "default_clone_method": "https",
            "default_directory": str(config_path.parent / "dest"),
        },
        "repositories": repos,
    }
    config_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return config_path


def test_default_lockfile_path_derivation():
    assert repo_mod._default_lockfile_path("/etc/cstation/18.0.oca.yml") == Path("/etc/cstation/18.0.oca.lock.yml")
    assert repo_mod._default_lockfile_path("/etc/cstation/18.0.oca.yaml") == Path("/etc/cstation/18.0.oca.lock.yml")
    assert repo_mod._default_lockfile_path("/etc/cstation/18.0.oca.YML") == Path("/etc/cstation/18.0.oca.lock.yml")
    assert repo_mod._default_lockfile_path("/etc/cstation/oca_repos.conf") == Path(
        "/etc/cstation/oca_repos.conf.lock.yml"
    )
    assert repo_mod._default_lockfile_path("/etc/cstation/oca_repos") == Path("/etc/cstation/oca_repos.lock.yml")


def test_lockfile_load_missing_and_save_merges_and_sorts(tmp_path):
    lock_path = tmp_path / "18.0.oca.lock.yml"
    assert repo_mod._load_oca_lockfile(lock_path) == {}

    repo_mod._save_oca_lockfile(
        lock_path,
        "/tmp/configs/18.0.oca.yml",
        {
            "zeta": {
                "url": "https://example.com/zeta.git",
                "branch": "18.0",
                "commit": "1" * 40,
                "includes": ["z_mod"],
            },
            "alpha": {
                "url": "https://example.com/alpha.git",
                "branch": "18.0",
                "commit": "2" * 40,
                "includes": ["a_mod"],
            },
        },
    )

    # Second save with only one repo must preserve untouched 'alpha' and update 'zeta'
    repo_mod._save_oca_lockfile(
        lock_path,
        "/tmp/configs/18.0.oca.yml",
        {
            "zeta": {
                "url": "https://example.com/zeta.git",
                "branch": "18.0",
                "commit": "3" * 40,
                "includes": ["z_mod", "z_extra"],
            },
            "beta": {
                "url": "https://example.com/beta.git",
                "branch": "18.0",
                "commit": "4" * 40,
                "includes": ["b_mod"],
            },
        },
    )

    loaded = repo_mod._load_oca_lockfile(lock_path)
    assert loaded["version"] == 1
    assert loaded["config_file"] == "18.0.oca.yml"
    assert loaded["updated_at"].endswith("Z")
    assert list(loaded["repositories"].keys()) == ["alpha", "beta", "zeta"]
    assert loaded["repositories"]["alpha"]["commit"] == "2" * 40
    assert loaded["repositories"]["zeta"]["commit"] == "3" * 40
    assert loaded["repositories"]["zeta"]["includes"] == ["z_mod", "z_extra"]


def test_normal_selective_clone_writes_lockfile_with_resolved_sha(tmp_path):
    bare_a, _, sha_a = _create_bare_repo_with_modules(
        tmp_path, "repo_a", branch="18.0", modules={"mod_a": "18.0.1", "mod_skip": "skip"}
    )
    bare_b, _, sha_b = _create_bare_repo_with_modules(
        tmp_path, "repo_b", branch="18.0", modules={"mod_b": "18.0.2"}
    )
    dest = tmp_path / "addons"
    cfg_path = _write_oca_config(
        tmp_path / "18.0.oca.yml",
        [
            {
                "name": "repo_b",
                "url": bare_b.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["mod_b"],
            },
            {
                "name": "repo_a",
                "url": bare_a.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["mod_a"],
            },
        ],
    )

    res = runner.invoke(app, ["github", "repo", "clone", "-c", str(cfg_path)])
    assert res.exit_code == 0, res.output

    assert (dest / "mod_a" / "__manifest__.py").read_text(encoding="utf-8") == "{'version': '18.0.1'}\n"
    assert (dest / "mod_b" / "__manifest__.py").read_text(encoding="utf-8") == "{'version': '18.0.2'}\n"
    assert not (dest / "mod_skip").exists()

    lock_path = tmp_path / "18.0.oca.lock.yml"
    assert lock_path.exists()
    lock_data = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    assert lock_data["version"] == 1
    assert lock_data["config_file"] == "18.0.oca.yml"
    assert list(lock_data["repositories"].keys()) == ["repo_a", "repo_b"]
    assert lock_data["repositories"]["repo_a"]["commit"] == sha_a
    assert lock_data["repositories"]["repo_b"]["commit"] == sha_b
    assert lock_data["repositories"]["repo_a"]["includes"] == ["mod_a"]


def test_frozen_clones_exact_pinned_sha_even_after_branch_advances(tmp_path):
    bare, work, sha1 = _create_bare_repo_with_modules(
        tmp_path, "oca_queue", branch="18.0", modules={"queue_job": "18.0.1", "other_mod": "other"}
    )
    dest = tmp_path / "addons"
    cfg_path = _write_oca_config(
        tmp_path / "18.0.oca.yml",
        [
            {
                "name": "oca_queue",
                "url": bare.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["queue_job"],
            }
        ],
    )

    # Initial normal clone locks sha1
    first = runner.invoke(app, ["github", "repo", "clone", "-c", str(cfg_path)])
    assert first.exit_code == 0, first.output
    lock_path = tmp_path / "18.0.oca.lock.yml"
    lock_before = lock_path.read_text(encoding="utf-8")

    # Advance branch on bare remote to sha2
    sha2 = _commit_module_update(work, "18.0", "queue_job", "18.0.2-breaking")
    assert sha2 != sha1

    # Remove installed module to prove frozen clone re-fetches sha1 cleanly
    for p in (dest / "queue_job").rglob("*"):
        if p.is_file():
            p.unlink()

    frozen_res = runner.invoke(app, ["github", "repo", "clone", "-c", str(cfg_path), "--frozen"])
    assert frozen_res.exit_code == 0, frozen_res.output
    assert (dest / "queue_job" / "__manifest__.py").read_text(encoding="utf-8") == "{'version': '18.0.1'}\n"
    assert not (dest / "other_mod").exists()
    # Frozen mode must never overwrite the lockfile
    assert lock_path.read_text(encoding="utf-8") == lock_before


def test_frozen_fails_cleanly_when_lockfile_or_repo_entry_missing(tmp_path):
    bare, _, sha1 = _create_bare_repo_with_modules(tmp_path, "oca_rep", branch="18.0", modules={"rep_mod": "1.0"})
    dest = tmp_path / "addons"
    cfg_path = _write_oca_config(
        tmp_path / "18.0.oca.yml",
        [
            {
                "name": "oca_rep",
                "url": bare.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["rep_mod"],
            }
        ],
    )

    # 1. Missing lockfile
    missing_lock_res = runner.invoke(app, ["github", "repo", "clone", "-c", str(cfg_path), "--frozen"])
    assert missing_lock_res.exit_code == 1
    assert "not found" in missing_lock_res.output.lower()

    # 2. Lockfile exists, but repo entry is missing
    custom_lock = tmp_path / "custom.lock.yml"
    repo_mod._save_oca_lockfile(
        custom_lock,
        str(cfg_path),
        {
            "unrelated_repo": {
                "url": bare.as_uri(),
                "branch": "18.0",
                "commit": sha1,
                "includes": ["rep_mod"],
            }
        },
    )
    missing_repo_res = runner.invoke(
        app,
        ["github", "repo", "clone", "-c", str(cfg_path), "--frozen", "--lockfile", str(custom_lock)],
    )
    assert missing_repo_res.exit_code == 1
    assert "oca_rep" in missing_repo_res.output

    # 3. Direct helper call with frozen=True and no pinned_commit fails cleanly with typer.Exit(1)
    cfg = repo_mod._load_github_config(str(cfg_path))
    with pytest.raises(typer.Exit) as exc_info:
        repo_mod._clone_repository_selective(cfg, cfg.repositories[0], None, None, pinned_commit=None, frozen=True)
    assert exc_info.value.exit_code == 1


def test_no_lock_skips_lockfile_creation(tmp_path):
    bare, _, _ = _create_bare_repo_with_modules(tmp_path, "oca_nolock", branch="18.0", modules={"nl_mod": "1.0"})
    dest = tmp_path / "addons"
    cfg_path = _write_oca_config(
        tmp_path / "18.0.oca.yml",
        [
            {
                "name": "oca_nolock",
                "url": bare.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["nl_mod"],
            }
        ],
    )

    res = runner.invoke(app, ["github", "repo", "clone", "-c", str(cfg_path), "--no-lock"])
    assert res.exit_code == 0, res.output
    assert (dest / "nl_mod" / "__manifest__.py").read_text(encoding="utf-8") == "{'version': '1.0'}\n"
    assert not (tmp_path / "18.0.oca.lock.yml").exists()


def test_frozen_single_repo_clone_with_custom_lockfile(tmp_path):
    bare_a, work_a, sha_a1 = _create_bare_repo_with_modules(tmp_path, "repo_a", branch="18.0", modules={"mod_a": "a1"})
    bare_b, _, _ = _create_bare_repo_with_modules(tmp_path, "repo_b", branch="18.0", modules={"mod_b": "b1"})
    dest = tmp_path / "addons"
    cfg_path = _write_oca_config(
        tmp_path / "18.0.oca.yml",
        [
            {
                "name": "repo_a",
                "url": bare_a.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["mod_a"],
            },
            {
                "name": "repo_b",
                "url": bare_b.as_uri(),
                "branch": "18.0",
                "local_path": str(dest),
                "includes": ["mod_b"],
            },
        ],
    )
    custom_lock = tmp_path / "pinned.lock.yml"

    # Clone all into custom lockfile, then clone only repo_a frozen after advancing repo_a
    res1 = runner.invoke(app, ["github", "repo", "clone", "-c", str(cfg_path), "--lockfile", str(custom_lock)])
    assert res1.exit_code == 0, res1.output

    _commit_module_update(work_a, "18.0", "mod_a", "a2")
    res2 = runner.invoke(
        app,
        ["github", "repo", "clone", "repo_a", "-c", str(cfg_path), "--frozen", "--lockfile", str(custom_lock)],
    )
    assert res2.exit_code == 0, res2.output
    assert (dest / "mod_a" / "__manifest__.py").read_text(encoding="utf-8") == "{'version': 'a1'}\n"
    loaded = yaml.safe_load(custom_lock.read_text(encoding="utf-8"))
    assert loaded["repositories"]["repo_a"]["commit"] == sha_a1
