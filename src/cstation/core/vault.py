"""AES-256-GCM encrypted secrets vault with OS Keychain and env fallback."""

from __future__ import annotations

import base64
import binascii
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .db import CoreDB

KEYCHAIN_SERVICE = "com.perfectwork.cstation"
KEYCHAIN_ACCOUNT = "master_key_v1"
ENV_MASTER_KEY = "CSTATION_MASTER_KEY"


class VaultError(RuntimeError):
    """Base error for SecretsVault operations."""


class VaultKeyUnavailableError(VaultError):
    """Raised when no master key can be loaded or persisted."""


def generate_master_key() -> str:
    """Generate a base64-encoded 256-bit random master key."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _decode_key(raw_b64: str) -> bytes:
    try:
        key = base64.b64decode(raw_b64.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VaultError("Master key is not valid base64.") from exc
    if len(key) != 32:
        raise VaultError(f"Master key must decode to 32 bytes (got {len(key)}).")
    return key


class KeyProvider(Protocol):
    """Backend capable of retrieving and/or storing a 32-byte master key."""

    def get_key(self) -> Optional[bytes]: ...

    def set_key(self, raw: bytes) -> bool: ...


class EnvKeyProvider:
    """Reads base64 32-byte master key from CSTATION_MASTER_KEY."""

    def __init__(self, env_var: str = ENV_MASTER_KEY) -> None:
        self.env_var = env_var

    def get_key(self) -> Optional[bytes]:
        val = os.environ.get(self.env_var)
        if not val:
            return None
        return _decode_key(val)

    def set_key(self, raw: bytes) -> bool:
        return False


class KeyringKeyProvider:
    """Optional `keyring` library provider when installed."""

    def __init__(self, service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT) -> None:
        self.service = service
        self.account = account

    def get_key(self) -> Optional[bytes]:
        try:
            import keyring  # type: ignore[import-not-found]
        except ImportError:
            return None
        try:
            val = keyring.get_password(self.service, self.account)
        except Exception:
            return None
        if not val:
            return None
        return _decode_key(val)

    def set_key(self, raw: bytes) -> bool:
        try:
            import keyring  # type: ignore[import-not-found]
        except ImportError:
            return False
        try:
            keyring.set_password(self.service, self.account, base64.b64encode(raw).decode("ascii"))
            return True
        except Exception:
            return False


class MacOSKeychainProvider:
    """Zero-dependency macOS Keychain backend using /usr/bin/security."""

    def __init__(self, service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT) -> None:
        self.service = service
        self.account = account

    def get_key(self) -> Optional[bytes]:
        if sys.platform != "darwin":
            return None
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", self.service, "-a", self.account, "-w"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        return _decode_key(proc.stdout.strip())

    def set_key(self, raw: bytes) -> bool:
        if sys.platform != "darwin":
            return False
        encoded = base64.b64encode(raw).decode("ascii")
        proc = subprocess.run(
            [
                "/usr/bin/security",
                "add-generic-password",
                "-U",
                "-s",
                self.service,
                "-a",
                self.account,
                "-w",
                encoded,
            ],
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0


class ChainedKeyProvider:
    """Tries multiple KeyProviders in priority order."""

    def __init__(self, providers: list[KeyProvider]) -> None:
        self.providers = providers

    def get_key(self) -> Optional[bytes]:
        for provider in self.providers:
            key = provider.get_key()
            if key is not None:
                return key
        return None

    def set_key(self, raw: bytes) -> bool:
        for provider in self.providers:
            if provider.set_key(raw):
                return True
        return False


def default_key_provider() -> KeyProvider:
    providers: list[KeyProvider] = [EnvKeyProvider(), KeyringKeyProvider()]
    if sys.platform == "darwin":
        providers.append(MacOSKeychainProvider())
    return ChainedKeyProvider(providers)


class SecretsVault:
    """AES-256-GCM envelope-encrypted secret store backed by CoreDB."""

    KEY_VERSION = 1

    def __init__(
        self,
        db: CoreDB,
        key_provider: Optional[KeyProvider] = None,
        *,
        auto_create_key: bool = True,
    ) -> None:
        self.db = db
        self.key_provider = key_provider if key_provider is not None else default_key_provider()
        self.auto_create_key = auto_create_key

    def _get_or_init_master_key(self, *, allow_create: bool) -> bytes:
        key = self.key_provider.get_key()
        if key is not None:
            return key
        if allow_create and self.auto_create_key:
            fresh = os.urandom(32)
            if self.key_provider.set_key(fresh):
                return fresh
        raise VaultKeyUnavailableError(
            f"No vault master key available. Set {ENV_MASTER_KEY} or configure OS Keychain access."
        )

    def has_master_key(self) -> bool:
        """Return True if a master key is currently readable without creating one."""
        try:
            return self.key_provider.get_key() is not None
        except VaultError:
            return False

    @staticmethod
    def _aad(workspace_id: str, scope_type: str, scope_ref: str, key_name: str) -> bytes:
        return f"{workspace_id}:{scope_type}:{scope_ref}:{key_name}".encode("utf-8")

    def set_secret(
        self,
        workspace_id: str,
        scope_type: str,
        scope_ref: str,
        key_name: str,
        plaintext: str,
    ) -> str:
        """Encrypt and upsert a secret value. Returns the secret row ID."""
        key = self._get_or_init_master_key(allow_create=True)
        nonce = os.urandom(12)
        aad = self._aad(workspace_id, scope_type, scope_ref, key_name)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
        now = datetime.now(timezone.utc).isoformat()

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM secrets WHERE workspace_id = ? AND scope_type = ? AND scope_ref = ? AND key_name = ?",
                (workspace_id, scope_type, scope_ref, key_name),
            ).fetchone()
            secret_id = existing["id"] if existing else str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO secrets (id, workspace_id, scope_type, scope_ref, key_name, nonce, ciphertext, key_version, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, scope_type, scope_ref, key_name)
                DO UPDATE SET nonce = excluded.nonce,
                              ciphertext = excluded.ciphertext,
                              key_version = excluded.key_version,
                              updated_at = excluded.updated_at
                """,
                (
                    secret_id,
                    workspace_id,
                    scope_type,
                    scope_ref,
                    key_name,
                    nonce,
                    ciphertext,
                    self.KEY_VERSION,
                    now,
                ),
            )
            return secret_id

    def get_secret(
        self,
        workspace_id: str,
        scope_type: str,
        scope_ref: str,
        key_name: str,
    ) -> Optional[str]:
        """Fetch and decrypt a secret value, verifying scope AAD."""
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT nonce, ciphertext FROM secrets
                WHERE workspace_id = ? AND scope_type = ? AND scope_ref = ? AND key_name = ?
                """,
                (workspace_id, scope_type, scope_ref, key_name),
            ).fetchone()
        if row is None:
            return None

        key = self._get_or_init_master_key(allow_create=False)
        aad = self._aad(workspace_id, scope_type, scope_ref, key_name)
        try:
            plaintext_bytes = AESGCM(key).decrypt(bytes(row["nonce"]), bytes(row["ciphertext"]), aad)
        except InvalidTag as exc:
            raise VaultError(
                f"Failed to decrypt secret '{scope_type}:{scope_ref}:{key_name}' (wrong key or tampered AAD)."
            ) from exc
        return plaintext_bytes.decode("utf-8")

    def list_secrets(
        self,
        workspace_id: str,
        *,
        scope_type: Optional[str] = None,
        scope_ref: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """List secret metadata only — never returns plaintext values."""
        query = (
            "SELECT id, workspace_id, scope_type, scope_ref, key_name, key_version, updated_at "
            "FROM secrets WHERE workspace_id = ?"
        )
        params: list[Any] = [workspace_id]
        if scope_type is not None:
            query += " AND scope_type = ?"
            params.append(scope_type)
        if scope_ref is not None:
            query += " AND scope_ref = ?"
            params.append(scope_ref)
        query += " ORDER BY scope_type ASC, scope_ref ASC, key_name ASC"

        with self.db.transaction() as conn:
            rows = conn.execute(query, params).fetchall()
        return [{**dict(r), "has_value": True} for r in rows]

    def delete_secret(
        self,
        workspace_id: str,
        scope_type: str,
        scope_ref: str,
        key_name: str,
    ) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM secrets WHERE workspace_id = ? AND scope_type = ? AND scope_ref = ? AND key_name = ?",
                (workspace_id, scope_type, scope_ref, key_name),
            )
            return cur.rowcount > 0
