"""Encryption at rest for Canva account session / storage_state (plan v7 §12.1).

Uses Fernet (AES-128-CBC + HMAC-SHA256) with a key deterministically derived
from CANVA_SECRET_KEY via SHA-256. Never logs or echoes plaintext cookies.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os

from cryptography.fernet import Fernet, InvalidToken

_DEFAULT_DEV_SECRET_KEY = "dev-canva-secret-key-do-not-use-in-prod"


class SessionCryptoError(Exception):
    """Raised when session encryption/decryption fails."""


def _derive_fernet(secret_key: str | None = None) -> Fernet:
    raw = secret_key or os.environ.get("CANVA_SECRET_KEY") or _DEFAULT_DEV_SECRET_KEY
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    fernet_key = base64.urlsafe_b64encode(digest)
    return Fernet(fernet_key)


def encrypt_storage_state(plaintext: str, *, secret_key: str | None = None) -> str:
    """Encrypt a storage_state JSON string for DB storage."""
    f = _derive_fernet(secret_key)
    token = f.encrypt(plaintext.encode("utf-8"))
    return token.decode("ascii")


def decrypt_storage_state(ciphertext: str, *, secret_key: str | None = None) -> str:
    """Decrypt an encrypted storage_state string from DB storage."""
    f = _derive_fernet(secret_key)
    try:
        plain = f.decrypt(ciphertext.encode("ascii"))
    except (InvalidToken, ValueError) as exc:
        raise SessionCryptoError("failed to decrypt storage_state") from exc
    return plain.decode("utf-8")


def decrypt_cookies_dict(ciphertext: str, *, secret_key: str | None = None) -> dict[str, str]:
    """Decrypt storage_state and return a `{cookie_name: cookie_value}` dict."""
    plain = decrypt_storage_state(ciphertext, secret_key=secret_key)
    data = json.loads(plain)
    if isinstance(data, dict) and "cookies" in data:
        return {c["name"]: c["value"] for c in data["cookies"] if "name" in c and "value" in c}
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    raise SessionCryptoError("decrypted storage_state has unexpected structure")

