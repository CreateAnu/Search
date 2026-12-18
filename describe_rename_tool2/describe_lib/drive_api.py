"""Write Google Drive's own "Description" field.

rclone cannot do this: it never edits metadata on a file it considers unchanged
(`copyto --metadata-set` just prints "Unchanged skipping"), and forcing it would
re-upload every photo. So this calls the Drive API directly, borrowing the OAuth
token that the rclone remote already holds - no second login."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .errors import RcloneError


class DriveApiError(RcloneError):
    """A failed Drive API call. Subclasses RcloneError so the per-image error handling
    (including the 'is the internet really down?' check) treats it the same way."""


class DriveApi:
    def __init__(self, rclone, remote: str, api_url: str, timeout: int = 30):
        self.rclone = rclone
        self.base = remote
        self.remote_name = re.split(r"[:,]", remote, maxsplit=1)[0]  # "gdrive:Photos" -> "gdrive"
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self._token = ""

    # -- auth -----------------------------------------------------------------
    def _load_token(self) -> None:
        try:
            cfg = json.loads(self.rclone.config_dump())
            self._token = json.loads(cfg[self.remote_name]["token"])["access_token"]
        except (KeyError, TypeError, ValueError):
            raise DriveApiError(
                f"no OAuth token for remote '{self.remote_name}' in the rclone config (service account, "
                "env-configured or alias remote?) - writing Drive descriptions needs one"
            )

    def ensure_ready(self) -> None:
        if not self._token:
            self._load_token()

    # -- one HTTP call, with the retries that are safe ------------------------------
    @staticmethod
    def _reason(exc: urllib.error.HTTPError) -> str:
        try:
            err = json.loads(exc.read().decode("utf-8", "replace"))["error"]
            reasons = ",".join(e.get("reason", "") for e in err.get("errors", []))
            return f"{err.get('message', '')} ({reasons})".strip()
        except Exception:
            return exc.reason or ""

    def _request(self, method: str, file_id: str, query: dict, body: dict = None) -> dict:
        self.ensure_ready()
        url = f"{self.api_url}/files/{urllib.parse.quote(file_id, safe='')}?{urllib.parse.urlencode(query)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        refreshed = False
        for attempt in range(1, 4):
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
            })
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read() or b"{}")
            except urllib.error.HTTPError as exc:
                detail = self._reason(exc)
                if exc.code == 401 and not refreshed:  # access token expired: let rclone renew it
                    refreshed = True
                    self.rclone.refresh_auth(self.base)
                    self._load_token()
                    continue
                busy = exc.code in (429, 500, 502, 503, 504) or (exc.code == 403 and "ratelimit" in detail.lower())
                if busy and attempt < 3:
                    time.sleep(2 * attempt)
                    continue
                if exc.code == 401:
                    raise DriveApiError(f"Google Drive login expired or was revoked - reconnect it: rclone config reconnect "
                                        f"{self.remote_name}:   (or press 'Reconnect Google Drive' in the page)", auth=True)
                if exc.code == 403:
                    raise DriveApiError(f"no permission to edit this file: {detail}")
                if exc.code == 404:
                    raise DriveApiError(f"file not found in Drive: {detail}")
                raise DriveApiError(f"Drive API {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise DriveApiError(f"Drive API unreachable: {exc}", network=True)
        raise DriveApiError("Drive API kept failing after 3 attempts")

    # -- the two things we need -------------------------------------------------------
    def get_description(self, file_id: str) -> str:
        reply = self._request("GET", file_id, {"fields": "description", "supportsAllDrives": "true"})
        return reply.get("description") or ""

    def set_description(self, file_id: str, text: str, modified_time: str = "") -> None:
        body = {"description": text}
        if modified_time:  # a metadata edit can bump "modified"; sending the old value keeps it as it was
            body["modifiedTime"] = modified_time
        self._request("PATCH", file_id, {"fields": "id", "supportsAllDrives": "true"}, body)
