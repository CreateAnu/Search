"""rclone wrapper - every remote operation goes through here."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Optional

from .errors import RcloneError
from .logger import L
from .smart import classify_error, is_auth_error, remote_of


def join_remote(base: str, rel: str) -> str:
    """'gdrive:' + 'a/b.jpg' -> 'gdrive:a/b.jpg'; 'gdrive:Photos' -> 'gdrive:Photos/a/b.jpg'."""
    if base.endswith(":") or base.endswith("/") or base.endswith("\\"):
        return base + rel
    return base + "/" + rel


class Rclone:
    def __init__(self, binary: str = "rclone", extra_flags: Optional[list] = None):
        self.binary = binary
        self.extra = extra_flags or []

    def _run(self, args: list, ok_codes=(0,)) -> subprocess.CompletedProcess:
        cmd = [self.binary, *args, *self.extra]
        try:
            proc = subprocess.run(  # stdin closed: an rclone password prompt must fail, not hang
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise RcloneError(
                f"rclone not found ('{self.binary}'). Install it or pass --rclone PATH."
            )
        if proc.returncode not in ok_codes:
            stderr = (proc.stderr or "").strip()
            L.log(f"rclone {args[0]} stderr: {stderr[-600:]}", also_print=False)  # raw detail, file only
            target = next((a for a in args[1:] if not a.startswith("-")), "")
            if is_auth_error(stderr):
                remote = remote_of(target) or "<remote>"
                raise RcloneError(f"Google Drive login expired or was revoked - reconnect it: rclone config reconnect {remote}:"
                                  f"   (or press 'Reconnect Google Drive' in the page)", auth=True)
            friendly, network = classify_error(stderr, target)
            raise RcloneError(f"rclone {args[0]} failed (exit {proc.returncode}): {friendly}", network)
        return proc

    def version(self) -> str:
        return self._run(["version"]).stdout.splitlines()[0]

    def list_files(self, base: str, recursive: bool, metadata: bool = False) -> list:
        args = ["lsjson", "--files-only"]
        if recursive:
            args.append("-R")
        if metadata:  # adds a "Metadata" map per file; on Drive it carries "description"
            args.append("--metadata")
        args.append(base)
        proc = self._run(args)
        try:
            return json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RcloneError(f"could not parse rclone listing: {exc}")

    def config_dump(self) -> str:
        return self._run(["config", "dump"]).stdout

    def refresh_auth(self, base: str) -> None:
        """Any cheap call makes rclone renew an expired access token and save it."""
        self._run(["lsd", base], ok_codes=(0, 3))

    def exists(self, remote_path: str) -> bool:
        """True if a file already exists at this exact remote path.
        Exit codes 3/4 mean 'not found'; anything else non-zero is a real error."""
        proc = self._run(["lsjson", "--stat", remote_path], ok_codes=(0, 3, 4))
        return proc.returncode == 0

    def download(self, remote_path: str, local_path: Path) -> None:
        self._run(["copyto", remote_path, str(local_path)])

    def download_batch(self, base: str, rel_paths: list, dest: Path, transfers: int, on_progress) -> None:
        """Fetch many files in ONE rclone call (the idea behind Smart.py's
        run_batch_copy). Files land in dest/<same relative path>. Does not raise
        when some files fail: the caller checks what actually arrived (size match)
        and retries the stragglers one by one, which also gives real error messages.
        Only a missing rclone binary raises."""
        dest.mkdir(parents=True, exist_ok=True)
        listfile = dest.parent / "batch_files.txt"
        errfile = dest.parent / "batch_rclone.log"
        # --files-from-raw: plain --files-from treats names starting with # or ; as comments
        listfile.write_text("\n".join(rel_paths), encoding="utf-8")
        cmd = [self.binary, "copy", base, str(dest), "--files-from-raw", str(listfile),
               "--transfers", str(transfers), *self.extra]

        def arrived() -> int:  # rclone writes name.partial first, then renames when complete
            return sum(1 for f in dest.rglob("*") if f.is_file() and not f.name.endswith(".partial"))

        try:
            with errfile.open("w", encoding="utf-8") as err:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
                try:
                    while proc.poll() is None:
                        time.sleep(0.5)
                        on_progress(arrived())
                finally:
                    if proc.poll() is None:  # Ctrl+C while waiting
                        proc.terminate()
        except FileNotFoundError:
            raise RcloneError(f"rclone not found ('{self.binary}'). Install it or pass --rclone PATH.")
        on_progress(arrived())
        if proc.returncode != 0:
            tail = errfile.read_text(encoding="utf-8", errors="replace").strip()[-600:]
            L.log(f"rclone batch copy exit {proc.returncode}: {tail}", also_print=False)

    def move(self, src: str, dst: str) -> None:
        self._run(["moveto", src, dst])
