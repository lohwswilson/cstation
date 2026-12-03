#!/usr/bin/env python3
"""
GitHub repository management commands
"""

import os
import re
import subprocess
import tempfile
import threading
import shutil
import typer
import yaml
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from pydantic import ValidationError

from cstation.models import GitHubConfig, GitHubRepoConfig

console = Console()

DEFAULT_CONFIG_PATH = str(Path.home() / ".config" / "cstation" / "github" / "odoo_repos.sync.yml")

repo_app = typer.Typer(
    name="repo",
    help="Manage & update OCA / Odoo modules: fast blobless sparse clone, upstream sync, and listings",
    invoke_without_command=True,
)


@repo_app.command("list")
def repo_list(
    config_file: Optional[str] = typer.Option(
        DEFAULT_CONFIG_PATH, "-c", "--config", help="GitHub repositories configuration file"
    ),
):
    """List configured OCA and Odoo repositories with their included modules."""
    config = _load_github_config(config_file or DEFAULT_CONFIG_PATH)
    _list_repositories(config)


@repo_app.command("sync")
def repo_sync(
    repo_name: Optional[str] = typer.Argument(
        None, help="Repository name to sync (optional, syncs all auto_sync repos by default)"
    ),
    config_file: Optional[str] = typer.Option(
        DEFAULT_CONFIG_PATH, "-c", "--config", help="GitHub repositories configuration file"
    ),
    target_dir: Optional[str] = typer.Option(
        None, "-d", "--directory", help="Target directory for cloning if not present"
    ),
    user: Optional[str] = typer.Option(None, "-u", "--user", help="GitHub username (uses config if not provided)"),
    workers: int = typer.Option(5, "-w", "--workers", min=1, max=16, help="Max parallel worker threads"),
    scan_dir: Optional[str] = typer.Option(
        None,
        "--scan-dir",
        help="Auto-discover and fast-forward pull nested git repos under this directory (skips dirty trees)",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Show planned sync actions without modifying repositories"
    ),
):
    """Sync OCA & Odoo repositories (server-side gh fork sync, parallel git fetch, or --scan-dir)."""
    if scan_dir:
        _sync_discovered_repos(Path(scan_dir), workers=workers, dry_run=dry_run)
        return
    config = _load_github_config(config_file or DEFAULT_CONFIG_PATH)
    _sync_repositories(config, repo_name, target_dir, user, workers=workers, dry_run=dry_run)


@repo_app.command("clone")
def repo_clone(
    repo_name: Optional[str] = typer.Argument(
        None, help="Repository name to clone (optional, interactive selection by default)"
    ),
    config_file: Optional[str] = typer.Option(
        DEFAULT_CONFIG_PATH, "-c", "--config", help="GitHub repositories configuration file"
    ),
    target_dir: Optional[str] = typer.Option(None, "-d", "--directory", help="Target directory for cloning"),
    user: Optional[str] = typer.Option(None, "-u", "--user", help="GitHub username (uses config if not provided)"),
    frozen: bool = typer.Option(
        False,
        "--frozen",
        help="Install exact commit SHAs pinned in the OCA lockfile instead of floating branch heads",
    ),
    lockfile: Optional[str] = typer.Option(
        None,
        "-l",
        "--lockfile",
        help="Path to OCA lockfile (defaults to <config>.lock.yml)",
    ),
    no_lock: bool = typer.Option(
        False,
        "--no-lock",
        help="Skip reading and writing the OCA lockfile",
    ),
):
    """Clone & update OCA and Odoo modules using fast blobless sparse-checkout (--filter=blob:none)."""
    effective_config = config_file or DEFAULT_CONFIG_PATH
    config = _load_github_config(effective_config)
    _clone_selective_repositories(
        config,
        repo_name,
        target_dir,
        user,
        config_file=effective_config,
        frozen=frozen,
        lockfile=lockfile,
        no_lock=no_lock,
    )


@repo_app.callback()
def repo_callback(ctx: typer.Context):
    """Manage and update OCA / Odoo module repositories: list, clone, sync configurations"""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit(0)


def manage_repo(
    ctx: typer.Context,
    action: Optional[str] = typer.Argument(None, help="Action: list, sync, clone"),
    repo_name: Optional[str] = typer.Argument(None, help="Repository name (for sync/clone action)"),
    config_file: Optional[str] = typer.Option(
        DEFAULT_CONFIG_PATH, "-c", "--config", help="GitHub repositories configuration file"
    ),
    target_dir: Optional[str] = typer.Option(
        None, "-d", "--directory", help="Target directory for cloning (default: current directory)"
    ),
    github_user: Optional[str] = typer.Option(
        None, "-u", "--user", help="GitHub username (will use config if not provided)"
    ),
    frozen: bool = False,
    lockfile: Optional[str] = None,
    no_lock: bool = False,
):
    """Manage and update OCA / Odoo module repositories: list, clone, sync configurations"""
    if action is None:
        console.print(ctx.get_help())
        raise typer.Exit(0)

    if action not in ["list", "sync", "clone"]:
        console.print(f"[red]Invalid action: {action}[/red]")
        console.print("[yellow]Available actions: list, sync, clone[/yellow]")
        raise typer.Exit(1)

    effective_config = config_file or DEFAULT_CONFIG_PATH
    config = _load_github_config(effective_config)

    if action == "list":
        _list_repositories(config)
    elif action == "sync":
        _sync_repositories(config, repo_name, target_dir, github_user)
    elif action == "clone":
        _clone_selective_repositories(
            config,
            repo_name,
            target_dir,
            github_user,
            config_file=effective_config,
            frozen=frozen,
            lockfile=lockfile,
            no_lock=no_lock,
        )


def _load_github_config(config_file: str) -> GitHubConfig:
    """Load GitHub configuration from file and validate with Pydantic"""
    file_path = Path(config_file)
    if not file_path.exists():
        console.print(f"[red]✗[/red] Configuration file not found: {config_file}")
        console.print("[yellow]Run 'cstation github repo config' to create it[/yellow]")
        raise typer.Exit(1)

    try:
        with file_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not isinstance(data, dict):
            console.print(f"[red]✗[/red] Invalid {config_file}: expected mapping")
            raise typer.Exit(1)

        return GitHubConfig(**data)
    except ValidationError as e:
        console.print(f"[red]✗[/red] Schema validation failed for {config_file}:")
        for error in e.errors():
            loc = ".".join(str(l) for l in error["loc"])
            msg = error["msg"]
            console.print(f"  - [bold]{loc}[/bold]: {msg}")
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]✗[/red] Failed to load configuration: {e}")
        raise typer.Exit(1)


def _list_repositories(config: GitHubConfig):
    """List configured repositories"""

    github_config = config.github
    repositories = config.repositories

    console.print(
        Panel.fit(
            f"[bold]GitHub Repositories[/bold]\n"
            f"Username: {github_config.username}\n"
            f"Default Method: {github_config.default_clone_method}\n"
            f"Default Directory: {github_config.default_directory}",
            title="GitHub Configuration",
            border_style="blue",
        )
    )

    if not repositories:
        console.print("[yellow]No repositories configured[/yellow]")
        return

    table = Table(title="Configured Repositories")
    table.add_column("Name", style="cyan")
    table.add_column("Description", style="white")
    table.add_column("Branch", style="magenta")
    table.add_column("Category", style="green")
    table.add_column("Auto Sync", style="yellow")
    table.add_column("Mirror", style="yellow")
    table.add_column("Local Path", style="blue")

    for repo in repositories:
        desc = repo.description
        table.add_row(
            repo.name,
            desc[:40] + "..." if len(desc) > 40 else desc,
            repo.branch,
            repo.category,
            "Yes" if repo.auto_sync else "No",
            "Yes" if repo.mirror else "No",
            repo.local_path,
        )

    console.print(table)


def _clone_repository(config: GitHubConfig, repo_name: str, target_dir: Optional[str], github_user: Optional[str]):
    """Clone a specific repository"""

    github_config = config.github
    repositories = config.repositories

    # Find repository configuration
    repo_config = next((r for r in repositories if r.name == repo_name), None)

    if not repo_config:
        console.print(f"[red]Repository '{repo_name}' not found in configuration[/red]")
        console.print("[yellow]Available repositories:[/yellow]")
        for repo in repositories:
            console.print(f"  - {repo.name}")
        raise typer.Exit(1)

    # Determine clone method and URL
    clone_method = repo_config.clone_method
    username = github_user or github_config.username
    organization = github_config.organization or username

    # Use fork_url if available, otherwise construct URL
    if repo_config.fork_url:
        clone_url = repo_config.fork_url
    elif repo_config.upstream_url and clone_method == "https":
        clone_url = repo_config.upstream_url
    elif repo_config.url:
        clone_url = repo_config.url
    else:
        if not username:
            console.print("[red]GitHub username not configured[/red]")
            raise typer.Exit(1)

        if clone_method == "ssh":
            clone_url = f"git@github.com:{organization}/{repo_name}.git"
        else:
            clone_url = f"https://github.com/{organization}/{repo_name}.git"

    # Determine target directory
    if target_dir:
        local_path = os.path.join(target_dir, repo_name)
    else:
        local_path = repo_config.local_path

    console.print(
        Panel.fit(
            f"[bold]Cloning Repository[/bold]\n"
            f"Repository: {repo_name}\n"
            f"Category: {repo_config.category}\n"
            f"Branch: {repo_config.branch}\n"
            f"Clone URL: {clone_url}\n"
            f"Upstream: {repo_config.upstream_url or 'N/A'}\n"
            f"Local Path: {local_path}",
            title="Git Clone",
            border_style="green",
        )
    )

    # Create target directory if it doesn't exist
    os.makedirs(os.path.dirname(local_path), exist_ok=True)

    # Clone repository with specific branch
    try:
        cmd = ["git", "clone", "-b", repo_config.branch, clone_url, local_path]
        result = subprocess.run(cmd, capture_output=True, text=True)

        if result.returncode == 0:
            console.print(f"[green]Repository cloned successfully to: {local_path}[/green]")
        else:
            console.print("[red]Failed to clone repository:[/red]")
            console.print(result.stderr)
            raise typer.Exit(1)
    except FileNotFoundError:
        console.print("[red]git command not found. Please install Git.[/red]")
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]Error cloning repository: {e}[/red]")
        raise typer.Exit(1)


def _clean_stale_git_locks(local_path: str) -> None:
    """Clean up stale .git/*.lock files (e.g. from previous crashed or timed-out processes)."""
    git_dir = Path(local_path) / ".git"
    if not git_dir.exists():
        return
    for lock_file in git_dir.glob("**/*.lock"):
        if lock_file.is_file():
            try:
                lock_file.unlink()
                console.print(f"[dim]  Cleaned stale git lock: {lock_file.name}[/dim]")
            except Exception:
                pass


def _parse_github_slug(remote_url: Optional[str]) -> Optional[str]:
    """Extract 'owner/repo' slug from a GitHub SSH or HTTPS URL, or None for non-GitHub remotes."""
    if not remote_url:
        return None
    url = remote_url.strip().rstrip("/")
    match = re.match(
        r"^(?:git@github\.com:|ssh://git@github\.com/|https?://(?:[^@/]+@)?github\.com/)([^/]+/[^/]+)$",
        url,
    )
    if not match:
        return None
    slug = match.group(1)
    if slug.endswith(".git"):
        slug = slug[:-4]
    return slug or None


def _has_gh_cli() -> bool:
    """Return True if the GitHub CLI (`gh`) is available in PATH."""
    return shutil.which("gh") is not None


def _run_git(local_path: str, args: list[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    """Execute a git command inside `local_path` with captured text output."""
    return subprocess.run(
        ["git", "-C", local_path, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _is_dirty_worktree(local_path: str) -> bool:
    """Return True if the repo has modified/staged tracked files (ignores untracked files)."""
    res = _run_git(local_path, ["status", "--porcelain", "--untracked-files=no"])
    return res.returncode == 0 and bool(res.stdout.strip())


def _get_head_short_sha(local_path: str) -> str:
    """Return short HEAD SHA for `local_path`, or empty string on failure."""
    res = _run_git(local_path, ["rev-parse", "--short", "HEAD"])
    return res.stdout.strip() if res.returncode == 0 else ""


def _is_shallow_repo(local_path: str) -> bool:
    """Return True if `local_path` is a shallow git repository."""
    res = _run_git(local_path, ["rev-parse", "--is-shallow-repository"])
    return res.returncode == 0 and res.stdout.strip() == "true"


def _discover_git_repos(scan_dir: Path, max_depth: int = 3) -> list[Path]:
    """Discover nested git repositories under `scan_dir` up to `max_depth` levels."""
    ignored = {".venv", "node_modules", "__pycache__", ".git"}
    discovered: list[Path] = []

    def _walk(current: Path, depth: int) -> None:
        if (current / ".git").exists():
            discovered.append(current)
            return
        if depth >= max_depth:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink() and entry.name not in ignored:
                _walk(entry, depth + 1)

    _walk(scan_dir, 0)
    return sorted(discovered)


def _get_fork_lock(
    origin_slug: str,
    gh_locks: Optional[dict[str, threading.Lock]],
    gh_locks_guard: Optional[threading.Lock],
) -> Optional[threading.Lock]:
    """Get or create a per-slug lock to serialize concurrent `gh repo sync` calls on one fork."""
    if gh_locks is None or gh_locks_guard is None:
        return None
    with gh_locks_guard:
        lock = gh_locks.get(origin_slug)
        if lock is None:
            lock = threading.Lock()
            gh_locks[origin_slug] = lock
        return lock


def _update_worktree_from_ref(local_path: str, ref: str, mirror: bool, source_label: str) -> Optional[str]:
    """Fast-forward `local_path` to `ref`, or hard-reset only if `mirror=True`. Returns error message or None."""
    merge_res = _run_git(local_path, ["merge", "--ff-only", ref])
    if merge_res.returncode == 0:
        return None
    if not mirror:
        return f"cannot fast-forward from {source_label} (set mirror: true or resolve manually)"
    reset_res = _run_git(local_path, ["reset", "--hard", ref])
    if reset_res.returncode == 0:
        return None
    return f"failed to reset to {ref}: {reset_res.stderr.strip()}"


def _sync_result(name: str, branch: str, mode: str, status: str, detail: str) -> dict:
    """Build a normalized sync outcome record."""
    return {"name": name, "branch": branch, "mode": mode, "status": status, "detail": detail}


def _sync_via_gh_fork(
    local_path: str,
    repo: GitHubRepoConfig,
    current_branch: str,
    origin_slug: str,
    before_sha: str,
    gh_locks: Optional[dict[str, threading.Lock]],
    gh_locks_guard: Optional[threading.Lock],
) -> tuple[Optional[dict], Optional[str]]:
    """Attempt server-side `gh repo sync` + local `origin` fetch. Returns (result, fallback_note)."""
    gh_cmd = ["gh", "repo", "sync", origin_slug, "-b", current_branch]
    if repo.mirror:
        gh_cmd.append("--force")

    fork_lock = _get_fork_lock(origin_slug, gh_locks, gh_locks_guard)
    try:
        if fork_lock is not None:
            with fork_lock:
                gh_res = subprocess.run(gh_cmd, capture_output=True, text=True, timeout=60)
        else:
            gh_res = subprocess.run(gh_cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, "gh repo sync timed out"
    except Exception as exc:
        return None, f"gh repo sync failed ({exc})"

    if gh_res.returncode != 0:
        err = (gh_res.stderr or gh_res.stdout or "unknown error").strip().splitlines()[0]
        return None, f"gh fallback ({err})"

    fetch_args = (
        ["fetch", "origin", current_branch, "--depth=1", "--no-tags"]
        if _is_shallow_repo(local_path)
        else ["fetch", "origin", current_branch, "--prune"]
    )
    try:
        fetch_res = _run_git(local_path, fetch_args, timeout=180)
    except subprocess.TimeoutExpired:
        _clean_stale_git_locks(local_path)
        return _sync_result(repo.name, current_branch, "gh-sync", "error", "origin fetch timed out after 180s"), None

    if fetch_res.returncode != 0:
        return _sync_result(repo.name, current_branch, "gh-sync", "error", f"origin fetch failed: {fetch_res.stderr.strip()}"), None

    err = _update_worktree_from_ref(local_path, f"origin/{current_branch}", repo.mirror, "origin")
    if err:
        return _sync_result(repo.name, current_branch, "gh-sync", "error", err), None

    after_sha = _get_head_short_sha(local_path)
    detail = "already up-to-date" if before_sha == after_sha else f"{before_sha} → {after_sha}"
    return _sync_result(repo.name, current_branch, "gh-sync", "ok", detail), None


def _sync_via_local_git(
    local_path: str,
    repo: GitHubRepoConfig,
    current_branch: str,
    before_sha: str,
    fallback_note: Optional[str] = None,
) -> dict:
    """Sync repository locally using git fetch/merge (and push to origin when upstream is configured)."""
    mode = "git-mirror" if repo.mirror else "git-ff"

    if repo.upstream_url:
        check_upstream = _run_git(local_path, ["remote", "get-url", "upstream"])
        if check_upstream.returncode != 0:
            _run_git(local_path, ["remote", "add", "upstream", repo.upstream_url])

        try:
            fetch_up = _run_git(
                local_path,
                ["fetch", "upstream", current_branch, "--depth=1", "--no-tags"],
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            _clean_stale_git_locks(local_path)
            return _sync_result(repo.name, current_branch, mode, "error", "upstream fetch timed out after 300s")

        if fetch_up.returncode != 0:
            return _sync_result(repo.name, current_branch, mode, "error", f"upstream fetch failed: {fetch_up.stderr.strip()}")

        err = _update_worktree_from_ref(local_path, f"upstream/{current_branch}", repo.mirror, "upstream")
        if err:
            return _sync_result(repo.name, current_branch, mode, "error", err)

        push_res = _run_git(local_path, ["push", "origin", current_branch])
        if push_res.returncode != 0:
            stderr_lower = push_res.stderr.lower()
            if "up-to-date" in stderr_lower:
                pass
            elif "non-fast-forward" in stderr_lower and repo.mirror:
                force_push = _run_git(local_path, ["push", "origin", current_branch, "--force"])
                if force_push.returncode != 0:
                    return _sync_result(
                        repo.name, current_branch, mode, "error", f"force push failed: {force_push.stderr.strip()}"
                    )
            else:
                return _sync_result(repo.name, current_branch, mode, "error", f"push failed: {push_res.stderr.strip()}")
    else:
        try:
            fetch_orig = _run_git(local_path, ["fetch", "origin", "--prune"], timeout=180)
        except subprocess.TimeoutExpired:
            _clean_stale_git_locks(local_path)
            return _sync_result(repo.name, current_branch, mode, "error", "origin fetch timed out after 180s")

        if fetch_orig.returncode != 0:
            return _sync_result(repo.name, current_branch, mode, "error", f"origin fetch failed: {fetch_orig.stderr.strip()}")

        err = _update_worktree_from_ref(local_path, f"origin/{current_branch}", False, "origin")
        if err:
            return _sync_result(repo.name, current_branch, mode, "error", err)

    after_sha = _get_head_short_sha(local_path)
    detail = "already up-to-date" if before_sha == after_sha else f"{before_sha} → {after_sha}"
    if fallback_note:
        detail = f"{detail} ({fallback_note})"
    return _sync_result(repo.name, current_branch, mode, "ok", detail)


def _sync_single_repository(
    config: GitHubConfig,
    repo: GitHubRepoConfig,
    target_dir: Optional[str],
    github_user: Optional[str],
    dry_run: bool = False,
    gh_locks: Optional[dict[str, threading.Lock]] = None,
    gh_locks_guard: Optional[threading.Lock] = None,
) -> dict:
    """Sync a single configured repository, returning an outcome dict."""
    r_name = repo.name
    local_path = repo.local_path
    if target_dir and not os.path.exists(local_path):
        candidate = os.path.join(target_dir, r_name)
        if os.path.exists(candidate):
            local_path = candidate

    if not os.path.exists(local_path):
        if dry_run:
            dest = os.path.join(target_dir, r_name) if target_dir else local_path
            return _sync_result(r_name, repo.branch, "clone", "dry-run", f"would clone to {dest}")
        try:
            _clone_repository(config, r_name, target_dir, github_user)
            return _sync_result(r_name, repo.branch, "clone", "ok", f"cloned to {local_path}")
        except typer.Exit:
            return _sync_result(r_name, repo.branch, "clone", "error", "clone failed")
        except Exception as exc:
            return _sync_result(r_name, repo.branch, "clone", "error", f"clone error: {exc}")

    try:
        branch_res = _run_git(local_path, ["branch", "--show-current"])
        current_branch = (branch_res.stdout.strip() if branch_res.returncode == 0 else "") or repo.branch

        if _is_dirty_worktree(local_path):
            mode = "mirror" if repo.mirror else "ff-only"
            return _sync_result(r_name, current_branch, mode, "skipped", "dirty tracked files (commit or stash first)")

        origin_res = _run_git(local_path, ["remote", "get-url", "origin"])
        origin_url = origin_res.stdout.strip() if origin_res.returncode == 0 else None
        origin_slug = _parse_github_slug(origin_url)
        upstream_slug = _parse_github_slug(repo.upstream_url)
        use_gh_sync = bool(repo.upstream_url and origin_slug and origin_slug != upstream_slug and _has_gh_cli())

        if dry_run:
            if use_gh_sync:
                mode = "gh-fork+mirror" if repo.mirror else "gh-fork+ff"
                force_flag = " --force" if repo.mirror else ""
                detail = f"would run `gh repo sync {origin_slug} -b {current_branch}{force_flag}` + git fetch origin"
            else:
                mode = "git+mirror" if repo.mirror else "git+ff"
                source = repo.upstream_url or "origin"
                detail = f"would git fetch & sync from {source} ({current_branch})"
            return _sync_result(r_name, current_branch, mode, "dry-run", detail)

        _clean_stale_git_locks(local_path)
        before_sha = _get_head_short_sha(local_path)

        fallback_note = None
        if use_gh_sync and origin_slug:
            gh_result, fallback_note = _sync_via_gh_fork(
                local_path, repo, current_branch, origin_slug, before_sha, gh_locks, gh_locks_guard
            )
            if gh_result is not None:
                return gh_result

        return _sync_via_local_git(local_path, repo, current_branch, before_sha, fallback_note=fallback_note)
    except Exception as exc:
        return _sync_result(r_name, repo.branch, "sync", "error", str(exc))


def _render_sync_summary(title: str, results: list[dict]) -> bool:
    """Render a Rich summary table of sync results and return True if any errored."""
    status_styles = {
        "ok": "[green]ok[/green]",
        "skipped": "[yellow]skipped[/yellow]",
        "dry-run": "[cyan]dry-run[/cyan]",
        "error": "[red]error[/red]",
    }
    table = Table(title=title)
    table.add_column("Repository", style="cyan")
    table.add_column("Branch", style="magenta")
    table.add_column("Mode", style="white")
    table.add_column("Status")
    table.add_column("Details", style="dim")

    has_errors = False
    for res in results:
        if res["status"] == "error":
            has_errors = True
        table.add_row(
            res["name"],
            res["branch"],
            res["mode"],
            status_styles.get(res["status"], res["status"]),
            res["detail"],
        )

    console.print(table)
    return has_errors


def _sync_repositories(
    config: GitHubConfig,
    repo_name: Optional[str],
    target_dir: Optional[str],
    github_user: Optional[str],
    workers: int = 5,
    dry_run: bool = False,
):
    """Sync configured repositories in parallel (server-side gh fork sync when applicable)."""
    repositories = config.repositories

    if repo_name:
        repos_to_sync = [repo for repo in repositories if repo.name == repo_name]
        if not repos_to_sync:
            console.print(f"[red]Repository '{repo_name}' not found in configuration[/red]")
            raise typer.Exit(1)
    else:
        repos_to_sync = [repo for repo in repositories if repo.auto_sync]

    if not repos_to_sync:
        console.print("[yellow]No repositories to sync[/yellow]")
        return

    action_label = "Dry-run syncing" if dry_run else "Syncing"
    console.print(f"[blue]{action_label} {len(repos_to_sync)} repositories (workers={min(len(repos_to_sync), workers)})...[/blue]")

    gh_locks: dict[str, threading.Lock] = {}
    gh_locks_guard = threading.Lock()
    results_by_idx: dict[int, dict] = {}

    if len(repos_to_sync) == 1 or workers <= 1:
        for idx, repo in enumerate(repos_to_sync):
            results_by_idx[idx] = _sync_single_repository(
                config, repo, target_dir, github_user, dry_run=dry_run, gh_locks=gh_locks, gh_locks_guard=gh_locks_guard
            )
    else:
        max_workers = min(len(repos_to_sync), workers)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    _sync_single_repository,
                    config,
                    repo,
                    target_dir,
                    github_user,
                    dry_run,
                    gh_locks,
                    gh_locks_guard,
                ): idx
                for idx, repo in enumerate(repos_to_sync)
            }
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    results_by_idx[idx] = future.result()
                except Exception as exc:
                    repo = repos_to_sync[idx]
                    results_by_idx[idx] = _sync_result(repo.name, repo.branch, "sync", "error", str(exc))

    ordered_results = [results_by_idx[i] for i in range(len(repos_to_sync))]
    has_errors = _render_sync_summary("Repository Sync Summary", ordered_results)
    if has_errors:
        raise typer.Exit(1)


def _sync_discovered_single(repo_path: Path, base_dir: Path, dry_run: bool = False) -> dict:
    """Fast-forward pull a single auto-discovered nested git repository."""
    try:
        rel_name = str(repo_path.relative_to(base_dir)) or repo_path.name
    except ValueError:
        rel_name = repo_path.name
    local_path = str(repo_path)

    branch_res = _run_git(local_path, ["branch", "--show-current"])
    current_branch = branch_res.stdout.strip() if branch_res.returncode == 0 else ""
    if not current_branch:
        return _sync_result(rel_name, "-", "ff-only", "skipped", "detached HEAD")

    if _is_dirty_worktree(local_path):
        return _sync_result(rel_name, current_branch, "ff-only", "skipped", "dirty tracked files")

    origin_res = _run_git(local_path, ["remote", "get-url", "origin"])
    if origin_res.returncode != 0 or not origin_res.stdout.strip():
        return _sync_result(rel_name, current_branch, "ff-only", "skipped", "no origin remote")

    if dry_run:
        return _sync_result(
            rel_name, current_branch, "ff-only", "dry-run", f"would fetch & ff-only pull origin/{current_branch}"
        )

    _clean_stale_git_locks(local_path)
    before_sha = _get_head_short_sha(local_path)

    try:
        fetch_res = _run_git(local_path, ["fetch", "origin", "--prune"], timeout=120)
    except subprocess.TimeoutExpired:
        _clean_stale_git_locks(local_path)
        return _sync_result(rel_name, current_branch, "ff-only", "error", "origin fetch timed out after 120s")

    if fetch_res.returncode != 0:
        return _sync_result(rel_name, current_branch, "ff-only", "error", f"fetch failed: {fetch_res.stderr.strip()}")

    err = _update_worktree_from_ref(local_path, f"origin/{current_branch}", False, "origin")
    if err:
        return _sync_result(rel_name, current_branch, "ff-only", "error", err)

    after_sha = _get_head_short_sha(local_path)
    detail = "already up-to-date" if before_sha == after_sha else f"{before_sha} → {after_sha}"
    return _sync_result(rel_name, current_branch, "ff-only", "ok", detail)


def _sync_discovered_repos(scan_dir: Path, workers: int = 5, dry_run: bool = False) -> None:
    """Auto-discover nested git repos under `scan_dir` and fast-forward pull them in parallel."""
    if not scan_dir.exists() or not scan_dir.is_dir():
        console.print(f"[red]✗[/red] Scan directory not found: {scan_dir}")
        raise typer.Exit(1)

    repos = _discover_git_repos(scan_dir)
    if not repos:
        console.print(f"[yellow]No git repositories found under {scan_dir}[/yellow]")
        return

    action_label = "Dry-run scanning" if dry_run else "Syncing"
    console.print(f"[blue]{action_label} {len(repos)} discovered repositories under {scan_dir}...[/blue]")

    results_by_idx: dict[int, dict] = {}
    if len(repos) == 1 or workers <= 1:
        for idx, repo_path in enumerate(repos):
            results_by_idx[idx] = _sync_discovered_single(repo_path, scan_dir, dry_run=dry_run)
    else:
        max_workers = min(len(repos), workers)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_sync_discovered_single, repo_path, scan_dir, dry_run): idx
                for idx, repo_path in enumerate(repos)
            }
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    results_by_idx[idx] = future.result()
                except Exception as exc:
                    results_by_idx[idx] = _sync_result(repos[idx].name, "-", "ff-only", "error", str(exc))

    ordered_results = [results_by_idx[i] for i in range(len(repos))]
    has_errors = _render_sync_summary(f"Discovered Repositories ({scan_dir})", ordered_results)
    if has_errors:
        raise typer.Exit(1)


def _default_lockfile_path(config_file: str) -> Path:
    """Return the default lockfile path (<config>.lock.yml) for a repository config file."""
    path = Path(config_file)
    if path.suffix.lower() in {".yml", ".yaml"}:
        return path.with_suffix(".lock.yml")
    return path.with_name(f"{path.name}.lock.yml")


def _load_oca_lockfile(lock_path: Path) -> dict:
    """Load an OCA lockfile if present and validate its dictionary structure."""
    if not lock_path.exists():
        return {}

    try:
        with lock_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as exc:
        console.print(f"[red]✗[/red] Failed to load OCA lockfile {lock_path}: {exc}")
        raise typer.Exit(1)

    if not isinstance(data, dict):
        console.print(f"[red]✗[/red] Invalid OCA lockfile {lock_path}: expected mapping")
        raise typer.Exit(1)

    repos = data.get("repositories")
    if repos is not None and not isinstance(repos, dict):
        console.print(f"[red]✗[/red] Invalid OCA lockfile {lock_path}: 'repositories' must be a mapping")
        raise typer.Exit(1)

    return data


def _save_oca_lockfile(lock_path: Path, config_file: str, entries: dict[str, dict]) -> None:
    """Merge repository lock entries into `lock_path` (sorted by name) and write YAML."""
    existing = _load_oca_lockfile(lock_path) if lock_path.exists() else {}
    existing_repos = existing.get("repositories") or {}

    merged: dict[str, dict] = {}
    for name, value in existing_repos.items():
        if isinstance(value, dict):
            merged[name] = dict(value)

    for name, entry in entries.items():
        merged[name] = {
            "url": entry["url"],
            "branch": entry["branch"],
            "commit": entry["commit"],
            "includes": list(entry.get("includes", [])),
        }

    sorted_repos = {name: merged[name] for name in sorted(merged)}
    payload = {
        "version": 1,
        "config_file": Path(config_file).name,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repositories": sorted_repos,
    }

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(payload, f, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _selective_clone_result(
    name: str,
    url: str,
    branch: str,
    commit: str,
    includes: list[str],
    copied: list[str],
    missing: list[str],
    status: str,
    error: Optional[str] = None,
) -> dict:
    """Build a structured result dictionary for selective repository cloning."""
    result = {
        "name": name,
        "url": url,
        "branch": branch,
        "commit": commit,
        "includes": list(includes),
        "copied": list(copied),
        "missing": list(missing),
        "status": status,
    }
    if error:
        result["error"] = error
    return result


def _resolve_selective_repo_url(
    config: GitHubConfig, repo_config: GitHubRepoConfig, github_user: Optional[str]
) -> str:
    """Resolve the clone URL for a selective repository entry."""
    repo_url = repo_config.url or repo_config.fork_url or repo_config.upstream_url
    if repo_url:
        return repo_url

    github_config = config.github
    username = github_user or github_config.username
    organization = github_config.organization or username
    clone_method = repo_config.clone_method or github_config.default_clone_method
    if clone_method == "ssh":
        return f"git@github.com:{organization}/{repo_config.name}.git"
    return f"https://github.com/{organization}/{repo_config.name}.git"


def _is_transient_git_error(stderr: str) -> bool:
    """Return True when git stderr looks like a transient network failure."""
    lower = stderr.lower()
    return "failed to connect" in lower or "could not resolve" in lower or "could not fetch" in lower


def _checkout_normal_sparse(
    temp_repo_path: str, repo_name: str, repo_url: str, branch: str, includes: list[str]
) -> tuple[Optional[str], Optional[str]]:
    """Perform a blobless sparse clone at branch HEAD and return (full_commit_sha, error)."""
    clone_cmd = [
        "git",
        "clone",
        "--depth=1",
        "--filter=blob:none",
        "--sparse",
        "--branch",
        branch,
        repo_url,
        temp_repo_path,
    ]
    result = subprocess.run(clone_cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        if "Remote branch" in result.stderr:
            shutil.rmtree(temp_repo_path, ignore_errors=True)
            clone_fallback = [
                "git",
                "clone",
                "--depth=1",
                "--filter=blob:none",
                "--sparse",
                repo_url,
                temp_repo_path,
            ]
            result = subprocess.run(clone_fallback, capture_output=True, text=True, check=False)
        elif _is_transient_git_error(result.stderr):
            shutil.rmtree(temp_repo_path, ignore_errors=True)
            console.print(f"[yellow]Retrying clone for {repo_name} after network timeout...[/yellow]")
            result = subprocess.run(clone_cmd, capture_output=True, text=True, check=False)

        if result.returncode != 0:
            console.print(f"[red]Failed to clone repository {repo_name}:[/red]")
            console.print(result.stderr)
            return None, result.stderr.strip() or "clone failed"

    sparse_cmd = ["git", "-C", temp_repo_path, "sparse-checkout", "set", *includes]
    result = subprocess.run(sparse_cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0 and _is_transient_git_error(result.stderr):
        console.print(f"[yellow]Retrying sparse-checkout for {repo_name}...[/yellow]")
        result = subprocess.run(sparse_cmd, capture_output=True, text=True, check=False)

    if result.returncode != 0:
        console.print(f"[red]Failed to configure sparse-checkout for {repo_name}:[/red]")
        console.print(result.stderr)
        return None, result.stderr.strip() or "sparse-checkout failed"

    head_res = _run_git(temp_repo_path, ["rev-parse", "HEAD"])
    if head_res.returncode != 0 or not head_res.stdout.strip():
        err = head_res.stderr.strip() or "failed to resolve HEAD commit"
        console.print(f"[red]Failed to resolve HEAD commit for {repo_name}: {err}[/red]")
        return None, err

    return head_res.stdout.strip(), None


def _checkout_frozen_sparse(
    temp_repo_path: str, repo_name: str, repo_url: str, pinned_commit: str, includes: list[str]
) -> tuple[Optional[str], Optional[str]]:
    """Fetch and detach-checkout an exact pinned commit SHA with sparse-checkout enabled."""
    steps = [
        ["git", "init", temp_repo_path],
        ["git", "-C", temp_repo_path, "remote", "add", "origin", repo_url],
        ["git", "-C", temp_repo_path, "config", "core.sparseCheckout", "true"],
        ["git", "-C", temp_repo_path, "sparse-checkout", "set", *includes],
    ]
    for cmd in steps:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            err = res.stderr.strip() or f"command failed: {' '.join(cmd)}"
            console.print(f"[red]Failed to prepare frozen clone for {repo_name}: {err}[/red]")
            return None, err

    fetch_cmd = [
        "git",
        "-C",
        temp_repo_path,
        "fetch",
        "--depth=1",
        "--filter=blob:none",
        "origin",
        pinned_commit,
    ]
    fetch_res = subprocess.run(fetch_cmd, capture_output=True, text=True, check=False)
    if fetch_res.returncode != 0 and _is_transient_git_error(fetch_res.stderr):
        console.print(f"[yellow]Retrying frozen fetch for {repo_name}...[/yellow]")
        fetch_res = subprocess.run(fetch_cmd, capture_output=True, text=True, check=False)

    if fetch_res.returncode != 0:
        err = fetch_res.stderr.strip() or f"fetch failed for {pinned_commit}"
        console.print(f"[red]Failed to fetch pinned commit {pinned_commit} for {repo_name}:[/red]")
        console.print(err)
        return None, err

    checkout_res = _run_git(temp_repo_path, ["checkout", "--detach", "FETCH_HEAD"])
    if checkout_res.returncode != 0:
        err = checkout_res.stderr.strip() or "checkout FETCH_HEAD failed"
        console.print(f"[red]Failed to checkout FETCH_HEAD for {repo_name}: {err}[/red]")
        return None, err

    head_res = _run_git(temp_repo_path, ["rev-parse", "HEAD"])
    if head_res.returncode != 0 or not head_res.stdout.strip():
        err = head_res.stderr.strip() or "failed to resolve HEAD commit"
        console.print(f"[red]Failed to verify HEAD commit for {repo_name}: {err}[/red]")
        return None, err

    actual_sha = head_res.stdout.strip()
    if actual_sha != pinned_commit:
        err = f"HEAD mismatch: expected {pinned_commit}, got {actual_sha}"
        console.print(f"[red]Pinned commit verification failed for {repo_name}: {err}[/red]")
        return None, err

    return actual_sha, None


def _render_selective_clone_summary(results: list[dict], frozen: bool) -> bool:
    """Render a concise Rich summary table for selective clone results and return True if any errored."""
    status_styles = {
        "ok": "[green]ok[/green]",
        "skipped": "[yellow]skipped[/yellow]",
        "error": "[red]error[/red]",
    }
    title = "Selective Clone Summary (Frozen)" if frozen else "Selective Clone Summary"
    table = Table(title=title)
    table.add_column("Repository", style="cyan")
    table.add_column("Branch", style="magenta")
    table.add_column("Commit", style="yellow")
    table.add_column("Copied", style="white")
    table.add_column("Status")

    has_errors = False
    for res in results:
        if res["status"] == "error":
            has_errors = True
        commit_display = res["commit"][:12] if res.get("commit") else "-"
        copied_count = len(res.get("copied", []))
        total_count = len(res.get("includes", []))
        missing_count = len(res.get("missing", []))
        copied_display = f"{copied_count}/{total_count}"
        if missing_count:
            copied_display = f"{copied_display} ({missing_count} missing)"
        table.add_row(
            res["name"],
            res["branch"],
            commit_display,
            copied_display,
            status_styles.get(res["status"], res["status"]),
        )

    console.print(table)
    return has_errors


def _clone_selective_repositories(
    config: GitHubConfig,
    repo_name: Optional[str],
    target_dir: Optional[str],
    github_user: Optional[str],
    config_file: Optional[str] = None,
    frozen: bool = False,
    lockfile: Optional[str] = None,
    no_lock: bool = False,
) -> list[dict]:
    """Clone repositories with selective directory inclusion based on 'includes' field (parallelized & blobless)."""

    repositories = config.repositories

    # Filter repositories to clone
    repos_to_clone = []
    if repo_name:
        for repo in repositories:
            if repo.name == repo_name:
                repos_to_clone.append(repo)
                break
        if not repos_to_clone:
            console.print(f"[red]Repository '{repo_name}' not found in configuration[/red]")
            console.print("[yellow]Available repositories:[/yellow]")
            for repo in repositories:
                console.print(f"  - {repo.name}")
            raise typer.Exit(1)
    else:
        repos_to_clone = list(repositories)

    if not repos_to_clone:
        console.print("[yellow]No repositories to clone[/yellow]")
        return []

    if frozen and no_lock:
        console.print("[red]✗[/red] Cannot combine --frozen with --no-lock")
        raise typer.Exit(1)

    effective_config = config_file or DEFAULT_CONFIG_PATH
    lock_path: Optional[Path] = None
    if not no_lock and (lockfile is not None or config_file is not None or frozen):
        lock_path = Path(lockfile) if lockfile else _default_lockfile_path(effective_config)

    pinned_commits: dict[str, str] = {}
    if frozen:
        assert lock_path is not None
        if not lock_path.exists():
            console.print(f"[red]✗[/red] OCA lockfile not found: {lock_path}")
            raise typer.Exit(1)

        lock_data = _load_oca_lockfile(lock_path)
        locked_repos = lock_data.get("repositories") or {}
        for repo in repos_to_clone:
            entry = locked_repos.get(repo.name)
            commit = str(entry.get("commit") or "").strip() if isinstance(entry, dict) else ""
            if not commit:
                console.print(
                    f"[red]✗[/red] Repository '{repo.name}' is missing or has no pinned commit in {lock_path}"
                )
                raise typer.Exit(1)
            pinned_commits[repo.name] = commit

    mode_label = "Frozen Selective Clone" if frozen else "Fast Blobless Selective Clone"
    console.print(f"[bold blue]{mode_label}: {len(repos_to_clone)} repositories...[/bold blue]")

    results_by_idx: dict[int, dict] = {}
    if len(repos_to_clone) == 1:
        repo = repos_to_clone[0]
        try:
            results_by_idx[0] = _clone_repository_selective(
                config,
                repo,
                target_dir,
                github_user,
                pinned_commit=pinned_commits.get(repo.name),
                frozen=frozen,
            )
        except typer.Exit:
            results_by_idx[0] = _selective_clone_result(
                repo.name,
                _resolve_selective_repo_url(config, repo, github_user),
                repo.branch,
                "",
                list(repo.includes),
                [],
                [],
                "error",
                "aborted",
            )
    else:
        max_workers = min(len(repos_to_clone), 5)
        console.print(f"[dim]Running parallel cloning across {max_workers} worker threads...[/dim]")
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    _clone_repository_selective,
                    config,
                    repo,
                    target_dir,
                    github_user,
                    pinned_commits.get(repo.name),
                    frozen,
                ): idx
                for idx, repo in enumerate(repos_to_clone)
            }
            for future in as_completed(futures):
                idx = futures[future]
                repo = repos_to_clone[idx]
                try:
                    results_by_idx[idx] = future.result()
                except Exception as exc:
                    console.print(f"[red]Error cloning repository '{repo.name}': {exc}[/red]")
                    results_by_idx[idx] = _selective_clone_result(
                        repo.name,
                        _resolve_selective_repo_url(config, repo, github_user),
                        repo.branch,
                        "",
                        list(repo.includes),
                        [],
                        [],
                        "error",
                        str(exc),
                    )

    ordered_results = [results_by_idx[i] for i in range(len(repos_to_clone))]
    has_errors = _render_selective_clone_summary(ordered_results, frozen=frozen)

    if not frozen and not no_lock and lock_path is not None:
        lock_entries = {
            res["name"]: {
                "url": res["url"],
                "branch": res["branch"],
                "commit": res["commit"],
                "includes": res["includes"],
            }
            for res in ordered_results
            if res["status"] == "ok" and res.get("commit")
        }
        if lock_entries:
            _save_oca_lockfile(lock_path, effective_config, lock_entries)
            console.print(f"[green]✓ Updated OCA lockfile: {lock_path}[/green]")

    if has_errors:
        raise typer.Exit(1)

    return ordered_results


def _clone_repository_selective(
    config: GitHubConfig,
    repo_config: GitHubRepoConfig,
    target_dir: Optional[str],
    github_user: Optional[str],
    pinned_commit: Optional[str] = None,
    frozen: bool = False,
) -> dict:
    """Clone a repository and selectively copy specified directories using ultra-fast blobless sparse-checkout."""

    repo_name = repo_config.name
    repo_url = _resolve_selective_repo_url(config, repo_config, github_user)
    branch = repo_config.branch
    local_path = target_dir or repo_config.local_path
    includes = list(repo_config.includes or [])

    if frozen and not pinned_commit:
        console.print(f"[red]✗[/red] No pinned commit provided for '{repo_name}' in frozen mode")
        raise typer.Exit(1)

    if not local_path:
        console.print(f"[red]No local_path specified for repository '{repo_name}'[/red]")
        return _selective_clone_result(repo_name, repo_url, branch, "", includes, [], [], "error", "no local_path")

    if not includes:
        console.print(f"[yellow]No 'includes' specified for '{repo_name}', skipping selective clone[/yellow]")
        return _selective_clone_result(repo_name, repo_url, branch, "", includes, [], [], "skipped")

    pin_line = f"Pinned Commit: {pinned_commit}\n" if frozen and pinned_commit else ""
    console.print(
        Panel.fit(
            f"[bold]{'Frozen' if frozen else 'Fast Blobless'} Selective Clone: {repo_name}[/bold]\n"
            f"URL: {repo_url}\n"
            f"Branch: {branch}\n"
            f"{pin_line}"
            f"Target: {local_path}\n"
            f"Includes: {', '.join(includes)}\n"
            f"[dim]Using --filter=blob:none & sparse-checkout for maximum speed[/dim]",
            title="Optimized Repository Clone",
            border_style="green",
        )
    )

    os.makedirs(local_path, exist_ok=True)

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_repo_path = os.path.join(temp_dir, repo_name)

        try:
            if frozen:
                assert pinned_commit is not None
                commit_sha, err = _checkout_frozen_sparse(
                    temp_repo_path, repo_name, repo_url, pinned_commit, includes
                )
            else:
                commit_sha, err = _checkout_normal_sparse(
                    temp_repo_path, repo_name, repo_url, branch, includes
                )

            if err or not commit_sha:
                return _selective_clone_result(
                    repo_name, repo_url, branch, "", includes, [], [], "error", err or "checkout failed"
                )

            copied_items: list[str] = []
            missing_items: list[str] = []

            for include_item in includes:
                source_path = os.path.join(temp_repo_path, include_item)
                target_path = os.path.join(local_path, include_item)

                if os.path.exists(source_path):
                    os.makedirs(os.path.dirname(target_path), exist_ok=True)

                    if os.path.isdir(source_path):
                        if os.path.exists(target_path):
                            shutil.rmtree(target_path)
                        shutil.copytree(source_path, target_path)
                        console.print(f"[green]  ✓ Copied directory: {include_item}[/green]")
                    else:
                        shutil.copy2(source_path, target_path)
                        console.print(f"[green]  ✓ Copied file: {include_item}[/green]")

                    copied_items.append(include_item)
                else:
                    console.print(f"[yellow]  ⚠ Not found: {include_item}[/yellow]")
                    missing_items.append(include_item)

            if copied_items:
                console.print(f"[green]✓ Successfully copied {len(copied_items)} items from {repo_name}[/green]")
                console.print(f"[green]  Target location: {local_path}[/green]")

            if missing_items:
                console.print(f"[yellow]⚠ {len(missing_items)} items not found in repository[/yellow]")

            return _selective_clone_result(
                repo_name, repo_url, branch, commit_sha, includes, copied_items, missing_items, "ok"
            )

        except FileNotFoundError:
            console.print("[red]git command not found. Please install Git.[/red]")
            return _selective_clone_result(
                repo_name, repo_url, branch, "", includes, [], [], "error", "git command not found"
            )
        except Exception as exc:
            console.print(f"[red]Error during selective clone: {exc}[/red]")
            return _selective_clone_result(
                repo_name, repo_url, branch, "", includes, [], [], "error", str(exc)
            )
