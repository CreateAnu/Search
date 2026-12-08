"""STEP 3 - description -> safe file name (pure functions, no I/O)."""
from __future__ import annotations

import re
import unicodedata

from .errors import RcloneError


_LEAD_IMAGE = re.compile(
    r"^(?:(?:this|the|an?)\s+)?(?:image|photo|photograph|picture|screenshot)\s+"
    r"(?:shows|showing|depicts|depicting|features|captures|displays|contains|of)\s+",
    re.I,
)
_LEAD_THERE = re.compile(r"^there\s+(?:is|are)\s+", re.I)
_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "being", "been",
    "it", "its", "this", "that", "these", "those", "there", "which", "who",
}


def make_slug(description: str, max_words: int, max_chars: int) -> str:
    """'A golden retriever is playing in the snow.' -> 'golden-retriever-playing-in-snow'"""
    text = unicodedata.normalize("NFKD", description).encode("ascii", "ignore").decode("ascii")
    text = text.replace("'", "").replace("\u2019", "")
    sentences = [s for s in re.split(r"[.!?\n]", text) if s.strip()]
    sentence = sentences[0].strip() if sentences else ""
    sentence = _LEAD_IMAGE.sub("", sentence, count=1)
    sentence = _LEAD_THERE.sub("", sentence, count=1)
    words = [w for w in re.findall(r"[a-z0-9]+", sentence.lower()) if w not in _STOPWORDS]
    words = words[:max_words]
    while len(words) > 1 and len("-".join(words)) > max_chars:
        words.pop()
    return "-".join(words)[:max_chars].strip("-")


def slugify_plain(text: str, max_chars: int) -> str:
    """Used for names typed by hand at the --confirm prompt (no word dropping)."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return "-".join(re.findall(r"[a-z0-9]+", text.lower()))[:max_chars].strip("-")


def pick_name(dirpart: str, slug: str, ext: str, taken: dict, owner: str,
              own_name: str = "", max_tries: int = 1000) -> str:
    """First free name: slug.ext, slug-2.ext, slug-3.ext ... Case-insensitive,
    because Google Drive and Windows treat 'A.jpg' and 'a.jpg' as clashing.
    `own_name` is the file's current name: it is listed in `taken` too, but a
    file must not collide with itself (otherwise 'x.jpg' would become 'x-2.jpg')."""
    own = own_name.lower()
    for n in range(1, max_tries + 1):
        cand = f"{slug}{ext}" if n == 1 else f"{slug}-{n}{ext}"
        holder = taken.get((dirpart.lower(), cand.lower()))
        if holder is None or holder == owner or cand.lower() == own:
            return cand
    raise RcloneError("could not find a free file name")
