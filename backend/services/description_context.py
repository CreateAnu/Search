"""The two context layers that steer what a description says.

Layer 1 — the app's default: `description_context.md` next to app.py (or the
file named by DESCRIBE_CONTEXT_FILE). Owned by whoever runs the server;
applies to every user. Falls back to a short built-in version if the file is
missing, so a deploy that forgot the file still describes sensibly.

Layer 2 — the user's own extra context: free text a signed-in user writes,
facts or style ("these are family photos from Pune", "always find a creative
way to say it's a lovely shot"). One text per user, applied to everything
they describe — no per-album versions. Stored per tenant, added after layer
1, used for photos described from then on, and only ever for that user's own
photos.

`compose_prompt` mirrors the standalone describer's wording: context is
knowledge for the model, not part of the picture.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MAX_EXTRA_CHARS = 1000
MAX_BASE_CHARS = 6000

_BUILTIN_BASE = (
    "Write plain, natural sentences. Start with the main subject and what is happening, then the "
    "setting. Mention an occasion or place only if the picture makes it clear, and any clearly "
    "visible text. Describe only what can be seen. Never guess a person's name, age or relationship. "
    "Do not start with \"This image shows\"."
)

_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def load_base_context(path: Optional[str], default_path: Path) -> str:
    """The app's default context. Never raises."""
    candidate = Path(path) if path else default_path
    try:
        text = candidate.read_text(encoding="utf-8")
    except OSError:
        if path:
            logger.warning("DESCRIBE_CONTEXT_FILE %s could not be read; using the built-in default", candidate)
        return _BUILTIN_BASE
    text = _COMMENT_RE.sub("", text).strip()
    return text[:MAX_BASE_CHARS] or _BUILTIN_BASE


def clean_extra_context(raw) -> str:
    """A user's extra context: text only, control characters removed,
    blank lines collapsed, capped at MAX_EXTRA_CHARS."""
    if not isinstance(raw, str):
        return ""
    text = _CONTROL_RE.sub("", raw).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_EXTRA_CHARS].rstrip()


def combine_context(base: str, extra: str) -> str:
    base, extra = (base or "").strip(), (extra or "").strip()
    if base and extra:
        return f"{base}\n\n## The owner's own instructions (apply to every description)\n{extra}"
    return base or extra


def compose_prompt(context: str, task: str) -> str:
    if not context:
        return task
    return (
        f"BACKGROUND AND RULES (follow the rules):\n{context}\n\n"
        "Follow the rules and the owner's instructions about style and wording in every description. "
        "Facts in the background are knowledge for YOU, not part of the picture: never say that they "
        "are written or visible in the image, and never state a relationship, habit or fact from them "
        "unless the picture itself shows it. Mention written words only when a sign or caption in the "
        "image clearly shows them, and quote them exactly. Always keep to the length limit in the task.\n\n"
        f"TASK:\n{task}"
    )
