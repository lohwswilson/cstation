#!/usr/bin/env python3
"""
Core SSH Management Module for CStation.

Handles remote command execution, batch round-trips, file transfers,
in-memory PEM keys (from SecretsVault), and interactive PTY channels
via fabric/paramiko.
"""

from __future__ import annotations

import io
import shlex
import subprocess
import uuid
from typing import Any, Dict, Optional

from fabric import Connection
from invoke import UnexpectedExit
from rich.console import Console

console = Console()


def _load_pkey_from_pem(pem: str, passphrase: Optional[str] = None) -> Any:
    """Parse an SSH private key PEM string into a Paramiko PKey in memory."""
    import paramiko

    key_classes = []
    for attr in ("Ed25519Key", "RSAKey", "ECDSAKey"):
        cls = getattr(paramiko, attr, None)
        if cls is not None:
            key_classes.append(cls)

    last_err: Optional[Exception] = None
    for cls in key_classes:
        try:
            return cls.from_private_key(io.StringIO(pem), password=passphrase)
        except Exception as exc:
            last_err = exc
    raise ValueError(f"Unsupported or invalid SSH private key PEM: {last_err}")


class SSHManager:
    """Manages SSH connections, batch execution, file transfers, and PTY channels."""

    def __init__(
        self,
        host: str,
        user: Optional[str] = None,
        key_filename: Optional[str] = None,
        port: Optional[int] = None,
        *,
        private_key_pem: Optional[str] = None,
        key_passphrase: Optional[str] = None,
    ) -> None:
        self.host = host
        self.user = user
        self.key_filename = key_filename
        self.port = port
        self.private_key_pem = private_key_pem
        self.key_passphrase = key_passphrase
        self._conn: Optional[Connection] = None

    @property
    def connection(self) -> Connection:
        if self._conn is None:
            connect_kwargs: dict[str, Any] = {
                "timeout": 10,
                "banner_timeout": 10,
                "auth_timeout": 10,
            }
            if self.private_key_pem:
                connect_kwargs["pkey"] = _load_pkey_from_pem(self.private_key_pem, self.key_passphrase)
                connect_kwargs["look_for_keys"] = False
                connect_kwargs["allow_agent"] = False
            elif self.key_filename:
                connect_kwargs["key_filename"] = self.key_filename

            self._conn = Connection(
                host=self.host,
                user=self.user,
                port=self.port,
                connect_kwargs=connect_kwargs,
            )
        return self._conn

    def run(self, command: str, hide: bool = True, sudo: bool = False) -> Any:
        """Execute a single command."""
        try:
            if sudo and self.user != "root" and self.host not in ("127.0.0.1", "localhost"):
                return self.connection.sudo(command, hide=hide, warn=True)
            return self.connection.run(command, hide=hide, warn=True)
        except UnexpectedExit as e:
            msg = f"ERROR: Command failed on {self.host}: {e.result.stderr or e.result.stdout}"
            console.print(f"[red]{msg}[/red]")
            return e.result
        except Exception as e:
            msg = f"ERROR: SSH connection/execution failed for {self.host}: {e}"
            console.print(f"[red]{msg}[/red]")
            return None

    def run_batch(self, commands: Dict[str, str], sudo: bool = False) -> Dict[str, str]:
        """Execute multiple commands in a single SSH round-trip returning key -> stdout."""
        separator = "==CS_SEP=="
        keys = list(commands.keys())
        parts = [f"{{ {cmd} ; }} 2>&1" for cmd in commands.values()]
        bundled_cmd = f" ; echo '{separator}' ; ".join(parts)

        result = self.run(bundled_cmd, sudo=sudo)
        if result is None:
            return {key: "" for key in keys}

        stdout = getattr(result, "stdout", "") or ""
        if not stdout:
            return {key: "" for key in keys}

        outputs = stdout.split(separator)
        res = {}
        for i, key in enumerate(keys):
            res[key] = outputs[i].strip() if i < len(outputs) else ""
        return res

    def open_pty_channel(
        self,
        *,
        term: str = "xterm-256color",
        cols: int = 120,
        rows: int = 36,
    ) -> Any:
        """Open an interactive Paramiko PTY shell channel for WebSocket/terminal streaming."""
        self.connection.open()
        transport = self.connection.transport
        if transport is None:
            raise RuntimeError(f"SSH transport unavailable for {self.host}")
        chan = transport.open_session()
        chan.get_pty(term=term, width=cols, height=rows)
        chan.invoke_shell()
        return chan

    def setup_ssh_key(self, public_key: str, remote_user: str = "root") -> bool:
        """Ensure an SSH public key is present in remote ~/.ssh/authorized_keys."""
        try:
            clean_key = public_key.strip()
            if not clean_key:
                return False

            quoted_key = shlex.quote(clean_key)
            self.run("mkdir -p ~/.ssh && chmod 700 ~/.ssh", sudo=True)
            check_cmd = (
                f"grep -qxF {quoted_key} ~/.ssh/authorized_keys 2>/dev/null "
                f"|| echo {quoted_key} >> ~/.ssh/authorized_keys"
            )
            self.run(check_cmd, sudo=True)
            self.run("chmod 600 ~/.ssh/authorized_keys", sudo=True)
            return True
        except Exception as e:
            console.print(f"[red]Failed to setup SSH key: {e}[/red]")
            return False

    def ping(self) -> bool:
        """Verify SSH connectivity to the host."""
        try:
            result = self.run("echo pong")
            return result is not None and "pong" in result.stdout
        except Exception:
            return False

    def put(self, local_path: str, remote_path: str) -> bool:
        """Upload a file to the remote host (SFTP for in-memory keys, scp otherwise)."""
        try:
            if self.private_key_pem and not self.key_filename:
                self.connection.put(local_path, remote_path)
                return True
            cmd = ["scp"]
            if self.port and self.port != 22:
                cmd.extend(["-P", str(self.port)])
            if self.key_filename:
                cmd.extend(["-i", self.key_filename])
            user_host = f"{self.user}@{self.host}" if self.user else self.host
            cmd.extend([local_path, f"{user_host}:{remote_path}"])
            result = subprocess.run(cmd, timeout=5400)
            if result.returncode != 0:
                console.print(f"[red]Failed to upload {local_path} to {remote_path}[/red]")
                return False
            return True
        except subprocess.TimeoutExpired:
            console.print(f"[red]Upload timed out after 90 minutes: {local_path}[/red]")
            return False
        except Exception as e:
            console.print(f"[red]Failed to upload {local_path} to {remote_path}: {e}[/red]")
            return False

    def get(self, remote_path: str, local_path: str) -> bool:
        """Download a file from the remote host (SFTP for in-memory keys, scp otherwise)."""
        try:
            if self.private_key_pem and not self.key_filename:
                self.connection.get(remote_path, local_path)
                return True
            cmd = ["scp"]
            if self.port and self.port != 22:
                cmd.extend(["-P", str(self.port)])
            if self.key_filename:
                cmd.extend(["-i", self.key_filename])
            user_host = f"{self.user}@{self.host}" if self.user else self.host
            cmd.extend([f"{user_host}:{remote_path}", local_path])
            result = subprocess.run(cmd, timeout=5400)
            if result.returncode != 0:
                console.print(f"[red]Failed to download {remote_path} to {local_path}[/red]")
                return False
            return True
        except subprocess.TimeoutExpired:
            console.print(f"[red]Download timed out after 90 minutes: {remote_path}[/red]")
            return False
        except Exception as e:
            console.print(f"[red]Failed to download {remote_path} to {local_path}: {e}[/red]")
            return False

    def write_file(self, content: str, remote_path: str, mode: str = "0600", sudo: bool = False) -> bool:
        """Write string content to a remote file safely."""
        try:
            if sudo:
                tmp_remote = f"/tmp/.cs_tmp_{uuid.uuid4().hex[:12]}"
                f = io.StringIO(content)
                self.connection.put(f, tmp_remote)
                self.run(f"sudo install -m {mode} {tmp_remote} {remote_path} && rm -f {tmp_remote}", sudo=True)
                return True
            f = io.StringIO(content)
            self.connection.put(f, remote_path)
            self.run(f"chmod {mode} {remote_path}", sudo=False)
            return True
        except Exception as e:
            console.print(f"[red]Failed to write to {remote_path}: {e}[/red]")
            return False
