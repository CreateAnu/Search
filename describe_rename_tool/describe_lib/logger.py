"""Console + log-file output (adapted from your logger.py: same sinks, banner and summary style)."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from loguru import logger


class L:
    """Console + log files. Differences from logger.py: one remote per run
    instead of a folder dict, paths come from --workdir instead of being fixed
    at import time, and console lines carry no [label] prefix (there is only
    ever one label on screen)."""

    _run = None      # logger bound to this run's own log file
    _master = None   # logger bound to Master.log
    _label = ""

    @staticmethod
    def register(label: str, log_dir: Path) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        logger.remove()  # drop loguru's default console sink - L.log prints itself
        fmt = "[{time:HH:mm:ss}]  {message}"
        logger.add(log_dir / "Master.log", format=fmt, level="INFO",
                   filter=lambda r: r["extra"].get("sink") == "master")
        logger.add(log_dir / f"{label}.log", format=fmt, level="INFO",
                   filter=lambda r: r["extra"].get("sink") == "run")
        L._run = logger.bind(sink="run")
        L._master = logger.bind(sink="master")
        L._label = label

    @staticmethod
    def ts() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    @staticmethod
    def log(msg: str, also_print: bool = True) -> None:
        if L._run:
            L._run.info(msg)
        if also_print:
            print(msg)

    @staticmethod
    def error(msg: str) -> None:
        if L._run:
            L._run.error(msg)
        print(msg, file=sys.stderr)

    @staticmethod
    def master(msg: str) -> None:
        if L._master:
            L._master.info(msg)

    @staticmethod
    def banner(detail: str, mode_text: str) -> None:
        """Session-start header - the date lives here so lines stay short."""
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d  %H:%M:%S UTC")
        title = f"  SESSION START  ·  {detail}"
        width = max(len(title), len(mode_text) + 2, len(date_str) + 4) + 2
        border = "═" * width
        for line in ("", border, title, f"  {mode_text}", f"  {date_str}", border, ""):
            L.log(line)

    @staticmethod
    def phase_header(name: str) -> None:
        label = f"  {name.upper()}  "
        filler = "─" * max(0, 52 - len(label))
        L.log("")
        L.log(f"──{label}{filler}")

    @staticmethod
    def session_summary(done: int, errors: int, elapsed: float, notes: Optional[list] = None) -> None:
        L.log("")
        L.log("── SUMMARY ───────────────────────────────────────────────")
        L.log(f"  ✓  Done      {done}")
        L.log(f"  ✗  Errors    {errors}")
        L.log(f"  ⏱  Elapsed   {elapsed:.1f}s")
        for note in notes or []:
            L.log(f"  {note}")
        L.log("─" * 52)
        L.log("")
