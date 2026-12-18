"""Authenticated AES-256-GCM credential vault for tenant integrations."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import (
    DEV_ENVIRONMENTS,
    Settings,
    get_settings,
    parse_encryption_key_bytes,
    validate_encryption_key_version,
)

_EPHEMERAL_DEV_VAULT_KEY: bytes | None = None
_GCM_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class CredentialEncryptionError(RuntimeError):
    """Raised when credential encryption or decryption fails safely without leaking secrets."""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    if not text or not _B64URL_RE.fullmatch(text):
        raise ValueError("Invalid URL-safe base64 encoding.")
    padding = "=" * (-len(text) % 4)
    standard = (text + padding).replace("-", "+").replace("_", "/")
    return base64.b64decode(standard.encode("ascii"), validate=True)


def _resolve_vault_key(settings: Settings | None = None) -> tuple[bytes, str]:
    """
    Resolve the 32-byte AES-256-GCM key and version from settings.
    - Fails closed if the integration vault is disabled.
    - Non-development environments MUST have INTEGRATION_ENCRYPTION_KEY configured.
    - Never falls back to plaintext.
    """
    cfg = settings or get_settings()
    if not cfg.integration_vault_enabled:
        raise CredentialEncryptionError("Integration credential vault is disabled.")

    raw_key = (cfg.integration_encryption_key or "").strip()
    try:
        key_version = validate_encryption_key_version(cfg.integration_encryption_key_version)
    except ValueError as exc:
        raise CredentialEncryptionError("Invalid integration encryption key version.") from exc

    if raw_key:
        try:
            return parse_encryption_key_bytes(raw_key), key_version
        except ValueError as exc:
            raise CredentialEncryptionError("Invalid integration encryption key configuration.") from exc

    env_name = (cfg.app_env or "").strip().lower()
    if env_name not in DEV_ENVIRONMENTS:
        raise CredentialEncryptionError(
            "INTEGRATION_ENCRYPTION_KEY is required in non-development environments."
        )

    global _EPHEMERAL_DEV_VAULT_KEY
    if _EPHEMERAL_DEV_VAULT_KEY is None:
        _EPHEMERAL_DEV_VAULT_KEY = os.urandom(32)
    return _EPHEMERAL_DEV_VAULT_KEY, key_version


def _build_aad(workspace_id: UUID | str, provider_key: str, key_version: str) -> bytes:
    return f"{workspace_id}:{provider_key.strip().lower()}:{key_version}".encode("utf-8")


def encrypt_credentials(
    credentials: dict[str, Any],
    *,
    workspace_id: UUID | str,
    provider_key: str,
    settings: Settings | None = None,
) -> tuple[str, str]:
    """
    Encrypt a credentials dictionary with AES-256-GCM and tenant-bound AAD.
    Returns (versioned_envelope, key_version).
    """
    if not isinstance(credentials, dict) or not credentials:
        raise CredentialEncryptionError("Credentials payload must be a non-empty object.")

    key, key_version = _resolve_vault_key(settings)
    nonce = os.urandom(12)
    plaintext = json.dumps(credentials, separators=(",", ":"), sort_keys=True).encode("utf-8")
    aad = _build_aad(workspace_id, provider_key, key_version)

    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, plaintext, aad)
    envelope = f"{key_version}:{_b64encode(nonce)}.{_b64encode(ciphertext)}"
    return envelope, key_version


def decrypt_credentials(
    envelope: str,
    *,
    workspace_id: UUID | str,
    provider_key: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """
    Decrypt and authenticate a versioned AES-256-GCM credential envelope.
    Raises CredentialEncryptionError on wrong key, wrong version, tampered data,
    malformed envelope, or tenant mismatch.
    """
    if not isinstance(envelope, str) or envelope.count(":") != 1:
        raise CredentialEncryptionError("Malformed encrypted credential envelope.")

    key_version, rest = envelope.split(":", 1)
    if not key_version or rest.count(".") != 1:
        raise CredentialEncryptionError("Malformed encrypted credential envelope.")

    try:
        validate_encryption_key_version(key_version)
    except ValueError as exc:
        raise CredentialEncryptionError("Invalid credential key version in envelope.") from exc

    nonce_b64, ct_b64 = rest.split(".", 1)
    if not nonce_b64 or not ct_b64:
        raise CredentialEncryptionError("Malformed encrypted credential envelope.")

    try:
        nonce = _b64decode(nonce_b64)
        ciphertext = _b64decode(ct_b64)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise CredentialEncryptionError("Malformed encrypted credential envelope.") from exc

    if len(nonce) != _GCM_NONCE_BYTES:
        raise CredentialEncryptionError("Invalid credential nonce length.")
    if len(ciphertext) < _GCM_TAG_BYTES:
        raise CredentialEncryptionError("Malformed encrypted credential ciphertext.")

    key, active_version = _resolve_vault_key(settings)
    if key_version != active_version:
        raise CredentialEncryptionError("Unsupported or mismatched credential key version.")

    aad = _build_aad(workspace_id, provider_key, key_version)

    aesgcm = AESGCM(key)
    try:
        plaintext = aesgcm.decrypt(nonce, ciphertext, aad)
    except (InvalidTag, ValueError) as exc:
        raise CredentialEncryptionError(
            "Credential decryption failed authentication check."
        ) from exc

    try:
        data = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise CredentialEncryptionError("Decrypted credential payload is invalid.") from exc

    if not isinstance(data, dict):
        raise CredentialEncryptionError("Decrypted credential payload is invalid.")
    return data
