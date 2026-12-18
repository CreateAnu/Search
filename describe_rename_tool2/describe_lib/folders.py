"""Which folders to process, and the settings file they live in (settings.toml).

A Google Drive folder is addressed by ID through rclone's connection-string
syntax:   gdrive,root_folder_id=<ID>:
That makes the folder the root of the remote, so nothing else (no extra rclone
flag, no folder names) is needed - and it works for folders that are renamed,
moved or that live in "Shared with me".
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .errors import ConfigError, NoFolders  # noqa: F401  (re-exported: other modules import them from here)
from .settings import SETTINGS, apply_settings, check_value

try:  # tomllib is built in from Python 3.11; older Pythons need `pip install tomli`
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - depends on the interpreter
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None  # type: ignore

CONFIG_NAMES = ("settings.toml", "folders.toml")   # folders.toml = the name used by earlier versions
DEFAULT_CONFIG = CONFIG_NAMES[0]
CONTEXT_NAME = "context.md"                        # picked up automatically when it sits next to settings.toml

_TOP_KEYS = set(SETTINGS) | {"folders"}
_FOLDER_KEYS = {"id", "name", "recursive", "remote", "extra_context", "note", "event"}
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")        # real Drive IDs are ~25-44 characters
_REMOTE_RE = re.compile(r"^[^:,\s/\\=\"']+$")       # an rclone remote name, nothing else


@dataclass
class Folder:
    id: str
    name: str = ""
    recursive: bool = False
    remote: str = ""          # rclone remote this folder lives in; "" = the default one
    extra_context: str = ""   # extra layer: a file with facts about THIS folder (added on top of the base)
    note: str = ""            # extra layer: a line or two of text, straight in the config
    event: str = ""           # where / what occasion these photos are: goes into the description and the file name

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
    base_context: str = ""    # layer 1: rules that always apply (a file)
    extra_files: tuple = ()   # layer 2: files with facts about these photos
    notes: tuple = ()         # layer 2: short inline notes
    event: str = ""           # "Australia family trip": said in the description and in the short line / file name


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
    """--config PATH, else settings.toml (or folders.toml) in the current directory, else next to the script."""
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        return path
    for directory in (Path.cwd(), script_dir):
        for name in CONFIG_NAMES:
            path = directory / name
            if path.is_file():
                return path
    return None


def _resolve_file(value, base_dir: Path, what: str) -> str:
    """A file named in the config is looked up next to the config file."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{what} must be a file name")
    p = Path(value).expanduser()
    return str(p if p.is_absolute() else base_dir / p)


@dataclass
class Config:
    path: Optional[Path] = None
    settings: dict = field(default_factory=dict)   # validated; file-type values already made absolute
    folders: list = field(default_factory=list)


def load_config(path: Path) -> Config:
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
        raise ConfigError(f"{where}: unknown setting '{sorted(unknown)[0]}' - check the spelling against settings.example.toml")

    settings = {}
    for name, value in data.items():
        if name == "folders":
            continue
        check_value(name, value, where)
        if SETTINGS[name].kind == "path" and value:
            value = _resolve_file(value, path.parent, f"{where}: {name}")
        settings[name] = value
    if settings.get("drive_remote"):
        _check_remote(settings["drive_remote"], f"{where}: drive_remote")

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
        extra = _resolve_file(raw["extra_context"], path.parent, f"{tag}: extra_context") if "extra_context" in raw else ""
        if not isinstance(raw.get("note", ""), str):
            raise ConfigError(f"{tag}: 'note' must be text")
        if not isinstance(raw.get("event", ""), str):
            raise ConfigError(f"{tag}: 'event' must be text, e.g. event = \"Australia family trip\"")
        folders.append(Folder(id=fid, name=str(raw.get("name", "")).strip(), recursive=raw.get("recursive", False),
                              remote=remote, extra_context=extra, note=raw.get("note", "").strip(),
                              event=" ".join(raw.get("event", "").split())))
    return Config(path, settings, folders)


def _check_remote(value, what: str) -> None:
    if not isinstance(value, str) or not _REMOTE_RE.match(value):
        raise ConfigError(f"{what} must be an rclone remote NAME such as gdrive (no colon, no path)")


# --------------------------------------------------------------------------
# putting it together
# --------------------------------------------------------------------------
def resolve_targets(args, script_dir: Path, detect: Optional[Callable] = None) -> list:
    """Turn the command line + settings file into the list of things to process.
    Also fills every option the command line left unset (from settings.toml, then the built-in default)."""
    config_path = find_config(args.config, script_dir)
    cfg = load_config(config_path) if config_path else Config()
    home = config_path.parent if config_path else script_dir
    apply_settings(args, cfg.settings, home)
    if not args.context_file and (home / CONTEXT_NAME).is_file():   # convention: context.md next to settings.toml
        args.context_file = str(home / CONTEXT_NAME)

    if args.remote:                                        # plain rclone path, as always
        return [Target(args.remote, args.remote, args.recursive, "", args.context_file,
                       tuple(args.extra_context or ()), _notes(args.note), _event(getattr(args, "event", "")))]

    if args.folder_id:                                     # one-offs; reuse the config's name/settings if listed
        known = {f.id: f for f in cfg.folders}
        folders, seen = [], set()
        for raw in args.folder_id:
            fid = extract_folder_id(raw)
            if fid not in seen:
                seen.add(fid)
                folders.append(known.get(fid) or Folder(id=fid))
    else:
        folders = cfg.folders
        if not folders:
            where = f"{config_path} lists no folders" if config_path else f"no {DEFAULT_CONFIG} found"
            raise NoFolders(
                f"nothing to do: {where}. Give an rclone path (gdrive:Photos), use --folder-id ID, "
                f"or list folders in {DEFAULT_CONFIG} (see settings.example.toml)."
            )

    drive_remote = args.drive_remote
    if not drive_remote and any(not f.remote for f in folders):
        drive_remote = (detect or _default_detect)(args)       # the one Drive remote rclone has
    elif drive_remote:
        _check_remote(drive_remote, "drive_remote")
    # Context has two layers. Layer 1 (always): --context-file, else context_file in the settings,
    # else context.md next to them. Layer 2 (added on top): the folder's extra_context and note,
    # then --extra-context and --note.
    return [
        Target(build_remote(f.remote or drive_remote, f.id), f.label, args.recursive or f.recursive, f.id,
               args.context_file,
               tuple(([f.extra_context] if f.extra_context else []) + list(args.extra_context or ())),
               _notes([f.note] + list(args.note or ())), _event(getattr(args, "event", "")) or f.event)
        for f in folders
    ]


def _default_detect(args) -> str:
    from .detect import detect_remote   # imported here: detect.py needs rclone.py, which most callers never touch
    return detect_remote(args)


def _event(text) -> str:
    return " ".join(str(text or "").split())


def _notes(items) -> tuple:
    return tuple(n.strip() for n in (items or ()) if n and n.strip())


def read_context(path: str) -> str:
    """The text of a context file ('' for no file; <!-- comments --> removed). A missing or empty file is an error,
    not silently ignored - otherwise a typo'd path would quietly give you generic captions."""
    if not path:
        return ""
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"cannot read context file {path}: {exc.strerror or exc}")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()   # <!-- notes to yourself --> are not sent
    if not text:
        raise ConfigError(f"context file {path} is empty")
    return text


def build_context(target: Target) -> tuple:
    """Layer 1 + layer 2 as one block of text for the model, plus the list of what went into it
    (for the screen). Returns ("", []) when there is no context at all."""
    base = read_context(target.base_context)
    extras = [read_context(f) for f in target.extra_files] + list(target.notes)
    parts = ([Path(target.base_context).name] if base else []) + [Path(f).name for f in target.extra_files]
    if target.notes:
        parts.append(f"{len(target.notes)} note{'s' if len(target.notes) != 1 else ''}")
    blocks = []
    if base:
        blocks.append("GENERAL RULES (always follow these):\n" + base)
    if extras:
        head = ("EXTRA INFORMATION ABOUT THESE PHOTOS (facts and terms to use; the general rules above still "
                "decide style and format):" if base else "INFORMATION ABOUT THESE PHOTOS:")
        blocks.append(head + "\n" + "\n\n".join(extras))
    return "\n\n".join(blocks), parts


def save_folder(path: Path, folder_id: str, name: str = "", template: str = "") -> None:
    """Remember a folder in the settings file (created from `template` if it does not exist yet)."""
    text = path.read_text(encoding="utf-8") if path.exists() else template
    if text and not text.endswith("\n"):
        text += "\n"
    entry = f'\n[[folders]]\nid = "{folder_id}"\n' + (f"name = {json.dumps(name, ensure_ascii=False)}\n" if name else "")
    path.write_text(text + entry, encoding="utf-8")
