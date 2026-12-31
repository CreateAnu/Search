"""Pure helpers for the description feature — text clean-up and the
vector arithmetic that lets a description influence search. No I/O, no
framework imports, so tests/test_description_text.py can exercise all of
it directly.

How a description reaches search: Nomic's text and image vectors live in
one shared space (that is what lets a typed query find a photo at all), so
embedding the description with the same `embed_text` call a search query
uses gives a vector that is directly comparable to the photo's. The
stored vector is then

        stored = unit(image_vector) + w * unit(description_vector)

Cosine distance ignores overall length, so `stored` ranks exactly like a
normalised blend would — but because it is a plain sum, it can be undone
exactly: to change or remove a description later, subtract
`w * unit(old_description_vector)` and add the new one. Nothing about the
original picture vector has to be stored separately.
"""
from __future__ import annotations

import math
import re
from typing import List, Optional, Sequence

# Hard ceiling regardless of the configured word limit — a description is
# a caption, and this also bounds what is ever embedded or stored.
MAX_CHARS = 600

_PREAMBLE = re.compile(
    r"^(?:(?:this|the)\s+(?:image|photo|picture|photograph)\s+(?:shows|depicts|features|captures)\s*:?\s*"
    r"|(?:image|photo|picture)\s*:\s*|description\s*:\s*|caption\s*:\s*)",
    re.IGNORECASE,
)
_MARKDOWN = re.compile(r"[*_`#>]+")
_SPACES = re.compile(r"\s+")


def clean_description(raw: Optional[str], max_words: int) -> str:
    """Tidy model output (or typed input) into one plain caption: no
    markdown, quotes or leading "This image shows", whitespace collapsed,
    cut to `max_words` words (and MAX_CHARS characters). Returns "" for
    empty input."""
    if not raw:
        return ""
    text = _MARKDOWN.sub("", str(raw))
    text = _SPACES.sub(" ", text).strip().strip("\"'“”‘’ ").strip()
    text = _PREAMBLE.sub("", text).strip()
    if text:
        text = text[0].upper() + text[1:]
    words = text.split(" ") if text else []
    if max_words > 0 and len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(",;:- ")
        if text and text[-1] not in ".!?":
            text += "."
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0].rstrip(",;:- ")
        if text and text[-1] not in ".!?":
            text += "."
    return text


def _norm(vec: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in vec))


def unit(vec: Sequence[float]) -> List[float]:
    n = _norm(vec)
    return [x / n for x in vec] if n else list(vec)


def apply_description(
    stored: Sequence[float],
    *,
    old_text_vec: Optional[Sequence[float]],
    old_weight: Optional[float],
    new_text_vec: Optional[Sequence[float]],
    new_weight: float,
) -> List[float]:
    """Return the new stored vector.

    `old_weight` is None when the stored vector has never had a
    description mixed in (so it is the plain picture/chunk vector and is
    normalised first). Otherwise the previous description's share is
    subtracted back out — `old_text_vec` must then be that description's
    vector, re-embedded from its stored text. `new_text_vec` None means
    "no description now"."""
    if old_weight is None or old_text_vec is None:
        base = unit(stored)
    else:
        if len(old_text_vec) != len(stored):
            raise ValueError("description vector and stored vector have different sizes")
        ou = unit(old_text_vec)
        base = [s - old_weight * o for s, o in zip(stored, ou)]
    if new_text_vec is None:
        return base
    if len(new_text_vec) != len(base):
        raise ValueError("description vector and stored vector have different sizes")
    nu = unit(new_text_vec)
    return [b + new_weight * n for b, n in zip(base, nu)]
