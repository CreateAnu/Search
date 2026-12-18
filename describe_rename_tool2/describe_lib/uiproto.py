"""The line protocol between the tool and the browser interface (webui.py).

With --ui-events the tool still prints its normal lines, and ALSO writes one JSON object per line, starting with
"@@EV ", for the things a page wants to draw (progress, one row per image, the batch to approve ...).
It reads the answers (approve / stop) as JSON lines on stdin. Nothing here is used in a normal terminal run.
"""
from __future__ import annotations

import json
import sys
import threading

PREFIX = "@@EV "
enabled = False
_lock = threading.Lock()


def emit(kind: str, **data) -> None:
    if not enabled:
        return
    line = PREFIX + json.dumps({"kind": kind, **data}, ensure_ascii=True)   # ASCII only: safe on any console encoding
    with _lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def read_message() -> dict:
    """One JSON line from the page ({"answer": "y"}); {} if the page went away (stdin closed)."""
    try:
        line = sys.stdin.readline()
    except (OSError, ValueError):
        return {}
    if not line:
        return {}
    try:
        data = json.loads(line)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
