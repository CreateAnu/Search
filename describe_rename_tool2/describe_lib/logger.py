"""Console + log-file output.

Two channels with different jobs:
  * the LOG FILES (<workdir>/logs) always get the full detail - banner, every
    image, timings, raw rclone errors;
  * the CONSOLE gets a short view of the same run, so a 100-image batch does
    not scroll for pages.  -v brings the full detail back, -q cuts it to the
    result line and errors.

Console verbosity:  0 = quiet (-q)   1 = normal (default)   2 = verbose (-v)
"""
from __future__ import annotations

import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Union

from loguru import logger

Lines = Union[str, Iterable[str]]


def _as_list(lines: Lines) -> list:
    return [lines] if isinstance(lines, str) else list(lines)


class L:
    _run = None      # logger bound to this run's own log file
    _master = None   # logger bound to Master.log
    verbosity = 1

    # -- setup ----------------------------------------------------------------
    @staticmethod
    def register(label: str, log_dir: Path) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        logger.remove()  # drop loguru's default console sink - we print ourselves
        fmt = "[{time:HH:mm:ss}]  {message}"
        logger.add(log_dir / "Master.log", format=fmt, level="INFO",
                   filter=lambda r: r["extra"].get("sink") == "master")
        logger.add(log_dir / f"{label}.log", format=fmt, level="INFO",
                   filter=lambda r: r["extra"].get("sink") == "run")
        L._run = logger.bind(sink="run")
        L._master = logger.bind(sink="master")

    @staticmethod
    def set_verbosity(level: int) -> None:
        L.verbosity = level

    @staticmethod
    def ts() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # -- the three ways to write ----------------------------------------------
    @staticmethod
    def file(lines: Lines) -> None:
        """Log file only."""
        if L._run:
            for line in _as_list(lines):
                L._run.info(line)

    @staticmethod
    def console(lines: Lines, level: int = 1, clip: bool = False) -> None:
        """Console only, when the verbosity is at least `level`. `clip` cuts each
        line to the terminal width so long paths/descriptions never wrap."""
        if L.verbosity < level:
            return
        for line in _as_list(lines):
            print(L.clip(line) if clip else line)

    @staticmethod
    def log(lines: Lines, also_print: bool = True, level: int = 1) -> None:
        """Same text to the log file and the console."""
        L.file(lines)
        if also_print:
            L.console(lines, level)

    @staticmethod
    def dual(full: Lines, compact: Lines, level: int = 1) -> None:
        """Full text to the log file; the console gets `compact` (or `full` with -v)."""
        L.file(full)
        if L.verbosity >= 2:
            L.console(full, level)
        else:
            L.console(compact, level, clip=True)

    @staticmethod
    def error(msg: str) -> None:
        """Always shown, even with -q."""
        if L._run:
            L._run.error(msg)
        print(msg, file=sys.stderr)

    @staticmethod
    def master(msg: str) -> None:
        if L._master:
            L._master.info(msg)

    # -- helpers --------------------------------------------------------------
    @staticmethod
    def clip(text: str) -> str:
        """Trim to the terminal width - only when writing to a real terminal."""
        if not sys.stdout.isatty():
            return text
        width = max(40, shutil.get_terminal_size((100, 24)).columns - 1)
        return text if len(text) <= width else text[: width - 1] + "…"

    @staticmethod
    def rule(title: str, width: int = 60) -> str:
        if sys.stdout.isatty():  # never wider than the window, so it is not clipped later
            width = min(width, max(40, shutil.get_terminal_size((100, 24)).columns - 1))
        label = f"── {title} "
        return label + "─" * max(3, width - len(label))

    @staticmethod
    def box(title: str, rows: list) -> list:
        """The framed header kept in the log file (the date lives here so lines stay short)."""
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d  %H:%M:%S UTC")
        rows = [f"  {r}" for r in rows] + [f"  {date_str}"]
        width = max(len(title), *(len(r) for r in rows)) + 2
        border = "═" * width
        return ["", border, title, *rows, border, ""]
