"""Minimal admin auth: one shared admin login, HMAC-signed bearer tokens.

No JWT/session library is in requirements.txt, and pulling one in for a
single-admin local tool (see middleware/cors.py's own "fine for a local
tool served to a handful of trusted clients" framing) is more than this
needs. A token is just:

    base64url(username) . role . expires_at_unix . hex(HMAC-SHA256(secret, payload))

`issue_token` builds one at login; `verify_token` re-derives the HMAC and
uses `hmac.compare_digest` (constant-time) to check it, then checks
expiry. Nothing is stored server-side, so there's no session table and
no cleanup job — the tradeoff is that a token can't be revoked before it
expires (see config.py's admin_token_ttl_minutes for the tunable TTL
this leaves as the real revocation window).

Password storage: `hash_password`/`verify_password` below implement a
salted PBKDF2-HMAC-SHA256 scheme (stdlib `hashlib.pbkdf2_hmac`, same
reasoning as the token scheme — no bcrypt/argon2 dependency required)
so ADMIN_PASSWORD_HASH in .env never has to hold the plaintext password.
See scripts/hash_admin_password.py to generate one.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from hashlib import sha256

_PBKDF2_ITERATIONS = 390_000
_PBKDF2_ALGO = "pbkdf2_sha256"


class InvalidTokenError(Exception):
    """Raised by verify_token for a missing, malformed, forged, or expired token."""


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), sha256).hexdigest()


def issue_token(username: str, secret: str, ttl_minutes: float, role: str = "admin") -> str:
    """`role` is never caller-supplied — every call site today passes the
    literal "admin" (the only login that exists). It's threaded through now
    so a future second login flow (e.g. a tested, lower-privilege
    "contributor" account) can issue a token with a different role without
    changing the token format or any verify_token call site."""
    expires_at = int(time.time() + ttl_minutes * 60)
    encoded_user = base64.urlsafe_b64encode(username.encode("utf-8")).decode("ascii").rstrip("=")
    payload = f"{encoded_user}.{role}.{expires_at}"
    signature = _sign(secret, payload)
    return f"{payload}.{signature}"


def verify_token(token: str, secret: str) -> tuple[str, str]:
    """Returns (username, role) the token was issued for, or raises InvalidTokenError."""
    try:
        encoded_user, role, expires_at_raw, signature = token.split(".")
    except ValueError:
        raise InvalidTokenError("malformed token")

    payload = f"{encoded_user}.{role}.{expires_at_raw}"
    expected_signature = _sign(secret, payload)
    if not hmac.compare_digest(signature, expected_signature):
        raise InvalidTokenError("bad signature")

    if int(expires_at_raw) < time.time():
        raise InvalidTokenError("token expired")

    padded = encoded_user + "=" * (-len(encoded_user) % 4)
    try:
        username = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        raise InvalidTokenError("malformed token")
    return username, role


def check_password(candidate: str, expected: str) -> bool:
    """Constant-time string compare — used for the username check (not a
    secret, but comparing it the same way costs nothing and keeps every
    credential check in this module uniform)."""
    return hmac.compare_digest(candidate or "", expected or "")


def hash_password(password: str, iterations: int = _PBKDF2_ITERATIONS) -> str:
    """Returns 'pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>' for storing
    in ADMIN_PASSWORD_HASH. A fresh random salt is generated each call, so
    hashing the same password twice gives two different (both valid) outputs."""
    salt = os.urandom(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_PBKDF2_ALGO}${iterations}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time verify against a hash_password() output. Returns False
    (never raises) for a malformed/empty stored_hash, so a misconfigured
    ADMIN_PASSWORD_HASH fails closed instead of throwing a 500."""
    try:
        algo, iterations_raw, salt_hex, hash_hex = stored_hash.split("$")
        if algo != _PBKDF2_ALGO:
            return False
        iterations = int(iterations_raw)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, AttributeError):
        return False
    derived = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, iterations)
    return hmac.compare_digest(derived, expected)
