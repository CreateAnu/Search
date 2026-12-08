"""Which folders to process: the config file, --folder-id one-offs, or a plain rclone path.

A Google Drive folder is addressed by ID through rclone's connection-string
syntax:   gdrive,root_folder_id=<ID>:
That makes the folder the root of the remote, so nothing else (no extra rclone
flag, no folder names) is needed - and it works for folders that are renamed,
moved or that live in "Shared with me".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:  # tomllib is built in from Python 3.11; older Pythons need `pip install tomli`
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - depends on the interpreter
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None  # type: ignore

CONFIG_NAME = "folders.toml"
DEFAULT_REMOTE = "gdrive"

_TOP_KEYS = {"drive_remote", "folders"}
_FOLDER_KEYS = {"id", "name", "recursive", "remote"}
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")        # real Drive IDs are ~25-44 characters
_REMOTE_RE = re.compile(r"^[^:,\s/\\=\"']+$")       # an rclone remote name, nothing else


class ConfigError(Exception):
    """Anything wrong with the folder list - shown to the user as a one-line error."""


@dataclass
class Folder:
    id: str
    name: str = ""
    recursive: bool = False
    remote: str = ""          # rclone remote this folder lives in; "" = the default one

    @property
    def label(self) -> str:
        return self.name or self.id


@dataclass
class Target:
    """One thing to process in a run."""
    remote: str               # what rclone is pointed at, e.g. 'gdrive,root_folder_id=1AbC:' or 'gdrive:Photos'
    label: str                # what the console calls it
    recursive: bool = False
    folder_id: str = ""       # "" when the user gave a plain rclone path


# --------------------------------------------------------------------------
# IDs
# --------------------------------------------------------------------------
def extract_folder_id(text: str) -> str:
    """Accepts a bare ID or a pasted Drive link
    (https://drive.google.com/drive/folders/<ID>?usp=sharing, .../open?id=<ID>)."""
    s = str(text).strip()
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", s) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", s)
    cand = m.group(1) if m else s
    if cand == "root" or _ID_RE.match(cand):   # 'root' is Drive's alias for "My Drive"
        return cand
    raise ConfigError(f"'{s}' is not a Google Drive folder ID or folder link "
                      "(for a plain rclone path like gdrive:Photos, give it without --folder-id)")


def build_remote(remote_name: str, folder_id: str) -> str:
    return f"{remote_name},root_folder_id={folder_id}:"


# --------------------------------------------------------------------------
# the config file
# --------------------------------------------------------------------------
def find_config(explicit: Optional[str], script_dir: Path) -> Optional[Path]:
    """--config PATH, else folders.toml in the current directory, else next to the script."""
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        return path
    for directory in (Path.cwd(), script_dir):
        path = directory / CONFIG_NAME
        if path.is_file():
            return path
    return None


def load_config(path: Path) -> tuple:
    """Returns (drive_remote, [Folder, ...])."""
    if tomllib is None:
        raise ConfigError("reading the config needs Python 3.11+ or:  pip install tomli")
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name}: not valid TOML - {exc}")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}")

    where = path.name
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ConfigError(f"{where}: unknown setting '{sorted(unknown)[0]}' (allowed: {', '.join(sorted(_TOP_KEYS))})")

    drive_remote = data.get("drive_remote", DEFAULT_REMOTE)
    _check_remote(drive_remote, f"{where}: drive_remote")

    raw_folders = data.get("folders", [])
    if not isinstance(raw_folders, list):
        raise ConfigError(f"{where}: 'folders' must be a list of [[folders]] tables")

    folders, seen = [], {}
    for n, raw in enumerate(raw_folders, 1):
        tag = f"{where}: folder #{n}"
        if not isinstance(raw, dict):
            raise ConfigError(f"{tag} must be a [[folders]] table")
        bad = set(raw) - _FOLDER_KEYS
        if bad:
            raise ConfigError(f"{tag}: unknown key '{sorted(bad)[0]}' (allowed: {', '.join(sorted(_FOLDER_KEYS))})")
        if not raw.get("id"):
            raise ConfigError(f"{tag} has no 'id'")
        try:
            fid = extract_folder_id(raw["id"])
        except ConfigError as exc:
            raise ConfigError(f"{tag}: {exc}")
        if not isinstance(raw.get("recursive", False), bool):
            raise ConfigError(f"{tag}: 'recursive' must be true or false")
        remote = raw.get("remote", "")
        if remote:
            _check_remote(remote, f"{tag}: remote")
        if fid in seen:
            raise ConfigError(f"{tag}: id {fid} is already listed as folder #{seen[fid]}")
        seen[fid] = n
        folders.append(Folder(id=fid, name=str(raw.get("name", "")).strip(),
                              recursive=raw.get("recursive", False), remote=remote))
    return drive_remote, folders


def _check_remote(value, what: str) -> None:
    if not isinstance(value, str) or not _REMOTE_RE.match(value):
        raise ConfigError(f"{what} must be an rclone remote NAME such as gdrive (no colon, no path)")


# --------------------------------------------------------------------------
# putting it together
# --------------------------------------------------------------------------
def resolve_targets(args, script_dir: Path) -> list:
    """Turn the command line (+ config file) into the list of things to process."""
    if args.remote:                                        # plain rclone path, as before
        return [Target(args.remote, args.remote, args.recursive)]

    config_path = find_config(args.config, script_dir)
    drive_remote, configured = DEFAULT_REMOTE, []
    if config_path:
        drive_remote, configured = load_config(config_path)
    drive_remote = args.drive_remote or drive_remote
    if args.drive_remote:
        _check_remote(args.drive_remote, "--drive-remote")

    if args.folder_id:                                     # one-offs; reuse the config's name/settings if listed
        known = {f.id: f for f in configured}
        folders, seen = [], set()
        for raw in args.folder_id:
            fid = extract_folder_id(raw)
            if fid not in seen:
                seen.add(fid)
                folders.append(known.get(fid) or Folder(id=fid))
    else:
        folders = configured
        if not folders:
            where = f"{config_path} lists no folders" if config_path else f"no {CONFIG_NAME} found"
            raise ConfigError(
                f"nothing to do: {where}. Give an rclone path (gdrive:Photos), use --folder-id ID, "
                f"or list folders in {CONFIG_NAME} (see folders.example.toml)."
            )
    return [
        Target(build_remote(f.remote or drive_remote, f.id), f.label, args.recursive or f.recursive, f.id)
        for f in folders
    ]
