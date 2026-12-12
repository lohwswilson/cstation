"""Unit tests for AES-256-GCM SecretsVault and KeyProvider chain."""

from __future__ import annotations

import pytest

from cstation.core.db import CoreDB
from cstation.core.vault import (
    ENV_MASTER_KEY,
    EnvKeyProvider,
    SecretsVault,
    VaultError,
    VaultKeyUnavailableError,
    generate_master_key,
)


def test_vault_roundtrip_and_masked_listing(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())
    db = CoreDB(tmp_path / "cstation.db")
    vault = SecretsVault(db, key_provider=EnvKeyProvider())

    sid = vault.set_secret("default", "provider", "cloudflare", "api_token", "cf-super-secret")
    assert sid
    assert vault.get_secret("default", "provider", "cloudflare", "api_token") == "cf-super-secret"

    listed = vault.list_secrets("default", scope_type="provider")
    assert len(listed) == 1
    assert listed[0]["has_value"] is True
    assert "cf-super-secret" not in str(listed[0])
    assert "ciphertext" not in listed[0]

    # Update existing secret reuses row & rotates nonce
    sid2 = vault.set_secret("default", "provider", "cloudflare", "api_token", "cf-rotated")
    assert sid2 == sid
    assert vault.get_secret("default", "provider", "cloudflare", "api_token") == "cf-rotated"

    assert vault.delete_secret("default", "provider", "cloudflare", "api_token") is True
    assert vault.get_secret("default", "provider", "cloudflare", "api_token") is None


def test_vault_aad_prevents_cross_row_swap(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())
    db = CoreDB(tmp_path / "cstation.db")
    vault = SecretsVault(db, key_provider=EnvKeyProvider())

    vault.set_secret("default", "container", "sg01/odoo", "PASSWORD", "secret-a")
    vault.set_secret("default", "container", "sg01/db", "PASSWORD", "secret-b")

    # Swap ciphertext+nonce from db row into odoo row -> AAD verification must reject
    with db.transaction() as conn:
        row_b = conn.execute(
            "SELECT nonce, ciphertext FROM secrets WHERE scope_ref = 'sg01/db'"
        ).fetchone()
        conn.execute(
            "UPDATE secrets SET nonce = ?, ciphertext = ? WHERE scope_ref = 'sg01/odoo'",
            (row_b["nonce"], row_b["ciphertext"]),
        )

    with pytest.raises(VaultError, match="Failed to decrypt"):
        vault.get_secret("default", "container", "sg01/odoo", "PASSWORD")


def test_vault_missing_key_raises(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_MASTER_KEY, raising=False)
    db = CoreDB(tmp_path / "cstation.db")
    vault = SecretsVault(db, key_provider=EnvKeyProvider(), auto_create_key=True)

    assert vault.has_master_key() is False
    with pytest.raises(VaultKeyUnavailableError):
        vault.set_secret("default", "global", "app", "k", "v")
