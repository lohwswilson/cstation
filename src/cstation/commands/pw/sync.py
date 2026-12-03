#!/usr/bin/env python3
"""
PerfectWork sync implementation using direct rsync calls for performance.

This module handles the actual file synchronization operations using subprocess
calls to rsync, providing much better performance than Ansible for large file operations.
"""

import os
import py_compile
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Any
from rich.console import Console
from rich.progress import Progress
from rich import print as rprint

from ...config import ConfigManager
from .config import (
    get_source_path,
    get_addons_path,
    get_remote_pw_path,
    get_remote_addons_path,
    get_remote_host,
    get_rsync_command_base,
)


class PWSync:
    """PerfectWork file synchronization manager."""

    def __init__(self, config: ConfigManager, console: Console):
        self.config = config
        self.console = console
        self.temp_dir = Path(tempfile.gettempdir()) / "cstation_pw_sync"
        self.temp_dir.mkdir(exist_ok=True)

    _BYTECODE_RE = re.compile(r"(^|/)__pycache__/|\.py[cod]$")
    _IGNORE_WALK_DIRS = frozenset({".venv", "node_modules", "__pycache__", ".git"})

    def _emit(self, message: str) -> None:
        """Print a Rich-formatted message via the configured console."""
        if self.console is not None:
            self.console.print(message)
        else:
            rprint(message)

    def _find_enclosing_git_repo(self, module_path: Path, addons_path: Path) -> Optional[Path]:
        """Walk upward from module_path up to addons_path to find the enclosing .git repo."""
        cur = module_path
        while True:
            if (cur / ".git").exists():
                return cur
            if cur == addons_path or cur == cur.parent:
                break
            cur = cur.parent
        return None

    def _collect_git_repos(self, addons_path: Path, max_depth: int = 3) -> List[Path]:
        """Collect git repositories under addons_path up to max_depth without descending into found repos."""
        found: List[Path] = []
        seen: set[Path] = set()

        def _walk(path: Path, depth: int) -> None:
            try:
                resolved = path.resolve()
            except OSError:
                return
            if resolved in seen:
                return
            seen.add(resolved)

            if (path / ".git").exists():
                found.append(path)
                return

            if depth >= max_depth:
                return

            try:
                entries = sorted(path.iterdir())
            except OSError:
                return

            for entry in entries:
                if entry.name in self._IGNORE_WALK_DIRS or not entry.is_dir():
                    continue
                _walk(entry, depth + 1)

        _walk(addons_path, 0)
        return found

    def _check_git_repo(self, repo: Path, blocking: List[Dict[str, Any]], warnings: List[Dict[str, Any]]) -> None:
        """Inspect a git repository for dirty tracked files, tracked bytecode, detached HEAD, and unpushed commits."""
        status_res = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
        )
        if status_res.returncode == 0:
            dirty_lines = [line for line in status_res.stdout.splitlines() if line.strip()]
            if dirty_lines:
                sample = [line[3:].strip() if len(line) > 3 else line.strip() for line in dirty_lines[:5]]
                blocking.append(
                    {
                        "code": "dirty_worktree",
                        "repo": str(repo),
                        "files": sample,
                        "count": len(dirty_lines),
                    }
                )

        ls_res = subprocess.run(
            ["git", "-C", str(repo), "ls-files"],
            capture_output=True,
            text=True,
        )
        if ls_res.returncode == 0:
            tracked_bytecode = [line for line in ls_res.stdout.splitlines() if line and self._BYTECODE_RE.search(line)]
            if tracked_bytecode:
                warnings.append(
                    {
                        "code": "tracked_bytecode",
                        "repo": str(repo),
                        "count": len(tracked_bytecode),
                    }
                )

        branch_res = subprocess.run(
            ["git", "-C", str(repo), "branch", "--show-current"],
            capture_output=True,
            text=True,
        )
        if branch_res.returncode == 0:
            branch_name = branch_res.stdout.strip()
            if not branch_name:
                warnings.append(
                    {
                        "code": "detached_head",
                        "repo": str(repo),
                    }
                )
            else:
                rev_res = subprocess.run(
                    ["git", "-C", str(repo), "rev-list", "--count", "@{u}..HEAD"],
                    capture_output=True,
                    text=True,
                )
                if rev_res.returncode == 0:
                    ahead_str = rev_res.stdout.strip()
                    if ahead_str.isdigit() and int(ahead_str) > 0:
                        warnings.append(
                            {
                                "code": "unpushed_commits",
                                "repo": str(repo),
                                "branch": branch_name,
                                "count": int(ahead_str),
                            }
                        )

    def _check_module_syntax(self, module_path: Path, blocking: List[Dict[str, Any]]) -> None:
        """Compile all Python files under module_path to catch syntax errors before sync."""
        with tempfile.TemporaryDirectory(dir=self.temp_dir) as tmpdir:
            cfile = os.path.join(tmpdir, "presync_check.pyc")
            for root, dirs, files in os.walk(module_path, followlinks=False):
                dirs[:] = [d for d in sorted(dirs) if d != "__pycache__"]
                for fname in sorted(files):
                    if not fname.endswith(".py"):
                        continue
                    py_file = Path(root) / fname
                    try:
                        py_compile.compile(str(py_file), cfile=cfile, doraise=True)
                    except py_compile.PyCompileError as exc:
                        blocking.append(
                            {
                                "code": "syntax_error",
                                "file": str(py_file),
                                "detail": str(exc),
                            }
                        )

    def check_pre_sync(self, version: str, module: Optional[str] = None) -> Dict[str, Any]:
        """Run pre-sync safety checks on target PW/PW_ADDONS repositories and module Python syntax."""
        blocking: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []
        repos: List[Path] = []
        source_module_path: Optional[Path] = None

        if module:
            addons_path = get_addons_path(version)
            rel_path = self._find_module_path(addons_path, module)
            if not rel_path:
                blocking.append(
                    {
                        "code": "module_not_found",
                        "module": module,
                        "path": str(addons_path),
                        "detail": f"Module '{module}' not found anywhere in PW_ADDONS.{version} ({addons_path})",
                    }
                )
            else:
                source_module_path = addons_path / rel_path
                enclosing = self._find_enclosing_git_repo(source_module_path, addons_path)
                if enclosing is not None:
                    repos.append(enclosing)
        else:
            source_path = get_source_path(version)
            addons_path = get_addons_path(version)
            if not source_path.exists():
                blocking.append(
                    {
                        "code": "missing_path",
                        "path": str(source_path),
                        "detail": f"PW source path {source_path} does not exist",
                    }
                )
            if not addons_path.exists():
                blocking.append(
                    {
                        "code": "missing_path",
                        "path": str(addons_path),
                        "detail": f"PW_ADDONS source path {addons_path} does not exist",
                    }
                )

            seen_repos: set[Path] = set()
            if source_path.exists() and (source_path / ".git").exists():
                repos.append(source_path)
                seen_repos.add(source_path.resolve())
            if addons_path.exists():
                for repo in self._collect_git_repos(addons_path, max_depth=3):
                    resolved = repo.resolve()
                    if resolved not in seen_repos:
                        seen_repos.add(resolved)
                        repos.append(repo)

        for repo in repos:
            self._check_git_repo(repo, blocking, warnings)

        if module and source_module_path is not None and source_module_path.exists():
            self._check_module_syntax(source_module_path, blocking)

        return {
            "passed": len(blocking) == 0,
            "blocking": blocking,
            "warnings": warnings,
            "checked_repos": len(repos),
        }

    def _print_pre_sync_report(self, gate: Dict[str, Any]) -> None:
        """Render concise Rich warnings and blocking errors from check_pre_sync."""
        for warn in gate["warnings"]:
            code = warn["code"]
            if code == "tracked_bytecode":
                self._emit(f"[yellow]⚠[/yellow] Tracked Python bytecode in {warn['repo']} ({warn['count']} file(s))")
            elif code == "detached_head":
                self._emit(f"[yellow]⚠[/yellow] Detached HEAD in {warn['repo']}")
            elif code == "unpushed_commits":
                self._emit(
                    f"[yellow]⚠[/yellow] Unpushed commits in {warn['repo']} "
                    f"(branch {warn['branch']}, {warn['count']} commit(s) ahead)"
                )
            else:
                self._emit(f"[yellow]⚠[/yellow] {warn}")

        for err in gate["blocking"]:
            code = err["code"]
            if code == "dirty_worktree":
                files_str = ", ".join(err["files"])
                self._emit(
                    f"[red]✗[/red] Dirty tracked files in {err['repo']} ({err['count']} file(s): {files_str})"
                )
            elif code == "syntax_error":
                self._emit(f"[red]✗[/red] Python syntax error in {err['file']}: {err['detail'].strip()}")
            elif code in ("module_not_found", "missing_path"):
                self._emit(f"[red]✗[/red] {err['detail']}")
            else:
                self._emit(f"[red]✗[/red] {err}")

    def sync_files(
        self,
        host: str,
        version: str,
        port: int = 22,
        module: Optional[str] = None,
        dry_run: bool = False,
        verbose: bool = False,
        exclude_cache: bool = True,
        progress: Optional[Progress] = None,
        force: bool = False,
    ) -> bool:
        """
        Sync PW and PW_ADDONS files to remote server.

        Args:
            host: Target hostname
            version: PW version (e.g., "3.0")
            port: SSH port
            module: Specific module name to sync (auto-discovers location)
            dry_run: If True, show what would be done without executing
            verbose: Enable verbose output
            exclude_cache: Exclude __pycache__ directories
            progress: Rich progress instance for status updates
            force: Bypass pre-sync safety checks (dirty git repos, syntax errors)

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            gate = self.check_pre_sync(version, module)
            self._print_pre_sync_report(gate)

            if gate["blocking"]:
                if not force:
                    self._emit(
                        "[red]✗[/red] Pre-sync check failed. Fix the blocking issues above or pass --force to bypass."
                    )
                    return False
                self._emit("[yellow]⚠[/yellow] Bypassing pre-sync blocking issues (--force enabled); continuing sync.")

            # Targeted single-module sync
            if module:
                source_addons_path = get_addons_path(version)
                rel_path = self._find_module_path(source_addons_path, module)
                if not rel_path:
                    rprint(
                        f"[red]Error:[/red] Module '{module}' not found anywhere in PW_ADDONS.{version} ({source_addons_path})"
                    )
                    return False

                if verbose or dry_run:
                    rprint(f"[green]✓[/green] Found module [bold]{module}[/bold] at [cyan]{rel_path}[/cyan]")

                return self._sync_single_module_to_server(host, version, rel_path, port, dry_run, verbose)

            if progress:
                task2 = progress.add_task("Syncing PW files to server...", total=None)

            # Step 1: Sync PW files directly
            success = self._sync_pw_to_server(Path(), host, version, port, dry_run, verbose)

            if not success:
                return False

            if progress:
                progress.update(task2, description="✓ PW files synced")
                progress.remove_task(task2)
                task3 = progress.add_task("Syncing PW_ADDONS to server...", total=None)

            # Step 2: Sync PW_ADDONS
            success = self._sync_addons_to_server(host, version, port, dry_run, verbose, exclude_cache)

            if progress:
                progress.update(task3, description="✓ PW_ADDONS synced")
                progress.remove_task(task3)

            return success

        except Exception as e:
            rprint(f"[red]Sync error:[/red] {str(e)}")
            return False

    def _prepare_pw_files(self, version: str, exclude_cache: bool, verbose: bool) -> Optional[Path]:
        """Prepare PW files for syncing by copying and reorganizing them."""
        source_path = get_source_path(version)
        temp_pw_path = self.temp_dir / f"PW.{version}"

        if not source_path.exists():
            rprint(f"[red]Error:[/red] Source path {source_path} does not exist")
            return None

        # Remove existing temp directory
        if temp_pw_path.exists():
            shutil.rmtree(temp_pw_path)

        try:
            # Build rsync command for local copy
            rsync_cmd = [
                "rsync",
                "-avz",
                "--delete",
                "--exclude",
                ".*",  # Exclude hidden files
            ]

            if exclude_cache:
                rsync_cmd.extend(["--exclude", "__pycache__"])

            rsync_cmd.extend([f"{source_path}/", str(temp_pw_path)])

            if verbose:
                rprint(f"[dim]Running: {' '.join(rsync_cmd)}[/dim]")

            result = subprocess.run(rsync_cmd, capture_output=True, text=True)

            if result.returncode != 0:
                rprint(f"[red]Error copying PW files:[/red] {result.stderr}")
                return None

            # Reorganize addon files
            self._reorganize_addons(temp_pw_path, verbose)

            # Clean __pycache__ directories if requested
            if exclude_cache:
                self._clean_pycache(temp_pw_path, verbose)

            return temp_pw_path

        except Exception as e:
            rprint(f"[red]Error preparing PW files:[/red] {str(e)}")
            return None

    def _reorganize_addons(self, pw_path: Path, verbose: bool):
        """Reorganize addon directory structure."""
        odoo_addons_path = pw_path / "odoo" / "addons"
        addons_path = pw_path / "addons"

        if odoo_addons_path.exists() and addons_path.exists():
            # Move odoo/addons/* to addons/
            for item in odoo_addons_path.iterdir():
                target = addons_path / item.name
                if target.exists():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                shutil.move(str(item), str(target))

            # Remove empty odoo/addons directory
            odoo_addons_path.rmdir()

            # Move addons to odoo/
            final_addons_path = pw_path / "odoo" / "addons"
            shutil.move(str(addons_path), str(final_addons_path))

            if verbose:
                rprint("[dim]✓ Reorganized addon directory structure[/dim]")

    def _clean_pycache(self, path: Path, verbose: bool):
        """Remove __pycache__ directories recursively."""
        pycache_dirs = list(path.rglob("__pycache__"))

        for pycache_dir in pycache_dirs:
            shutil.rmtree(pycache_dir)
            if verbose:
                rprint(f"[dim]✓ Removed {pycache_dir}[/dim]")

    def _sync_pw_to_server(
        self, local_path: Path, host: str, version: str, port: int, dry_run: bool, verbose: bool
    ) -> bool:
        """Sync PW source files directly to remote server."""
        source_path = get_source_path(version)
        remote_host = get_remote_host(host)
        remote_dir = get_remote_pw_path(version)
        remote_path = f"root@{remote_host}:{remote_dir}"

        if not source_path.exists():
            rprint(f"[red]Error:[/red] PW source path {source_path} does not exist")
            return False

        if not self._ensure_remote_dir(remote_host, remote_dir, port, dry_run, verbose):
            return False

        rsync_cmd = get_rsync_command_base(port, dry_run)
        rsync_cmd.extend(["--exclude", "__pycache__", f"{source_path}/", remote_path])

        if verbose or dry_run:
            rprint(f"[dim]Running: {' '.join(rsync_cmd)}[/dim]")

        try:
            result = subprocess.run(rsync_cmd, capture_output=True, text=True)

            if verbose:
                if result.stdout:
                    rprint(f"[dim]{result.stdout}[/dim]")

            if result.returncode != 0:
                rprint(f"[red]Error syncing PW files:[/red] {result.stderr}")
                return False

            return True

        except Exception as e:
            rprint(f"[red]Error during PW sync:[/red] {str(e)}")
            return False

    def _sync_addons_to_server(
        self, host: str, version: str, port: int, dry_run: bool, verbose: bool, exclude_cache: bool
    ) -> bool:
        """Sync PW_ADDONS to remote server."""
        source_path = get_addons_path(version)
        remote_host = get_remote_host(host)
        remote_dir = get_remote_addons_path(version)
        remote_path = f"root@{remote_host}:{remote_dir}"

        if not source_path.exists():
            rprint(f"[red]Error:[/red] PW_ADDONS source path {source_path} does not exist")
            return False

        # Clean __pycache__ in source if needed
        if exclude_cache:
            self._clean_pycache(source_path, verbose)

        # Ensure remote directory exists before rsync
        if not self._ensure_remote_dir(remote_host, remote_dir, port, dry_run, verbose):
            return False

        # Build rsync command using common base options
        rsync_cmd = get_rsync_command_base(port, dry_run)
        # Keep --copy-links for addons sync to ensure symlinks are copied as files
        rsync_cmd.insert(1, "--copy-links")
        rsync_cmd.extend([f"{source_path}/", remote_path])

        if verbose or dry_run:
            rprint(f"[dim]Running: {' '.join(rsync_cmd)}[/dim]")

        try:
            result = subprocess.run(rsync_cmd, capture_output=True, text=True)

            if verbose:
                if result.stdout:
                    rprint(f"[dim]{result.stdout}[/dim]")

            if result.returncode != 0:
                rprint(f"[red]Error syncing PW_ADDONS:[/red] {result.stderr}")
                return False

            return True

        except Exception as e:
            rprint(f"[red]Error during PW_ADDONS sync:[/red] {str(e)}")
            return False

    def _find_module_path(self, addons_path: Path, module_name: str) -> Optional[Path]:
        """Locate an Odoo module directory inside PW_ADDONS.

        Searches top-level directories and categories (customers/, OCA/, SYC/,
        ENTERPRISE/, themes/, perfectwork/) for a folder named module_name
        containing __manifest__.py or __openerp__.py.
        Returns the relative Path from addons_path (e.g. Path('customers/perfectwork_sg_be')).
        """
        if not addons_path.exists():
            return None

        # Check top-level subdirectories and categories
        for entry in sorted(addons_path.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            # Direct match at addons root
            if entry.name == module_name and (
                (entry / "__manifest__.py").exists() or (entry / "__openerp__.py").exists()
            ):
                return entry.relative_to(addons_path)
            # Search within category directory (e.g. customers, OCA, SYC, etc.)
            for root, dirs, files in os.walk(entry, followlinks=False):
                if os.path.basename(root) == module_name:
                    if "__manifest__.py" in files or "__openerp__.py" in files:
                        return Path(root).relative_to(addons_path)
        return None

    def _sync_single_module_to_server(
        self, host: str, version: str, module_rel_path: Path, port: int, dry_run: bool, verbose: bool
    ) -> bool:
        """Sync a single module from PW_ADDONS to remote server."""
        source_addons_path = get_addons_path(version)
        source_module_path = source_addons_path / module_rel_path

        remote_host = get_remote_host(host)
        remote_addons_dir = get_remote_addons_path(version)
        remote_module_dir = f"{remote_addons_dir}/{module_rel_path}"
        remote_parent_dir = str(Path(remote_module_dir).parent)

        if not source_module_path.exists():
            rprint(f"[red]Error:[/red] Module path {source_module_path} does not exist")
            return False

        # Ensure remote parent directory exists (e.g. /var/lib/perfectwork/PW_ADDONS.5.0/customers)
        if not self._ensure_remote_dir(remote_host, remote_parent_dir, port, dry_run, verbose):
            return False

        # Build rsync command
        rsync_cmd = get_rsync_command_base(port, dry_run)
        rsync_cmd.insert(1, "--copy-links")
        rsync_cmd.extend(["--exclude", ".git", "--exclude", "__pycache__"])
        rsync_cmd.extend([f"{source_module_path}/", f"root@{remote_host}:{remote_module_dir}/"])

        if verbose or dry_run:
            rprint(f"[dim]Running: {' '.join(rsync_cmd)}[/dim]")

        try:
            result = subprocess.run(rsync_cmd, capture_output=True, text=True)
            if verbose and result.stdout:
                rprint(f"[dim]{result.stdout}[/dim]")
            if result.returncode != 0:
                rprint(f"[red]Error syncing module {module_rel_path}:[/red] {result.stderr}")
                return False
            return True
        except Exception as e:
            rprint(f"[red]Error during module sync:[/red] {str(e)}")
            return False

    def _cleanup_temp_files(self, version: str):
        """Clean up temporary files for specific version."""
        temp_pw_path = self.temp_dir / f"PW.{version}"
        if temp_pw_path.exists():
            shutil.rmtree(temp_pw_path)

    def _ensure_remote_dir(self, remote_host: str, remote_dir: str, port: int, dry_run: bool, verbose: bool) -> bool:
        """Ensure the remote directory exists by creating it with mkdir -p over SSH.

        Args:
            remote_host: Fully qualified remote host (e.g., sg07.ansis.com.sg)
            remote_dir: Remote directory path to create
            port: SSH port
            dry_run: If True, only print the command without executing
            verbose: If True, print additional logs
        Returns:
            bool: True if directory exists or was created successfully, False otherwise.
        """
        mkdir_cmd = ["ssh", f"-p{port}", f"root@{remote_host}", f"mkdir -p '{remote_dir}'"]

        if verbose or dry_run:
            rprint(f"[dim]Ensuring remote directory: {' '.join(mkdir_cmd)}[/dim]")

        if dry_run:
            # In dry-run, assume success
            return True

        try:
            result = subprocess.run(mkdir_cmd, capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                err = result.stderr.strip() or result.stdout.strip()
                rprint(f"[red]Error ensuring remote directory {remote_dir}:[/red] {err}")
                return False
            return True
        except subprocess.TimeoutExpired:
            rprint(f"[red]Error:[/red] SSH to {remote_host} timed out while creating {remote_dir}")
            return False
        except Exception as e:
            rprint(f"[red]Error creating remote directory {remote_dir}:[/red] {str(e)}")
            return False

    def check_status(self, host: str, version: str, port: int) -> Optional[Dict[str, Any]]:
        """Check the status of PW files on remote server."""
        try:
            # Check if PW directory exists and get basic info
            ssh_cmd = [
                "ssh",
                f"-p{port}",
                f"root@{host}.ansis.com.sg",
                f"ls -la /var/lib/perfectwork/PW.{version}/ 2>/dev/null | head -5",
            ]

            result = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=30)

            if result.returncode == 0:
                return {
                    "status": "available",
                    "path": f"/var/lib/perfectwork/PW.{version}/",
                    "details": result.stdout.strip(),
                }
            else:
                return None

        except subprocess.TimeoutExpired:
            rprint(f"[yellow]Warning:[/yellow] Connection to {host} timed out")
            return None
        except Exception as e:
            rprint(f"[red]Error checking status:[/red] {str(e)}")
            return None

    def clean_temp_files(self, version: Optional[str] = None, all_versions: bool = False) -> List[str]:
        """Clean temporary sync files."""
        cleaned = []

        try:
            if all_versions:
                if self.temp_dir.exists():
                    for item in self.temp_dir.iterdir():
                        if item.is_dir() and item.name.startswith("PW."):
                            shutil.rmtree(item)
                            cleaned.append(str(item))
            elif version:
                temp_pw_path = self.temp_dir / f"PW.{version}"
                if temp_pw_path.exists():
                    shutil.rmtree(temp_pw_path)
                    cleaned.append(str(temp_pw_path))

            return cleaned

        except Exception as e:
            rprint(f"[red]Error cleaning temp files:[/red] {str(e)}")
            return []
