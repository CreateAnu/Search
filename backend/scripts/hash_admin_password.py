"""hash_admin_password.py — generate a value for ADMIN_PASSWORD_HASH.

Prompts for the admin password (hidden input, via getpass) and prints a
salted PBKDF2-HMAC-SHA256 hash (see utils/admin_auth.py) formatted ready
to paste into .env. Once ADMIN_PASSWORD_HASH is set, you can delete the
plaintext ADMIN_PASSWORD line entirely — see routes/admin_routes.py's
_secrets_are_default for exactly what's checked at startup.

Usage:
  python scripts/hash_admin_password.py
"""
from __future__ import annotations

import getpass
import sys
from pathlib import Path

# Scripts live one level below the backend root, so the root (where
# config.py, utils/ live) needs to be on sys.path whether this is run as
# `python scripts/hash_admin_password.py` or `python -m scripts.hash_admin_password`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.admin_auth import hash_password  # noqa: E402


def main() -> None:
    password = getpass.getpass("New admin password: ")
    confirm = getpass.getpass("Confirm: ")
    if not password:
        print("Password cannot be empty.", file=sys.stderr)
        sys.exit(1)
    if password != confirm:
        print("Passwords didn't match.", file=sys.stderr)
        sys.exit(1)

    hashed = hash_password(password)
    print("\nAdd this to .env (and delete/leave-blank the plaintext ADMIN_PASSWORD line):\n")
    print(f"ADMIN_PASSWORD_HASH={hashed}\n")


if __name__ == "__main__":
    main()
