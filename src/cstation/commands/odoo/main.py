from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import List, Optional

import typer
import yaml
from rich.console import Console

from cstation.config import get_vps_secrets, get_config
from cstation.models import ContainerConfig
from cstation.commands.vps.main import _resolve_vps_dir, _load_vps_config, _ssh_from_config
from cstation.commands.pw.sync import PWSync
from cstation.completions import complete_vps_name, complete_container_name

console = Console()

odoo_app = typer.Typer(
    name="odoo",
    help="Odoo database backup, restore, and source code sync",
    invoke_without_command=True,
)

BACKUP_DIRS = ["/var/lib/odoo/backups", "/var/lib/odoo/backup"]


@odoo_app.callback()
def odoo_callback(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


@odoo_app.command("backup")
def odoo_backup(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: str = typer.Argument(..., help="Odoo container name", autocompletion=complete_container_name),
    dbname: str = typer.Argument(..., help="Database name to back up"),
    keep: Optional[int] = typer.Option(
        None, "--keep", "-k", help="Number of recent backups to retain in container (pruning older archives)"
    ),
) -> None:
    """Download the latest Odoo auto_backup zip from a remote container to the local machine."""
    vps_dir = _resolve_vps_dir(Path(vps))
    vps_data = _load_vps_config(vps_dir)
    identity_name = vps_data.identity.name
    ssh = _ssh_from_config(vps_data)

    console.print(f"\n[bold]Odoo Backup: {identity_name}[/bold]\n")

    backup_path = None
    for d in BACKUP_DIRS:
        for pattern in [f"{dbname}_*.zip", f"*_{dbname}.zip", f"*{dbname}*.zip", f"{dbname}*.zip"]:
            result = ssh.run(
                f"docker exec {container} sh -c 'ls -1t {d}/{pattern} 2>/dev/null | head -1'",
                hide=True,
            )
            if result and getattr(result, "stdout", "").strip():
                backup_path = result.stdout.strip()
                break
        if backup_path:
            break

    if not backup_path:
        # Check all recent zips and verify db_name in manifest.json
        for d in BACKUP_DIRS:
            result = ssh.run(
                f"docker exec {container} sh -c 'ls -1t {d}/*.zip 2>/dev/null | head -5'",
                hide=True,
            )
            if result and getattr(result, "stdout", "").strip():
                for candidate in result.stdout.strip().splitlines():
                    cand = candidate.strip()
                    if not cand:
                        continue
                    manifest_cmd = (
                        f'docker exec {container} python3 -c "'
                        f"import zipfile, json\n"
                        f"try:\n"
                        f"    zf = zipfile.ZipFile('{cand}')\n"
                        f"    m = json.loads(zf.read('manifest.json').decode())\n"
                        f"    print(m.get('db_name', ''))\n"
                        f"except Exception:\n"
                        f'    pass"'
                    )
                    man_res = ssh.run(manifest_cmd, hide=True)
                    if man_res and getattr(man_res, "stdout", "").strip().lower() == dbname.lower():
                        backup_path = cand
                        break
            if backup_path:
                break

    if not backup_path:
        console.print(f"[red]✗[/red] No backups found for database '{dbname}' in container '{container}'")
        console.print("[dim]Searched: " + ", ".join(BACKUP_DIRS) + "[/dim]")
        raise typer.Exit(1)

    console.print(f"  [green]✓[/green] Found backup: {backup_path}")

    result = ssh.run(
        f"docker exec {container} sh -c 'stat -c \"%s\" {backup_path} 2>/dev/null'",
        hide=True,
    )
    file_size = 0
    if result and getattr(result, "stdout", "").strip():
        try:
            file_size = int(result.stdout.strip())
        except ValueError:
            pass

    if file_size > 0:
        size_mb = file_size / (1024 * 1024)
        size_str = f"{size_mb:.1f}MB" if size_mb < 1024 else f"{size_mb / 1024:.1f}GB"
        console.print(f"  Size: {size_str}")
    else:
        size_str = "unknown size"

    backup_basename = backup_path.rsplit("/", 1)[-1]
    host_tmp = f"/tmp/{backup_basename}"
    console.print("  [dim]Copying from container to host...[/dim]")
    result = ssh.run(f"docker cp {container}:{backup_path} {host_tmp}", sudo=True)
    if not result or getattr(result, "exited", 1) != 0:
        console.print("[red]✗[/red] Failed to copy backup from container")
        raise typer.Exit(1)

    local_path = Path.cwd() / backup_basename
    console.print("  [dim]Downloading to local machine...[/dim]")
    try:
        ssh.get(host_tmp, str(local_path))
    except Exception as e:
        console.print(f"[red]✗[/red] Failed to download backup: {e}")
        ssh.run(f"rm -f {host_tmp}", sudo=True)
        raise typer.Exit(1)

    ssh.run(f"rm -f {host_tmp}", sudo=True)

    actual_size = local_path.stat().st_size if local_path.exists() else 0
    if actual_size > 0:
        actual_mb = actual_size / (1024 * 1024)
        actual_str = f"{actual_mb:.1f}MB" if actual_mb < 1024 else f"{actual_mb / 1024:.1f}GB"
    else:
        actual_str = size_str

    console.print(f"  [green]✓[/green] Saved to: {local_path} ({actual_str})")

    # Prune old backups in container if --keep is specified
    if keep and keep > 0:
        for d in BACKUP_DIRS:
            list_res = ssh.run(f"docker exec {container} sh -c 'ls -1t {d}/*.zip 2>/dev/null'", hide=True)
            if list_res and getattr(list_res, "stdout", "").strip():
                all_files = [f.strip() for f in list_res.stdout.strip().splitlines() if f.strip()]
                if len(all_files) > keep:
                    to_prune = all_files[keep:]
                    prune_cmd = f"docker exec {container} rm -f " + " ".join(to_prune)
                    ssh.run(prune_cmd, sudo=True)
                    console.print(
                        f"  [green]✓[/green] Pruned {len(to_prune)} old backup archive(s), retained latest {keep}"
                    )


@odoo_app.command("restore")
def odoo_restore(
    vps: str = typer.Argument(..., help="Destination VPS name or directory path", autocompletion=complete_vps_name),
    container: str = typer.Argument(..., help="Destination Odoo container name", autocompletion=complete_container_name),
    backup_file: Optional[str] = typer.Argument(
        None, help="Local backup zip file path (optional; auto-prompts if omitted)"
    ),
    dest_db: Optional[str] = typer.Option(
        None, "--dest-db", "-d", help="Destination database name (defaults to source db name from manifest)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Restore an Odoo backup zip to a remote VPS."""
    if not backup_file:
        cwd_zips = sorted(
            [f for f in Path.cwd().glob("*.zip") if not f.name.startswith(".")],
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )
        if not cwd_zips:
            console.print("[red]✗[/red] No backup zip files found in current directory. Please specify a file path.")
            raise typer.Exit(1)
        if len(cwd_zips) == 1 and yes:
            local_path = cwd_zips[0]
            console.print(f"  [dim]Auto-selected only available backup: {local_path.name}[/dim]")
        else:
            console.print("\n[bold cyan]Available Local Backups:[/bold cyan]")
            import datetime

            for idx, f in enumerate(cwd_zips, 1):
                size_mb = f.stat().st_size / (1024 * 1024)
                mtime = datetime.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                console.print(f"  [{idx}] [bold]{f.name}[/bold] ({size_mb:.1f}MB, {mtime})")
            choice = typer.prompt("\nSelect backup to restore", type=int, default=1)
            if choice < 1 or choice > len(cwd_zips):
                console.print("[red]✗[/red] Invalid selection.")
                raise typer.Exit(1)
            local_path = cwd_zips[choice - 1]
    else:
        local_path = Path(backup_file)

    if not local_path.exists():
        console.print(f"[red]✗[/red] Backup file not found: {local_path}")
        raise typer.Exit(1)

    try:
        with zipfile.ZipFile(str(local_path)) as zf:
            if "manifest.json" not in zf.namelist():
                console.print("[red]✗[/red] Invalid Odoo backup: manifest.json not found")
                raise typer.Exit(1)
            manifest = json.loads(zf.read("manifest.json"))
            if "odoo_dump" in manifest and str(manifest.get("odoo_dump")) not in ("1", "True", "true"):
                console.print("[red]✗[/red] Invalid Odoo backup: not an Odoo dump")
                raise typer.Exit(1)
            source_db = manifest.get("db_name", "unknown")
            odoo_version = manifest.get("version", "unknown")
    except zipfile.BadZipFile:
        console.print(f"[red]✗[/red] Not a valid zip file: {local_path}")
        raise typer.Exit(1)

    dest_dbname = dest_db or source_db

    vps_dir = _resolve_vps_dir(Path(vps))
    vps_data = _load_vps_config(vps_dir)
    identity_name = vps_data.identity.name
    ssh = _ssh_from_config(vps_data)

    frag_path = vps_dir / f"{container}.yaml"
    if not frag_path.exists():
        console.print(f"[red]✗[/red] Fragment not found: {frag_path}")
        raise typer.Exit(1)

    with frag_path.open("r", encoding="utf-8") as f:
        frag_dict = yaml.safe_load(f)

    from pydantic import ValidationError

    try:
        frag_config = ContainerConfig(**frag_dict)
    except ValidationError as e:
        console.print(f"[red]✗[/red] Fragment validation failed for {frag_path}:")
        for error in e.errors():
            loc = ".".join(str(l) for l in error["loc"])
            msg = error["msg"]
            console.print(f"  - [bold]{loc}[/bold]: {msg}")
        raise typer.Exit(6)

    db_container = frag_config.env.get("HOST")
    if not db_container:
        console.print("[red]✗[/red] Fragment missing env.HOST (database container)")
        raise typer.Exit(1)

    db_user = (frag_config.odoo_conf or {}).get("db_user") or frag_config.env.get("USER")
    owner = frag_config.owner or "100:101"

    secrets = get_vps_secrets(identity_name, container)
    db_password = secrets.get("PASSWORD") or frag_config.env.get("PASSWORD")

    data_volume = None
    for vol in frag_config.volumes:
        parts = vol.split(":")
        if len(parts) >= 2 and parts[1] == "/var/lib/odoo":
            data_volume = parts[0]
    if not data_volume:
        console.print("[red]✗[/red] Could not determine data volume path from fragment")
        raise typer.Exit(1)

    console.print(f"\n[bold]Odoo Restore: {identity_name}[/bold]\n")
    console.print(f"  Source database:  {source_db} (Odoo {odoo_version})")
    console.print(f"  Destination DB:   {dest_dbname}")
    console.print(f"  DB container:    {db_container}")
    console.print(f"  DB owner:        {db_user}")
    console.print(f"  Data volume:     {data_volume}")
    console.print(f"  Backup file:      {local_path.name}")
    console.print()

    if not yes:
        confirm = typer.confirm("Proceed with restore?", default=False)
        if not confirm:
            console.print("[dim]Aborted.[/dim]")
            raise typer.Exit(0)

    backup_filename = local_path.name
    host_tmp = f"/tmp/{backup_filename}"
    restore_dir = f"/tmp/{dest_dbname}_restore"
    filestore_dir = f"{data_volume}/filestore/{dest_dbname}"

    console.print(f"  [dim]Uploading backup to {ssh.host}...[/dim]")
    ssh.put(str(local_path), host_tmp)

    console.print("  [dim]Extracting backup on host...[/dim]")
    ssh.run(f"rm -rf {restore_dir}", sudo=True)
    ssh.run(f"mkdir -p {restore_dir}", sudo=True)
    extract_res = ssh.run(
        f"python3 -c \"import zipfile; zipfile.ZipFile('{host_tmp}').extractall('{restore_dir}')\"",
        sudo=True,
    )
    ssh.run(f"rm -f {host_tmp}", sudo=True)
    if extract_res and getattr(extract_res, "exited", 0) != 0:
        console.print(f"[red]✗[/red] Failed to extract backup on host: {getattr(extract_res, 'stderr', '')}")
        raise typer.Exit(1)

    console.print(f"  [dim]Creating database {dest_dbname}...[/dim]")
    # Auto-refresh template1 collation to avoid collation version mismatch errors on PG15+
    ssh.run(
        f'docker exec {db_container} psql -U postgres -d template1 -c "ALTER DATABASE template1 REFRESH COLLATION VERSION;" 2>/dev/null || true',
        sudo=True,
        hide=True,
    )

    check_sql = f"SELECT 1 FROM pg_database WHERE datname='{dest_dbname}'"
    check_result = ssh.run(
        f'docker exec {db_container} psql -U postgres -t -c "{check_sql}" 2>/dev/null',
        hide=True,
        sudo=True,
    )
    db_exists = "1" in (getattr(check_result, "stdout", "").strip() if check_result else "")

    if db_exists:
        console.print(f"  [yellow]⚠[/yellow] Database {dest_dbname} already exists. Dropping and recreating...")
        ssh.run(f"docker stop {container} 2>/dev/null || true", sudo=True)
        ssh.run(
            f"docker exec {db_container} psql -U postgres -c"
            f' "REVOKE CONNECT ON DATABASE \\"{dest_dbname}\\" FROM PUBLIC;" 2>/dev/null',
            sudo=True,
        )
        ssh.run(
            f"docker exec {db_container} psql -U postgres -c"
            f" \"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{dest_dbname}';\" 2>/dev/null",
            sudo=True,
        )
        ssh.run(
            f'docker exec {db_container} psql -U postgres -c "DROP DATABASE IF EXISTS \\"{dest_dbname}\\" WITH (FORCE);" 2>/dev/null'
            f' || docker exec {db_container} psql -U postgres -c "DROP DATABASE IF EXISTS \\"{dest_dbname}\\";" 2>/dev/null',
            sudo=True,
        )

    create_res = ssh.run(
        f'docker exec {db_container} psql -U postgres -c "CREATE DATABASE \\"{dest_dbname}\\" OWNER \\"{db_user}\\";"',
        sudo=True,
    )
    if create_res and getattr(create_res, "exited", 0) != 0:
        console.print(f"[red]✗[/red] Failed to create database {dest_dbname}: {getattr(create_res, 'stderr', '')}")
        raise typer.Exit(1)
    console.print(f"  [green]✓[/green] Created database {dest_dbname}")

    if db_password:
        escaped_password = db_password.replace("'", "''")
        check_user_sql = f"SELECT 1 FROM pg_roles WHERE rolname='{db_user}'"
        user_result = ssh.run(
            f'docker exec {db_container} psql -U postgres -t -c "{check_user_sql}" 2>/dev/null',
            hide=True,
            sudo=True,
        )
        user_exists = "1" in (getattr(user_result, "stdout", "").strip() if user_result else "")
        if not user_exists:
            ssh.run(
                f"docker exec {db_container} psql -U postgres -c"
                f' "CREATE USER \\"{db_user}\\" WITH PASSWORD \'{escaped_password}\' SUPERUSER;" 2>/dev/null',
                sudo=True,
            )
        else:
            ssh.run(
                f"docker exec {db_container} psql -U postgres -c"
                f' "ALTER USER \\"{db_user}\\" WITH PASSWORD \'{escaped_password}\';" 2>/dev/null',
                sudo=True,
            )

    console.print(f"  [dim]Restoring dump.sql into {dest_dbname}...[/dim]")
    dump_path = f"{restore_dir}/dump.sql"
    dump_res = ssh.run(
        f"docker exec -i {db_container} psql -U postgres -d {dest_dbname} < {dump_path}",
        sudo=True,
        hide=True,
    )
    if dump_res and getattr(dump_res, "exited", 0) != 0:
        console.print(
            f"[red]✗[/red] Failed to restore dump.sql into database {dest_dbname}: {getattr(dump_res, 'stderr', '')}"
        )
        raise typer.Exit(1)
    console.print(f"  [green]✓[/green] Restored dump.sql into {dest_dbname}")

    console.print(f"  [dim]Reassigning table ownership to {db_user}...[/dim]")
    ssh.run(
        f"docker exec {db_container} psql -U postgres -d {dest_dbname}"
        f' -c "REASSIGN OWNED BY CURRENT_USER TO \\"{db_user}\\";"',
        sudo=True,
    )
    ssh.run(
        f"docker exec {db_container} psql -U postgres -d {dest_dbname}"
        f' -c "GRANT ALL PRIVILEGES ON DATABASE \\"{dest_dbname}\\" TO \\"{db_user}\\";"',
        sudo=True,
    )
    ssh.run(
        f"docker exec {db_container} psql -U postgres -d {dest_dbname}"
        f' -c "GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO \\"{db_user}\\";"',
        sudo=True,
    )
    ssh.run(
        f"docker exec {db_container} psql -U postgres -d {dest_dbname}"
        f' -c "GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO \\"{db_user}\\";"',
        sudo=True,
    )
    ssh.run(
        f"docker exec {db_container} psql -U postgres -d {dest_dbname}"
        f' -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON TABLES TO \\"{db_user}\\";"',
        sudo=True,
    )
    ssh.run(
        f"docker exec {db_container} psql -U postgres -d {dest_dbname}"
        f' -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON SEQUENCES TO \\"{db_user}\\";"',
        sudo=True,
    )
    console.print(f"  [green]✓[/green] Reassigned ownership to {db_user}")

    console.print("  [dim]Copying filestore...[/dim]")
    ssh.run(f"mkdir -p {filestore_dir}", sudo=True)
    source_filestore = f"{restore_dir}/filestore"
    ssh.run(f"cp -r {source_filestore}/* {filestore_dir}/", sudo=True)
    console.print("  [green]✓[/green] Copied filestore")

    console.print("  [dim]Creating checklist directory...[/dim]")
    ssh.run(f"mkdir -p {filestore_dir}/checklist", sudo=True)
    ssh.run(
        f"bash -c 'cd {filestore_dir}/checklist && for i in $(seq 0 255); do mkdir -p $(printf \"%02x\" $i); done'",
        sudo=True,
    )
    console.print("  [green]✓[/green] Created checklist directory (256 subdirs)")

    owner_parts = owner.split(":")
    ssh.run(f"chown -R {owner_parts[0]}:{owner_parts[1]} {filestore_dir}", sudo=True)
    console.print(f"  [green]✓[/green] Set filestore ownership to {owner}")

    console.print("  [dim]Cleaning up temp files...[/dim]")
    ssh.run(f"rm -rf {restore_dir}", sudo=True)

    compose_path = f"/var/lib/{container}/docker-compose.yml"
    console.print(f"  [dim]Restarting {container}...[/dim]")
    ssh.run(
        f"test -f {compose_path} && (docker compose -f {compose_path} restart || docker compose -f {compose_path} up -d) || (docker restart {container} || docker start {container})",
        sudo=True,
    )
    console.print(f"  [green]✓[/green] Restarted {container}")

    console.print("\n[bold green]✓ Restore complete![/bold green]")
    console.print(f"  Database: {dest_dbname}")
    console.print(f"  Container: {container}")
    console.print(f"  VPS: {identity_name}")


@odoo_app.command("update")
def odoo_update(
    vps: str = typer.Argument(..., help="VPS name or directory path", autocompletion=complete_vps_name),
    container: str = typer.Argument(..., help="Odoo container name", autocompletion=complete_container_name),
    dbname: str = typer.Option(..., "--dbname", "-d", help="Database name to update"),
    modules: str = typer.Option(
        "all", "--modules", "-m", help="Comma-separated module names to update (e.g. 'all', 'perfectwork_sg_be')"
    ),
    install: Optional[str] = typer.Option(
        None, "--install", "-i", help="Optional comma-separated module names to install"
    ),
    restart: bool = typer.Option(True, "--restart/--no-restart", help="Restart container after update completes"),
) -> None:
    """Run an Odoo database module upgrade or installation directly inside a remote container."""
    vps_dir = _resolve_vps_dir(Path(vps))
    vps_data = _load_vps_config(vps_dir)
    identity_name = vps_data.identity.name
    ssh = _ssh_from_config(vps_data)

    console.print(f"\n[bold]Odoo Module Update: {identity_name}[/bold]\n")
    console.print(f"  Container:  {container}")
    console.print(f"  Database:   {dbname}")
    console.print(f"  Update:     {modules}")
    if install:
        console.print(f"  Install:    {install}")
    console.print()

    # Check if container is running
    check_running = ssh.run(
        f"docker inspect -f '{{{{.State.Running}}}}' {container} 2>/dev/null",
        hide=True,
        sudo=True,
    )
    is_running = (getattr(check_running, "stdout", "").strip() == "true") if check_running else False
    if not is_running:
        console.print(f"[red]✗[/red] Container '{container}' is not running on {identity_name}")
        raise typer.Exit(1)

    cmd_parts = ["odoo", f"-d {dbname}", f"-u {modules}", "--stop-after-init"]
    if install:
        cmd_parts.append(f"-i {install}")
    odoo_cmd = " ".join(cmd_parts)

    console.print(f"  [dim]Running upgrade: docker exec {container} {odoo_cmd}...[/dim]")
    update_res = ssh.run(
        f"docker exec {container} {odoo_cmd}",
        sudo=True,
    )
    if update_res and getattr(update_res, "exited", 0) != 0:
        console.print("[red]✗[/red] Odoo update command failed")
        raise typer.Exit(1)

    console.print("  [green]✓[/green] Module update completed successfully")

    if restart:
        console.print(f"  [dim]Restarting {container}...[/dim]")
        compose_path = f"/var/lib/{container}/docker-compose.yml"
        ssh.run(
            f"test -f {compose_path} && docker compose -f {compose_path} restart || docker restart {container}",
            sudo=True,
        )
        console.print(f"  [green]✓[/green] Restarted {container}")

    console.print(f"\n[bold green]✓ Update complete on {identity_name}![/bold green]")


@odoo_app.command("sync")
def odoo_sync(
    host: str = typer.Argument(..., help="Target hostname (e.g. sg06)", autocompletion=complete_vps_name),
    version: str = typer.Argument(..., help="PW version (e.g. 3.0, 18.0)"),
    module: Optional[str] = typer.Option(
        None, "--module", "-m", help="Specific module to sync (auto-discovers location across PW_ADDONS)"
    ),
    folder: Optional[str] = typer.Option(
        None, "--folder", "-F", help="Specific folder inside PW_ADDONS to sync (e.g. 'OCA', 'customers')"
    ),
    exclude: Optional[List[str]] = typer.Option(
        None,
        "--exclude",
        "-x",
        help="Exclude PW_ADDONS folder(s) from sync (repeatable; 'ansis' is excluded by default on full sync)",
    ),
    no_default_excludes: bool = typer.Option(
        False,
        "--no-default-excludes",
        help="Include default-excluded folders (e.g. 'ansis') during full sync",
    ),
    port: int = typer.Option(22, "--port", "-p", help="SSH port"),
    dry_run: bool = typer.Option(False, "--dry-run", "-n", help="Show what would be synced without executing"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable verbose output"),
    force: bool = typer.Option(
        False, "--force", "-f", help="Bypass pre-sync safety checks (dirty git repos, syntax errors)"
    ),
) -> None:
    """Sync Odoo PW source code and addons to a VPS for Docker container access."""
    if module and folder:
        console.print("[red]✗[/red] Cannot specify both --module and --folder.")
        raise typer.Exit(1)

    config = get_config()
    pw_sync = PWSync(config, console)

    try:
        success = pw_sync.sync_files(
            host=host,
            version=version,
            port=port,
            module=module,
            folder=folder,
            exclude=exclude,
            no_default_excludes=no_default_excludes,
            dry_run=dry_run,
            verbose=verbose,
            exclude_cache=True,
            progress=None,
            force=force,
        )
        if success:
            if module:
                console.print(f"[green]✓[/green] Synced module [bold]{module}[/bold] in PW_ADDONS.{version} to {host}")
            elif folder:
                console.print(f"[green]✓[/green] Synced folder [bold]{folder}[/bold] in PW_ADDONS.{version} to {host}")
            else:
                console.print(f"[green]✓[/green] Synced PW.{version} and PW_ADDONS.{version} to {host}")
        else:
            console.print(f"[red]✗[/red] Sync failed for {host}")
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1)
