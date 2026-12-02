"""One-time interactive setup for Google Drive storage (personal account).

Run this manually, from a machine with a browser, whenever:
  - GOOGLE_OAUTH_TOKEN_FILE doesn't exist yet (first-time setup), or
  - it exists but Drive has revoked it (rare — refresh normally happens
    silently inside the running server; you only need this again if that
    refresh itself starts failing).

It does NOT run as part of the server — services/drive_storage.py only
ever reads the token file this script produces; it never launches a
browser or blocks on input. See config.py's Google Drive section and
drive_storage.py's module docstring for why this is OAuth (your personal
account's quota) rather than a service account (which has no quota
outside a Shared Drive).

Usage:
    python scripts/drive_auth_setup.py

Reads from your .env (via config.load_settings()):
  GOOGLE_OAUTH_CLIENT_SECRET_FILE — the "Desktop app" OAuth client JSON
      downloaded from Google Cloud Console. Only used here, once.
  GOOGLE_OAUTH_TOKEN_FILE — where the resulting credential gets written.
      This is what the running server reads. Defaults to token.json.
  GOOGLE_DRIVE_ROOT_FOLDER_ID — if set, this script does a quick
      permission check against it so problems surface now, not on your
      first real upload.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Allow running as `python scripts/drive_auth_setup.py` from the backend
# root without needing the package installed — same convention as the
# other scripts/ CLIs.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from config import _resolve_path, load_settings

# Must match services/drive_storage.py's _SCOPES exactly — a token minted
# under a different scope won't satisfy the server's refresh check.
_SCOPES = ["https://www.googleapis.com/auth/drive"]


def main() -> None:
    config = load_settings()

    if not config.google_oauth_client_secret_file:
        print(
            "GOOGLE_OAUTH_CLIENT_SECRET_FILE isn't set in .env. Create an OAuth "
            "client ID of type 'Desktop app' in Google Cloud Console, download "
            "its JSON, and point GOOGLE_OAUTH_CLIENT_SECRET_FILE at it."
        )
        raise SystemExit(1)

    client_secret_file = _resolve_path(config.google_oauth_client_secret_file)
    if not client_secret_file.exists():
        print(f"GOOGLE_OAUTH_CLIENT_SECRET_FILE points at '{client_secret_file}', which doesn't exist.")
        raise SystemExit(1)

    token_file = _resolve_path(config.google_oauth_token_file or "token.json")

    creds = None
    if token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), scopes=_SCOPES)
        except Exception:
            creds = None  # corrupt/old-format token — fall through and re-auth

    if creds and creds.valid:
        print(f"'{token_file}' already holds a valid credential — nothing to do.")
    else:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(GoogleAuthRequest())
                print("Refreshed the existing credential.")
            except Exception:
                creds = None  # refresh failed — fall through to full re-auth

        if not creds or not creds.valid:
            print("Opening a browser to sign in and approve Drive access...")
            flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_file), _SCOPES)
            creds = flow.run_local_server(port=0)

        token_file.write_text(creds.to_json(), encoding="utf-8")
        print(f"Wrote credential to '{token_file}'.")

    if not config.google_oauth_token_file:
        print(
            f"Note: GOOGLE_OAUTH_TOKEN_FILE isn't set in .env yet — set it to "
            f"'{token_file}' (or wherever you'd like) so the server reads this file."
        )

    if config.google_drive_root_folder_id:
        print("Checking access to GOOGLE_DRIVE_ROOT_FOLDER_ID...")
        response = requests.get(
            f"https://www.googleapis.com/drive/v3/files/{config.google_drive_root_folder_id}",
            headers={"Authorization": f"Bearer {creds.token}"},
            params={"fields": "id, name, capabilities(canAddChildren)", "supportsAllDrives": "true"},
            timeout=30,
        )
        if not response.ok:
            print(
                f"Could not access folder id '{config.google_drive_root_folder_id}': "
                f"{response.status_code}: {response.text[:300]}\n"
                f"Make sure the id is correct and that this account owns it or has Editor access."
            )
            raise SystemExit(1)
        folder = response.json()
        if not folder.get("capabilities", {}).get("canAddChildren", True):
            print(f"Signed in, but this account can't create items inside '{folder.get('name')}' — need Editor access.")
            raise SystemExit(1)
        print(f"Confirmed: can write into '{folder.get('name')}' ({folder['id']}).")
    else:
        print("GOOGLE_DRIVE_ROOT_FOLDER_ID isn't set in .env yet — set it to the target folder's id to finish setup.")

    print("Done. Restart the server for GOOGLE_OAUTH_TOKEN_FILE to take effect if it's just been added.")


if __name__ == "__main__":
    main()
