"""STEP 5 - state file + manifest (local files only)."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from .logger import L


@dataclass
class Record:
    base: str
    original_path: str
    original_name: str
    size: int
    modtime: str
    status: str
    mime: str = ""
    description: str = ""
    short: str = ""
    new_name: str = ""
    new_path: str = ""
    mode: str = ""
    describer: str = ""
    reason: str = ""
    ts: str = ""


CSV_FIELDS = [
    "status", "original_path", "new_path", "short", "description", "reason",
    "mode", "describer", "size", "modtime", "mime", "ts",
]


def rec_key(entry_or_rec) -> str:
    """A file is identified by path + size + modtime, so a different file that
    later reuses the same path is never confused with one already handled."""
    if isinstance(entry_or_rec, Record):
        return f"{entry_or_rec.original_path}|{entry_or_rec.size}|{entry_or_rec.modtime}"
    return f"{entry_or_rec['Path']}|{entry_or_rec['Size']}|{entry_or_rec['ModTime']}"


class StateStore:
    """Append-only JSONL. One line is written per image the moment it is
    finished, so a crash or Ctrl+C never loses completed work."""

    def __init__(self, path: Path):
        self.path = path
        self.records: dict = {}
        if path.exists():
            with path.open(encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = Record(**json.loads(line))
                    except (json.JSONDecodeError, TypeError):
                        L.log(f"  ! ignoring unreadable state line {lineno}")
                        continue
                    self.records[rec_key(rec)] = rec  # latest line wins

    def put(self, rec: Record) -> None:
        self.records[rec_key(rec)] = rec
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
            fh.flush()

    def get(self, key: str) -> Optional[Record]:
        return self.records.get(key)

    def export(self, json_path: Path, csv_path: Path) -> None:
        rows = sorted(self.records.values(), key=lambda r: (r.original_path.lower(), r.ts))
        json_path.write_text(
            json.dumps([asdict(r) for r in rows], indent=2, ensure_ascii=False), encoding="utf-8"
        )
        with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:  # utf-8-sig: opens cleanly in Excel
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow(asdict(r))


def run_dir_for(workdir: Path, base: str) -> Path:
    by_id = re.fullmatch(r"([^:,]+),root_folder_id=([A-Za-z0-9_-]+):", base)   # 'gdrive,root_folder_id=1AbC...:'
    if by_id:
        label = f"{by_id.group(1)}_id_{by_id.group(2)[:12]}"
    else:
        label = re.sub(r"[^A-Za-z0-9]+", "_", base).strip("_")[:40] or "remote"
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
    return workdir / f"{label}-{digest}"
