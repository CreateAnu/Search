"""Symmetric encryption for secrets stored at rest — currently just
user_drive_credentials' access_token/refresh_token columns (see
services/drive_credentials_store.py).

Uses `cryptography`'s Fernet (AES-128-CBC + HMAC, authenticated)
instead of hand-rolling anything. This is a genuinely different job
from utils/admin_auth.py's HMAC token scheme: that one only ever needs
to *sign* (issue a token, verify it wasn't tampered with) and never
needs the plaintext back, so stdlib hmac/hashlib was enough. This needs
real reversible encryption — a Drive refresh token has to come back out
usable — which is exactly what Fernet is for. `cryptography` is the one
new runtime dependency multi-tenant Drive adds (a few MB); see
V1_SCOPE_DECISIONS.md §2.

Generate a key once with:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
and set it as DRIVE_CREDENTIALS_ENCRYPTION_KEY. Losing it makes every
already-stored Drive credential unrecoverable — affected users would
need to reconnect their Drive, same failure mode as GOOGLE_OAUTH_TOKEN_FILE
going missing on the single-tenant path. Treat it like any other
production secret: back it up, never commit it, and if it's ever
compromised, rotate by re-encrypting every row with a new key (not just
swapping the key going forward, which would silently break decryption
of everything already stored).
"""
from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class EncryptionNotConfiguredError(Exception):
    """Raised when DRIVE_CREDENTIALS_ENCRYPTION_KEY is missing, malformed,
    or doesn't match what a stored value was encrypted with. Callers
    should surface this the same way they'd handle
    config.Settings.multi_tenant_drive_configured being False — the
    feature isn't usable, not a server error."""


def _fernet(key: str) -> Fernet:
    if not key:
        raise EncryptionNotConfiguredError(
            "DRIVE_CREDENTIALS_ENCRYPTION_KEY is not set. Generate one with "
            '`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` '
            "and set it in .env."
        )
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise EncryptionNotConfiguredError(
            "DRIVE_CREDENTIALS_ENCRYPTION_KEY isn't a valid Fernet key — it must be "
            "exactly what Fernet.generate_key() produces, not an arbitrary string "
            "(unlike ADMIN_TOKEN_SECRET/DRIVE_SESSION_TOKEN_SECRET, which are HMAC "
            "secrets and can be any string)."
        ) from exc


def encrypt_str(plaintext: str, key: str) -> str:
    return _fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_str(ciphertext: str, key: str) -> str:
    try:
        return _fernet(key).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise EncryptionNotConfiguredError(
            "could not decrypt a stored Drive credential — DRIVE_CREDENTIALS_ENCRYPTION_KEY "
            "has likely changed since it was encrypted. The affected user needs to "
            "reconnect their Drive (GET /auth/google/login)."
        ) from exc
