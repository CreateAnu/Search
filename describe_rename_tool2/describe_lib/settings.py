"""Every option in one place: its built-in default and where it may come from.

Order of precedence, strongest first:
    1. a command-line flag         (python describe_rename.py --batch-size 20)
    2. settings.toml               (batch_size = 20)
    3. the built-in default below

Most things never need a flag: put them in settings.toml once.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .config import IMAGE_EXTS, MAX_LIMIT
from .errors import ConfigError
from .brief import LAYOUTS, STYLES
from .polish import DEFAULT_PLACES, DEFAULT_SOFTEN


@dataclass(frozen=True)
class Setting:
    default: object
    kind: str                  # "str" | "int" | "float" | "bool" | "path" (a file/folder, looked up next to settings.toml)
    choices: tuple = ()
    lo: Optional[float] = None
    hi: Optional[float] = None


# name == the attribute on the parsed command line (--batch-size -> batch_size)
SETTINGS = {
    # where
    "drive_remote": Setting("", "str"),                      # "" = find it with `rclone listremotes`
    "workdir": Setting("", "path"),                          # "" = a stable folder next to settings.toml
    "rclone": Setting("rclone", "str"),
    "rclone_flags": Setting("", "str"),
    # what to do
    "target": Setting("description", "str", ("description", "name", "both")),   # both = write the description AND rename the file (the short line becomes the name)
    "batch_size": Setting(10, "int", lo=1, hi=MAX_LIMIT),    # images per round
    "recursive": Setting(False, "bool"),
    "overwrite_description": Setting(False, "bool"),
    "retry_errors": Setting(True, "bool"),                   # images that failed last time are tried again
    "ext": Setting(IMAGE_EXTS, "str"),
    # the model
    "describer": Setting("auto", "str", ("auto", "openai", "llama-server", "local", "ollama", "command", "mock")),
    "model": Setting("", "str"),
    "api_url": Setting("http://localhost:8080/v1", "str"),
    "ollama_url": Setting("http://localhost:11434", "str"),
    "api_key": Setting("", "str"),
    "command": Setting("", "str"),
    "prompt": Setting("", "str"),
    "temperature": Setting(0.2, "float", lo=0.0, hi=2.0),   # low = steadier, more literal descriptions
    "thinking": Setting(False, "bool"),
    "avoid_words": Setting("lighting, shadow, shadows, atmosphere, ambience, ambiance, mood, vibe", "str"),   # sentences/clauses with these words are cut out of descriptions; "" = keep everything                    # let a reasoning model think first (slower, rarely better here)
    "soften_words": Setting(DEFAULT_SOFTEN, "str"),         # cut out of a sentence, the rest stays; also makes "The setting seems cozy." disappear
    "skip_places": Setting(DEFAULT_PLACES, "str"),          # the place is known from your context file: clauses/sentences about these places are not kept
    "prompt_file": Setting("", "path"),
    "context_file": Setting("", "path"),                     # "" = context.md next to settings.toml, if there
    "timeout": Setting(300, "int", lo=5),
    "max_side": Setting(1024, "int", lo=64),
    "model_workers": Setting(1, "int", lo=1, hi=16),
    # speed and text limits
    "transfers": Setting(0, "int", lo=0, hi=MAX_LIMIT),      # 0 = automatic (the batch size, at most 16)
    "desc_max_chars": Setting(500, "int", lo=20),             # everything written to the Drive description (short line + full text)
    # the second, short description: who + what is going on
    "short_description": Setting(True, "bool"),              # also write a short line (names + event) next to the full description
    "short_max_words": Setting(12, "int", lo=4, hi=40),      # the most words that line may have
    "short_style": Setting("slim", "str", STYLES),            # slim: names + a 4-word key point + event | full: longer key point | names: names + event only
    "short_layout": Setting("top", "str", LAYOUTS),          # top: short line first, then the full text | bottom | short: only the short line | full: only the full text
    # housekeeping after every batch (cleaner.py)
    "clean_after_batch": Setting(True, "bool"),              # delete the batch's downloaded images, leftovers and stale cache entries
    "face_cache_days": Setting(30, "int", lo=0),             # face cache entries unused for this many days are deleted (0 = never)
    "face_cache_max_mb": Setting(500, "int", lo=0),          # ...and the oldest go when the cache is bigger than this (0 = no limit)
    "max_words": Setting(8, "int", lo=1),
    "max_chars": Setting(80, "int", lo=10),
    # who is in the photo (face recognition; see faces.py)
    "faces": Setting("", "str"),                              # folder with one sub-folder of sample photos per person; "" = ./faces if it exists; "off" = never
    "face_model": Setting("buffalo_l", "str", ("buffalo_l", "buffalo_s")),   # buffalo_s is much faster (5-10x on a CPU), a bit less accurate
    "face_threshold": Setting(0.40, "float", lo=0.0, hi=1.0),  # how alike a face must be to a person's samples (--faces-check suggests a value)
    "face_margin": Setting(0.05, "float", lo=0.0, hi=1.0),     # ...and how much better than the second-best person
    "face_min_size": Setting(32, "int", lo=16),                # ignore faces narrower than this many pixels (too small to match)
    "face_max_faces": Setting(8, "int", lo=1, hi=50),          # in a crowd, only the biggest faces are looked at
    "face_det_size": Setting(640, "int", lo=160, hi=1280),     # detector resolution: bigger finds smaller faces, slower
    "face_names": Setting("rewrite", "str", ("rewrite", "add", "prompt")),   # if the model leaves a recognised person out: rewrite = ask it to fix the text (then "Pictured: ..." as a last resort); add = only "Pictured: ..."; prompt = nothing
    "face_det_thresh": Setting(0.5, "float", lo=0.1, hi=0.99),   # detector confidence needed to call something a face
    # finding the people in a Drive folder (extract.py: --extract, or the "Find people" tab)
    "extract_batch": Setting(20, "int", lo=1, hi=MAX_LIMIT),            # photos downloaded and scanned per round
    "extract_threshold": Setting(0.42, "float", lo=0.0, hi=1.0),        # how alike two faces must be to be one person
    "extract_min_photos": Setting(3, "int", lo=1),                       # people in fewer photos than this are not offered yet
    "extract_keep_min": Setting(8, "int", lo=1),                         # at least this many crops are kept per person (if there are that many)
    "extract_keep_max": Setting(20, "int", lo=1),                        # ...and at most this many
    "extract_min_face_px": Setting(40, "int", lo=16),                    # faces narrower than this are ignored (too small to be a good sample)
}


def check_value(name: str, value, where: str):
    """Validate one value from settings.toml; returns it, or raises ConfigError."""
    s = SETTINGS[name]
    if s.kind == "bool":
        ok = isinstance(value, bool)
    elif s.kind == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif s.kind == "float":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    else:
        ok = isinstance(value, str)
    if not ok:
        want = {"bool": "true or false", "int": "a whole number", "float": "a number"}.get(s.kind, "text in quotes")
        raise ConfigError(f"{where}: '{name}' must be {want}")
    if s.choices and value not in s.choices:
        raise ConfigError(f"{where}: '{name}' must be one of: {', '.join(s.choices)}")
    if s.kind in ("int", "float") and ((s.lo is not None and value < s.lo) or (s.hi is not None and value > s.hi)):
        span = f"between {s.lo} and {s.hi}" if s.hi is not None else f"at least {s.lo}"
        raise ConfigError(f"{where}: '{name}' must be {span}")
    return value


def resolve_faces_dir(raw: str, home: Path) -> str:
    """The folder of sample faces, or "" for no face recognition.
    "" = a `faces` folder next to settings.toml, if there is one with sub-folders in it; "off" = never."""
    raw = (raw or "").strip()
    if raw.lower() in ("off", "none", "no", "false"):
        return ""
    if not raw:
        auto = home / "faces"
        return str(auto) if auto.is_dir() and any(p.is_dir() for p in auto.iterdir()) else ""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = home / path
    if not path.is_dir():
        raise ConfigError(f"faces folder not found: {path}")
    return str(path)


def apply_settings(args, from_file: dict, home: Path) -> None:
    """Fill every option the command line left unset: settings.toml first, then the built-in default.
    `home` is where settings.toml lives (or the script folder) - used for the automatic workdir."""
    for name, s in SETTINGS.items():
        if getattr(args, name, None) is None:
            setattr(args, name, from_file.get(name, s.default))
    if args.describer in ("llama-server", "local"):      # same thing as "openai": any server with that API
        args.describer = "openai"
    args.faces = resolve_faces_dir(args.faces, home)
    if not args.transfers:                       # automatic: no point opening more streams than images
        args.transfers = min(args.batch_size, 16)
    if not args.workdir:
        # keep working on the old default folder if it exists (it holds earlier progress);
        # otherwise a FIXED place, so running from another directory cannot lose your progress
        old = Path.cwd() / "describe_rename_work"
        args.workdir = str(old if old.is_dir() else home / "describe_rename_work")
