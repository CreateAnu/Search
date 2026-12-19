"""Things the script can work out itself, so they need no flag and no setting."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Optional

from .errors import ConfigError, RcloneError
from .localnet import urlopen
from .rclone import Rclone
from .smart import split_command


# ---- which rclone remote -----------------------------------------------------
def parse_remotes(text: str) -> list:
    """`rclone listremotes --long` lines look like 'gdrive:  drive' -> [('gdrive', 'drive')]."""
    out = []
    for line in text.splitlines():
        name, _, kind = line.partition(":")
        if name.strip():
            out.append((name.strip(), kind.strip()))
    return out


def detect_remote(args) -> str:
    """The one Google Drive remote rclone knows about; an error that says what to do if there are none or several."""
    rclone = Rclone(args.rclone, split_command(args.rclone_flags) if args.rclone_flags else [])
    try:
        remotes = parse_remotes(rclone._run(["listremotes", "--long"]).stdout)
    except RcloneError as exc:
        raise ConfigError(str(exc))
    drives = [name for name, kind in remotes if kind == "drive"]
    if len(drives) == 1:
        return drives[0]
    if not drives:
        raise ConfigError("rclone has no Google Drive remote - create one with:  rclone config")
    raise ConfigError(f"rclone has several Google Drive remotes ({', '.join(drives)}) - "
                      "say which with drive_remote = \"...\" in settings.toml, or --drive-remote NAME")


# ---- which model server ------------------------------------------------------
def answers(url: str, timeout: float = 2.0) -> bool:
    """True if something is listening there and speaks HTTP (any status counts)."""
    try:
        with urlopen(url, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def detect_describer(args) -> str:
    """'openai' if a llama.cpp-style server answers, else 'ollama' if Ollama does."""
    if answers(args.api_url.rstrip("/") + "/models"):
        return "openai"
    if answers(args.ollama_url.rstrip("/") + "/api/tags"):
        return "ollama"
    raise ConfigError(f"no model server found at {args.api_url} (llama-server) or {args.ollama_url} (Ollama). "
                      "Start one, or set describer / api_url / ollama_url in settings.toml")


# Names of Ollama models that can look at pictures, best guess first.
_VISION_HINTS = ("gemma4", "qwen3-vl", "qwen3.5", "qwen2.5vl", "gemma3", "moondream", "minicpm-v",
                 "llama3.2-vision", "llava", "smolvlm", "internvl", "granite3.2-vision", "-vl", "vision")


def pick_ollama_model(names: list) -> str:
    """Of the models Ollama has installed, the first that looks like a vision model ('' if none)."""
    for hint in _VISION_HINTS:
        for name in names:
            if hint in name.lower():
                return name
    return ""


def installed_ollama_models(url: str) -> list:
    try:
        with urlopen(url.rstrip("/") + "/api/tags", timeout=5) as resp:
            return [m.get("name", "") for m in json.load(resp).get("models", [])]
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return []


def resolve_describer(args) -> Optional[str]:
    """Settle describer == 'auto' and an empty ollama model. Returns a one-line note for the screen, or None."""
    note = None
    if args.describer == "auto":
        args.describer = detect_describer(args)
        where = args.api_url if args.describer == "openai" else args.ollama_url
        note = f"model server: {'llama-server' if args.describer == 'openai' else args.describer} at {where}"
    if args.describer == "ollama" and not args.model:
        picked = pick_ollama_model(installed_ollama_models(args.ollama_url))
        if picked:
            args.model = picked
            note = (note + f", model {picked}") if note else f"model: {picked} (found in Ollama)"
    return note
