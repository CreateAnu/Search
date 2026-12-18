"""Small helpers reused from Smart.py (fmt_size as-is; check_internet and classify_error fixed)."""
from __future__ import annotations

import os
import re
import shlex
import socket


def fmt_size(n) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def check_internet(hosts=(("8.8.8.8", 53), ("1.1.1.1", 53)), timeout: float = 5) -> bool:
    """True if any host accepts a TCP connection. Unlike Smart.py's version it
    uses a per-call timeout (not socket.setdefaulttimeout, which silently
    affected every later socket) and closes the socket it opens."""
    for host in hosts:
        try:
            with socket.create_connection(host, timeout=timeout):
                return True
        except OSError:
            continue
    return False


# Words that suggest "connectivity". Only a hint: rclone's stderr often contains the
# file's own name, so process_entry confirms with check_internet() before it stops a
# run - a photo called "network-map.png" can match here but never aborts anything.
_NETWORK_HINTS = (
    "timeout", "timed out", "connection", "network", "unreachable", "dial tcp",
    "temporary failure", "no such host", "dns", "broken pipe",
)


# What rclone / Google say when the saved login is dead (refresh token expired, revoked or never valid).
# Only wording that rclone/Google use for a dead login - never a word a photo could be called ("reconnect.jpg").
_AUTH_HINTS = ("invalid_grant", "token has been expired or revoked", "couldn't fetch token", "failed to get oauth token",
               "oauth2: cannot fetch token")


def is_auth_error(stderr: str) -> bool:
    s = (stderr or "").lower()
    return any(h in s for h in _AUTH_HINTS) or (bool(re.search(r"\b401\b", s)) and "unauthorized" in s)


def remote_of(target: str) -> str:
    """'Ddrive,root_folder_id=abc:' or 'Ddrive:Photos' -> 'Ddrive'."""
    return re.split(r"[:,]", target or "", maxsplit=1)[0]


def classify_error(stderr: str, file_path: str) -> tuple:
    """Turn rclone's stderr into (short message, looks_like_network_error).
    From Smart.py, with fixes: '404/403/429' now match whole numbers only, and
    the old `"invalid" in s and "id" in s` test was always true (the word
    'invalid' contains 'id'), labelling every 'invalid ...' error as a bad
    folder ID - it now needs the word 'id' on its own."""
    if not stderr:
        return "unknown error (no rclone output)", False
    s = stderr.lower()
    # rclone's own wording when root_folder_id points nowhere (--folder-id / folders.toml). Do not match
    # on "root_folder_id" alone: rclone repeats the remote string in EVERY error for such a remote.
    if "couldn't find root directory id" in s:
        return "folder ID not found, or this Google account has no access to it", False
    if "not found" in s or "no such file" in s or re.search(r"\b404\b", s):
        return f"not found on remote: {file_path}", False
    if "quota" in s or "rate limit" in s or re.search(r"\b429\b", s):  # before 403: Drive sends rate limits as 403
        return "rate limit hit - rclone will retry", False
    if re.search(r"\b403\b", s) or "forbidden" in s or "permission" in s:
        # "permission denied" has several different causes (wrong scope, API not enabled, a shared
        # drive, an expired login) - show Google's own wording so the real one is visible
        line = next((ln.strip() for ln in stderr.splitlines()
                     if re.search(r"\b403\b|forbidden|permission|scope|not been used|disabled", ln.lower())), "")
        detail = f" [{line[-220:]}]" if line else ""
        return f"permission denied - check remote credentials/scope{detail}", False
    if re.search(r"\binvalid\b.*\bid\b", s):
        return "invalid folder ID - check the remote path", False
    first = next((ln.strip() for ln in stderr.splitlines() if ln.strip()), stderr)[:300]
    return f"rclone error: {first}", any(k in s for k in _NETWORK_HINTS)


def split_command(text: str) -> list:
    """shlex.split that also works on Windows: there it keeps the quote characters
    in each piece (posix=False), which then break paths containing spaces."""
    if os.name != "nt":
        return shlex.split(text)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p
            for p in shlex.split(text, posix=False)]
