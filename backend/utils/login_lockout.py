"""Per-key login lockout — stops unlimited password guessing against
POST /admin/login.

In-memory, not persisted (same tradeoff as utils/admin_auth.py's tokens:
resets on restart, which is fine for a single local admin — see
middleware/cors.py's "local tool" framing). Keyed by whatever the caller
passes in (routes/admin_routes.py uses the client's IP); a handful of
entries for a single-admin tool is nothing, so no eviction/expiry sweep
beyond what each check already prunes.

Not safe for a multi-process deployment (each worker would track its own
counts) — fine here since app.py's lifespan is explicitly single-process/
single-worker already (see its docstring).
"""
from __future__ import annotations

import time

_failures: dict[str, list[float]] = {}
_locked_until: dict[str, float] = {}


def is_locked(key: str) -> tuple[bool, float]:
    """Returns (locked, seconds_remaining)."""
    until = _locked_until.get(key)
    if until and until > time.time():
        return True, until - time.time()
    if until:
        _locked_until.pop(key, None)
    return False, 0.0


def register_failure(key: str, max_attempts: int, lockout_minutes: float) -> None:
    now = time.time()
    window_seconds = lockout_minutes * 60
    attempts = _failures.setdefault(key, [])
    attempts.append(now)
    # Drop attempts older than the lockout window — old failures shouldn't
    # count forever against someone who later gets the password right.
    cutoff = now - window_seconds
    attempts[:] = [t for t in attempts if t >= cutoff]
    if len(attempts) >= max_attempts:
        # Re-locking (not just locking once) on each further attempt while
        # already over the threshold means hammering the endpoint during a
        # lockout keeps pushing the unlock time out, instead of the lockout
        # quietly expiring mid-brute-force.
        _locked_until[key] = now + window_seconds


def register_success(key: str) -> None:
    _failures.pop(key, None)
    _locked_until.pop(key, None)
