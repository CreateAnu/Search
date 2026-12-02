"""Centralized logging setup for the running server.

Why this exists: before this module, the server's only visibility into
its own behavior was ~15 bare `print()` calls in app.py/server.py plus
whatever uvicorn's default access log happened to show. That's fine for
`python server.py` on a laptop; it's not enough once this runs unattended
behind Docker on a VPS, where "what happened at 03:14 when the disk
filled up" has to come from whatever got written to stdout, and a log
aggregator (or even just `docker compose logs | grep`) needs each line
to be a parseable, leveled, timestamped record — not free-form text.

Design, matching the rest of this codebase's "stdlib first" posture
(see utils/admin_auth.py, utils/login_lockout.py — no new dependency
pulled in just for this):

- Logs go to stdout as one JSON object per line (LOG_FORMAT=json,
  the default) or a human-readable line (LOG_FORMAT=text, nicer for a
  local terminal). Either way: timestamp, level, logger name, message,
  and a `request_id` that ties every log line emitted while handling a
  given HTTP request together — see `request_id_ctx` below, set once
  per request by middleware/request_logging.py and read here on every
  record. Never a stack trace or secret value gets treated specially by
  this module; callers are responsible for not logging PG_DSN/API keys/
  tokens (same rule the rest of this codebase already follows — see
  config.py's module docstring).
- 12-factor: this app never writes to a log *file* or rotates one
  itself. It writes to stdout and lets whatever's running it (Docker's
  log driver, systemd, a `docker compose logs -f`) own collection,
  rotation, and shipping — the container has no persistent disk for
  logs anyway, and baking in file rotation here would just fight
  whatever the deployer's log driver already does.
- uvicorn's own `access_log` is turned off where this app calls
  `uvicorn.run(...)` (see server.py) — middleware/request_logging.py's
  RequestLoggingMiddleware replaces it with a structured line per
  request (method, path, status, duration_ms, client_ip, request_id),
  so there's exactly one access-log line per request instead of two
  differently-formatted ones.
"""
from __future__ import annotations

import json
import logging
import sys
import traceback
from contextvars import ContextVar
from datetime import datetime, timezone

# Set once per request by middleware/request_logging.py; every log line
# emitted anywhere while that request is being handled — a route, a
# service, this module's own logger — picks it up automatically via
# _RequestIdFilter below, with no need to thread a request/logger object
# through every function call. "-" outside of a request (startup/shutdown
# logs, background tasks) so the field is always present and always the
# same type, never missing/None depending on context.
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get()
        return True


class _JsonFormatter(logging.Formatter):
    """One JSON object per line. Deliberately hand-rolled instead of a
    dependency (python-json-logger etc.) — this app's logging needs are
    small and fixed, and every other "small, fixed need" in this
    codebase (HMAC tokens, PBKDF2 hashing) is stdlib-only for the same
    reason (see utils/admin_auth.py's docstring)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        # extra={...} passed to a logger call (method, path, status_code,
        # duration_ms, client_ip — see middleware/request_logging.py)
        # rides along on the record as plain attributes; anything that
        # isn't one of LogRecord's own built-in attributes is ours to
        # surface. Keeps this formatter generic instead of hardcoding
        # the one call site's field names.
        reserved = set(logging.LogRecord(
            "", 0, "", 0, "", (), None,
        ).__dict__.keys()) | {"message", "asctime", "request_id"}
        for key, value in record.__dict__.items():
            if key not in reserved:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = "".join(traceback.format_exception(*record.exc_info))
        return json.dumps(payload, default=str)


class _TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )


_configured = False


def configure_logging(level: str = "INFO", fmt: str = "json") -> None:
    """Call once, as early as possible in the process (server.py's main(),
    before the FastAPI app is built) — every `logging.getLogger(...)`
    anywhere in the codebase (this app's own modules, uvicorn's,
    dependencies') shares this one root configuration; nothing needs its
    own per-module setup.

    Idempotent — safe to call more than once (e.g. from a test harness
    that also imports server.py) without stacking duplicate handlers.
    """
    global _configured

    root = logging.getLogger()
    if _configured:
        root.setLevel(level.upper())
        return

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(_JsonFormatter() if fmt.lower() == "json" else _TextFormatter())

    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    # uvicorn's own loggers propagate up to root by default, which would
    # double-format their messages through whatever formatter *they*
    # already applied. Let them use this same handler/formatter directly
    # instead of their own, for one consistent log shape. uvicorn.access
    # is silenced entirely — access_log=False at the uvicorn.run() call
    # site (server.py) is what actually stops it from firing per-request;
    # this just also mutes it if something re-enables it.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    _configured = True
