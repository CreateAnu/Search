"""Secrets (the API key) belong in a `.env` file, not in settings.toml.

A line  DESCRIBE_API_KEY=sk-...  in a file called `.env` is read at start-up and turned into an
environment variable - unless that variable is already set in the real environment, which wins.
Looked for, in this order: next to describe_rename.py, in the folder you start it from, and one
folder up. (A `.env` inside `.venv` is never read - that folder is Python's, not yours.)
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List, Optional


def parse_env(text: str) -> dict:
    """KEY=VALUE lines; `export ` prefix, quotes, blank lines and #comments are fine."""
    out = {}
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key or not key.replace("_", "").isalnum():
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value.endswith(value[:1]) and len(value) >= 2:
            value = value[1:-1]
        elif " #" in value:                      # trailing comment on an unquoted value
            value = value.split(" #", 1)[0].rstrip()
        out[key] = value
    return out


def candidate_files(script_dir: Path, cwd: Optional[Path] = None) -> List[Path]:
    cwd = cwd or Path.cwd()
    seen, out = set(), []
    for d in (script_dir, cwd, script_dir.parent):
        f = (d / ".env").resolve()
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def load_env(files: Iterable[Path], environ=None) -> List[str]:
    """Read the files; set what is not set yet. Returns the names of the files that were used."""
    environ = os.environ if environ is None else environ
    used = []
    for f in files:
        try:
            if not f.is_file():
                continue
            values = parse_env(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        used.append(str(f))
        for key, value in values.items():
            if value and not environ.get(key):          # a real environment variable (or an earlier file) wins
                environ[key] = value
    return used
