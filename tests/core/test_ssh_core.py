"""Unit tests for consolidated Core SSHManager (shim parity, PEM keys, PTY channel)."""

from __future__ import annotations

from unittest.mock import MagicMock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

import cstation.core.ssh as core_ssh
import cstation.ssh as legacy_ssh


def test_legacy_ssh_shim_identity():
    assert legacy_ssh.SSHManager is core_ssh.SSHManager


def test_in_memory_pem_key_loading_and_connection():
    private_key = ed25519.Ed25519PrivateKey.generate()
    pem_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pem_str = pem_bytes.decode("utf-8")

    pkey = core_ssh._load_pkey_from_pem(pem_str)
    assert pkey is not None

    mgr = core_ssh.SSHManager(host="10.0.0.1", user="root", port=22, private_key_pem=pem_str)
    conn = mgr.connection
    assert conn.connect_kwargs["pkey"] is not None
    assert conn.connect_kwargs["look_for_keys"] is False
    assert conn.connect_kwargs["allow_agent"] is False


def test_open_pty_channel_invokes_shell():
    mgr = core_ssh.SSHManager(host="10.0.0.1", user="root", port=22)
    fake_chan = MagicMock()
    fake_transport = MagicMock()
    fake_transport.open_session.return_value = fake_chan
    fake_conn = MagicMock()
    fake_conn.transport = fake_transport
    mgr._conn = fake_conn

    chan = mgr.open_pty_channel(term="xterm-256color", cols=100, rows=40)
    assert chan is fake_chan
    fake_conn.open.assert_called_once()
    fake_chan.get_pty.assert_called_once_with(term="xterm-256color", width=100, height=40)
    fake_chan.invoke_shell.assert_called_once()
