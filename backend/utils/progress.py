"""Minimal, dependency-free CLI progress bar.

No `tqdm` — one more package to `pip install` mid-pipeline isn't worth it
for something this small. Renders a single self-overwriting line: a filled
bar, percent, elapsed time, and an ETA extrapolated from the average
per-item time so far, plus whatever running stats the caller passes in.

Services (`IndexingService`) never import this — they stay Flask/CLI
agnostic and only call an injected `on_progress` callback. This class is
what the CLI scripts (`scripts/load_dataset.py`) hand in as that
callback.
"""
from __future__ import annotations

import shutil
import sys
import time
from typing import Optional


class ProgressBar:
    def __init__(self, total: int, label: str = "", stream=sys.stdout):
        self._total = max(total, 1)
        self._label = label
        self._start = time.monotonic()
        self._stream = stream
        self._last_len = 0

    def _bar_width(self) -> int:
        cols = shutil.get_terminal_size(fallback=(100, 24)).columns
        return max(10, min(40, cols - 55))

    def update(self, current: int, stats: Optional[dict] = None) -> None:
        current = min(max(current, 0), self._total)
        frac = current / self._total
        width = self._bar_width()
        filled = int(width * frac)
        bar = "#" * filled + "-" * (width - filled)

        elapsed = time.monotonic() - self._start
        rate = current / elapsed if elapsed > 0 else 0
        eta = (self._total - current) / rate if rate > 0 else 0

        label = f"{self._label} " if self._label else ""
        suffix = "  " + ", ".join(f"{k} {v}" for k, v in stats.items()) if stats else ""
        line = (
            f"\r{label}[{bar}] {current}/{self._total} ({frac * 100:5.1f}%)"
            f"  elapsed {self._fmt(elapsed)}  ETA {self._fmt(eta)}{suffix}"
        )

        pad = max(0, self._last_len - len(line))
        self._stream.write(line + (" " * pad))
        self._stream.flush()
        self._last_len = len(line)

    def finish(self, stats: Optional[dict] = None) -> None:
        self.update(self._total, stats=stats)
        self._stream.write("\n")
        self._stream.flush()

    @staticmethod
    def _fmt(seconds: float) -> str:
        seconds = max(0, int(seconds))
        m, s = divmod(seconds, 60)
        h, m = divmod(m, 60)
        return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def make_callback(label: str, stream=sys.stdout):
    """Build an `on_progress(current, total, stats)` callback for
    IndexingService.

    `total` isn't known until the service has scanned the folder, so the
    bar is created lazily on the first call rather than up front, and the
    closing newline is written automatically once `current` reaches
    `total` — callers just pass the returned function straight in as
    `on_progress=` and don't manage the bar's lifecycle at all.
    """
    state = {"bar": None}

    def _callback(current: int, total: int, stats: dict) -> None:
        if total == 0:
            return  # empty folder — nothing to show a bar for
        if state["bar"] is None:
            state["bar"] = ProgressBar(total=total, label=label, stream=stream)
        state["bar"].update(current, stats)
        if current >= total:
            stream.write("\n")
            stream.flush()

    return _callback
