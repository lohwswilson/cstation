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
):
    """Clone & update OCA and Odoo modules using fast blobless sparse-checkout (--filter=blob:none)."""
    config = _load_github_config(config_file or DEFAULT_CONFIG_PATH)
    _clone_selective_repositories(config, repo_name, target_dir, user)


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
):
    """Manage and update OCA / Odoo module repositories: list, clone, sync configurations"""
    if action is None:
        console.print(ctx.get_help())
        raise typer.Exit(0)

    if action not in ["list", "sync", "clone"]:
        console.print(f"[red]Invalid action: {action}[/red]")
        console.print("[yellow]Available actions: list, sync, clone[/yellow]")
        raise typer.Exit(1)

    config = _load_github_config(config_file or DEFAULT_CONFIG_PATH)

    if action == "list":
        _list_repositories(config)
    elif action == "sync":
        _sync_repositories(config, repo_name, target_dir, github_user)
    elif action == "clone":
        _clone_selective_repositories(config, repo_name, target_dir, github_user)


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


def _clone_selective_repositories(
    config: GitHubConfig, repo_name: Optional[str], target_dir: Optional[str], github_user: Optional[str]
):
    """Clone repositories with selective directory inclusion based on 'includes' field (parallelized & blobless)"""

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
        # Clone all repositories
        repos_to_clone = repositories

    if not repos_to_clone:
        console.print("[yellow]No repositories to clone[/yellow]")
        return

    console.print(f"[bold blue]Fast Blobless Selective Clone: {len(repos_to_clone)} repositories...[/bold blue]")

    if len(repos_to_clone) == 1:
        _clone_repository_selective(config, repos_to_clone[0], target_dir, github_user)
    else:
        max_workers = min(len(repos_to_clone), 5)
        console.print(f"[dim]Running parallel cloning across {max_workers} worker threads...[/dim]")
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_clone_repository_selective, config, repo, target_dir, github_user): repo.name
                for repo in repos_to_clone
            }
            for future in as_completed(futures):
                r_name = futures[future]
                try:
                    future.result()
                except Exception as e:
                    console.print(f"[red]Error cloning repository '{r_name}': {e}[/red]")


def _clone_repository_selective(
    config: GitHubConfig, repo_config: GitHubRepoConfig, target_dir: Optional[str], github_user: Optional[str]
):
    """Clone a repository and selectively copy specified directories using ultra-fast blobless sparse-checkout"""

    github_config = config.github
    repo_name = repo_config.name
    repo_url = repo_config.url or repo_config.fork_url or repo_config.upstream_url
    branch = repo_config.branch
    local_path = repo_config.local_path
    includes = repo_config.includes

    if not repo_url:
        # Try to construct URL if not provided
        username = github_user or github_config.username
        organization = github_config.organization or username
        clone_method = repo_config.clone_method or github_config.default_clone_method

        if clone_method == "ssh":
            repo_url = f"git@github.com:{organization}/{repo_name}.git"
        else:
            repo_url = f"https://github.com/{organization}/{repo_name}.git"

    if not local_path:
        console.print(f"[red]No local_path specified for repository '{repo_name}'[/red]")
        return

    if not includes:
        console.print(f"[yellow]No 'includes' specified for '{repo_name}', skipping selective clone[/yellow]")
        return

    console.print(
        Panel.fit(
            f"[bold]Fast Blobless Selective Clone: {repo_name}[/bold]\n"
            f"URL: {repo_url}\n"
            f"Branch: {branch}\n"
            f"Target: {local_path}\n"
            f"Includes: {', '.join(includes)}\n"
            f"[dim]Using --filter=blob:none & sparse-checkout for maximum speed[/dim]",
            title="Optimized Repository Clone",
            border_style="green",
        )
    )

    # Create target directory if it doesn't exist
    os.makedirs(local_path, exist_ok=True)

    # Use sparse-checkout for faster cloning
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_repo_path = os.path.join(temp_dir, repo_name)

        try:
            # Step 1: Ultra-fast blobless sparse clone (metadata only, no bulk blob downloads)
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
                    # Fallback if specific branch name differs on remote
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
                elif "Failed to connect" in result.stderr or "could not resolve" in result.stderr.lower():
                    # Retry once on transient network failure
                    shutil.rmtree(temp_repo_path, ignore_errors=True)
                    console.print(f"[yellow]Retrying clone for {repo_name} after network timeout...[/yellow]")
                    result = subprocess.run(clone_cmd, capture_output=True, text=True, check=False)

                if result.returncode != 0:
                    console.print(f"[red]Failed to clone repository {repo_name}:[/red]")
                    console.print(result.stderr)
                    return

            # Step 2: Set sparse-checkout patterns (downloads ONLY the requested folders on demand)
            sparse_cmd = ["git", "-C", temp_repo_path, "sparse-checkout", "set"] + list(includes)
            result = subprocess.run(sparse_cmd, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                # Retry once if promisor remote had a connection hiccup
                if "Failed to connect" in result.stderr or "could not fetch" in result.stderr:
                    console.print(f"[yellow]Retrying sparse-checkout for {repo_name}...[/yellow]")
                    result = subprocess.run(sparse_cmd, capture_output=True, text=True, check=False)

                if result.returncode != 0:
                    console.print(f"[red]Failed to configure sparse-checkout for {repo_name}:[/red]")
                    console.print(result.stderr)
                    return

            # Step 3: Copy sparse-checked files to target location
            copied_items = []
            missing_items = []

            for include_item in includes:
                source_path = os.path.join(temp_repo_path, include_item)
                target_path = os.path.join(local_path, include_item)

                if os.path.exists(source_path):
                    # Create parent directory if needed
                    os.makedirs(os.path.dirname(target_path), exist_ok=True)

                    if os.path.isdir(source_path):
                        # Copy directory
                        if os.path.exists(target_path):
                            shutil.rmtree(target_path)
                        shutil.copytree(source_path, target_path)
                        console.print(f"[green]  ✓ Copied directory: {include_item}[/green]")
                    else:
                        # Copy file
                        shutil.copy2(source_path, target_path)
                        console.print(f"[green]  ✓ Copied file: {include_item}[/green]")

                    copied_items.append(include_item)
                else:
                    console.print(f"[yellow]  ⚠ Not found: {include_item}[/yellow]")
                    missing_items.append(include_item)

            # Summary
            if copied_items:
                console.print(f"[green]✓ Successfully copied {len(copied_items)} items from {repo_name}[/green]")
                console.print(f"[green]  Target location: {local_path}[/green]")

            if missing_items:
                console.print(f"[yellow]⚠ {len(missing_items)} items not found in repository[/yellow]")

        except FileNotFoundError:
            console.print("[red]git command not found. Please install Git.[/red]")
        except Exception as e:
            console.print(f"[red]Error during selective clone: {e}[/red]")
