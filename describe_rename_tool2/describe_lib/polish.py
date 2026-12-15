"""Final tidy-up of a description, done in code - so the result does not depend on a small model
obeying every rule in the prompt (it follows them some of the time, not all of it).

  1. Names: when face recognition knows who is in the photo but the model wrote "A woman ..." anyway,
       a. sentences that only repeat the names ("The person is Joey.") are dropped,
       b. in code, "a man" / "a person" / "two people" is replaced by the name(s) - only when the number of
          faces in the photo equals the number of names, so nobody is mislabelled,
       c. otherwise the model is asked once to make that edit,
       d. "A Monica" becomes "Monica".
     The "Pictured: ..." line in faces.py stays as the last resort.
  2. Impressions: sentences or clauses about lighting, mood or atmosphere, and "..., suggesting a casual
     environment" tails, are removed. The words are yours to choose (settings.toml: avoid_words).
"""
from __future__ import annotations

import re
from typing import Callable, Optional

# a sentence ends at . ! ? followed by a capital; the character before the full stop must be lower case or a
# digit, so "V.B. Gandhi" and "Dr. Rao" are not split
_SPLIT = re.compile(r"(?<=[a-z0-9\"')\]][.!?])\s+(?=[A-Z\"'(])")
# tails that are always guesswork: ", suggesting a casual environment", ", which implies ..."
_TAIL_ALWAYS = re.compile(r",\s+(?:suggesting|implying|indicating|evoking|conveying|reflecting)\b[^.!?]*"
                          r"|,?\s+which\s+(?:suggests|implies|indicates|evokes|conveys)\b[^.!?]*", re.I)
# tails that can also be plain fact (", giving a thumbs up"): only cut when they talk about feel / mood
_TAIL_MAYBE = re.compile(r",\s+(?:giving|creating|adding|enhancing)\b[^.!?]*|,?\s+which\s+(?:gives|creates|adds)\b[^.!?]*", re.I)
_MOODY = re.compile(r"\b(?:feel|feeling|look|sense|impression|environment|setting|space|scene|warm|warmth|cozy|cosy|"
                    r"casual|inviting|welcoming|comfortable|comfort|intimate|relaxed|friendly|calm|peaceful|serene|"
                    r"nostalgic|lively|busy)\b", re.I)
# whole sentences that are only an impression: "The scene suggests a warm environment."
_VERDICT = re.compile(r"^(?:the|this)\s+(?:overall\s+)?(?:scene|setting|image|photo|picture|room|overall)\s+"
                      r"(?:suggests|implies|indicates|evokes|conveys|feels|gives|creates)\b", re.I)
_PREP = r"(?:with|in|under|by|from|using|against|through)"

_PERSON = r"(?:person|individual|man|woman|girl|boy|lady|gentleman|guy|child|figure)"
_PEOPLE = r"(?:people|persons|individuals|men|women|friends|characters|girls|boys|adults|guys|ladies)"
_NOT_ADJECTIVE = {"and", "or", "with", "in", "on", "at", "of", "to", "by", "from", "who", "that", "which", "is", "are",
                  "was", "were", "has", "have", "wearing", "holding", "sitting", "standing", "looking", "next",
                  "near", "behind", "beside", "for", "as", "while"}
_ADJ = r"(?:[A-Za-z][A-Za-z-]*\s+)"
_SINGLE = re.compile(r"\b(?P<art>a|an|the|this|one)\s+(?P<adj>" + _ADJ + r"{0,3}?)" + _PERSON + r"(?![-\w])", re.I)
_PAIR = re.compile(r"\b(?:a|the|one)\s+(?P<a1>" + _ADJ + r"{0,2}?)" + _PERSON + r"\s+and\s+(?:a|the|another)\s+"
                   r"(?P<a2>" + _ADJ + r"{0,2}?)" + _PERSON + r"(?![-\w])", re.I)
_COUNTED = re.compile(r"\b(?:the\s+)?(?P<n>two|three|four|five|both)\s+(?P<adj>" + _ADJ + r"{0,2}?)" + _PEOPLE + r"(?![-\w])", re.I)
_COUNT = {"two": 2, "both": 2, "three": 3, "four": 4, "five": 5}
# "The person is Joey." / "The people in the photo, from left to right, are Chandler, Joey."
_ECHO = re.compile(r"^(?:the|this)\s+(?:[\w-]+\s+){0,2}?(?:person|people|persons|individual|individuals|man|men|woman|women|"
                   r"friends)\s*(?:in\s+(?:the|this)\s+(?:photo|image|picture)\s*)?,?\s*(?:from\s+left\s+to\s+right\s*,?\s*)?"
                   r"(?:is|are)\s+(?P<rest>.+?)[.!]?$", re.I)


def parse_words(text) -> list:
    """'lighting, mood' -> ['lighting', 'mood']"""
    if isinstance(text, (list, tuple)):
        items = text
    else:
        items = re.split(r"[,;\n]", str(text or ""))
    return [w.strip().lower() for w in items if w and w.strip()]


def _alternatives(words: list) -> str:
    return "|".join(re.escape(w) for w in words)


# ---------------------------------------------------------------------------
# lighting / mood
# ---------------------------------------------------------------------------
def _cut_tails(body: str, pat) -> str:
    body = _TAIL_ALWAYS.sub("", body)

    def maybe(m):
        return "" if (pat.search(m.group(0)) or _MOODY.search(m.group(0))) else m.group(0)

    return _TAIL_MAYBE.sub(maybe, body)


def _clean_sentence(sentence: str, alt: str, first: bool) -> str:
    """The sentence without its talk about lighting/mood; "" if nothing worth keeping is left."""
    end = sentence[-1] if sentence[-1] in ".!?" else "."
    if not first and _VERDICT.match(sentence):
        return ""
    original = body = sentence.rstrip(".!? ")
    pat = re.compile(r"\b(?:" + alt + r")\b", re.I)
    body = _cut_tails(body, pat).rstrip(", ")
    match = pat.search(body)
    if match:
        if len(body[:match.start()].split()) <= 3:        # "The lighting is soft", "Overall mood: ..."
            return ""
        parts = re.split(r",\s+", body)
        body = ", ".join(p for i, p in enumerate(parts) if i == 0 or not pat.search(p))
        if pat.search(body):                              # "... in a room with natural lighting from a window"
            body = re.sub(r"\s+" + _PREP + r"\s+(?:(?!" + _PREP + r"\b)\S+\s+){0,3}?(?:" + alt + r")\b"
                          r"(?:\s+(?:from|through|of)\s+[^,;]*)?$", "", body, count=1, flags=re.I)
        if pat.search(body) and not first:
            return ""
    if body != original and len(body.split()) < 3:        # what is left is a fragment: "The scene.", "A person."
        return ""
    return (body + end) if body.strip() else ""


def strip_impressions(text: str, words: list) -> str:
    """Remove lighting / mood / atmosphere talk. Never returns an empty text: if everything would go, the
    original stays."""
    if not text or not words:
        return text
    alt = _alternatives(words)
    sentences = [s for s in _SPLIT.split(text.strip()) if s.strip()]
    cleaned = [c for c in (_clean_sentence(s, alt, i == 0) for i, s in enumerate(sentences)) if c]
    return " ".join(cleaned) if cleaned else text


# ---------------------------------------------------------------------------
# names
# ---------------------------------------------------------------------------
def names_missing(text: str, names: list) -> list:
    return [n for n in names if not re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", text, re.I)]


def _join(names: list) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _plain_adjectives(chunk: str) -> bool:
    return not any(w.strip().lower() in _NOT_ADJECTIVE for w in chunk.split())


def drop_echo(text: str, names: list) -> str:
    """Remove sentences that only say who is in the photo ("The person is Joey.") - the model copied the
    instruction instead of describing. Nothing is removed when it would leave no text."""
    if not names:
        return text
    sentences = [s for s in _SPLIT.split(text.strip()) if s.strip()]

    def is_echo(sentence: str) -> bool:
        m = _ECHO.match(sentence.strip())
        if not m:
            return False
        rest = m.group("rest")
        for n in sorted(names, key=len, reverse=True):
            rest = re.sub(r"(?<!\w)" + re.escape(n) + r"(?!\w)", "", rest, flags=re.I)
        return not re.sub(r"\b(?:and|both|all)\b|[\s,.&]", "", rest, flags=re.I)

    kept = [s for s in sentences if not is_echo(s)]
    return " ".join(kept) if kept and len(kept) < len(sentences) else text


def name_swap(text: str, names: list) -> str:
    """"A woman in a white veil ..." -> "Monica in a white veil ...". The caller has checked that the photo
    has exactly as many faces as names, so the swap cannot put a name on a stranger."""
    if not names:
        return text
    if len(names) == 1:
        done = []

        def one(m):
            if not _plain_adjectives(m.group("adj")):
                return m.group(0)
            if done and m.group("art").lower() not in ("the", "this"):
                return m.group(0)
            done.append(1)
            return names[0]

        return _SINGLE.sub(one, text)
    used = []

    def counted(m):
        if used or not _plain_adjectives(m.group("adj")) or _COUNT[m.group("n").lower()] != len(names):
            return m.group(0)
        used.append(1)
        return _join(names)

    out = _COUNTED.sub(counted, text)
    if len(names) == 2 and not used:
        def pair(m):
            if used or not (_plain_adjectives(m.group("a1")) and _plain_adjectives(m.group("a2"))):
                return m.group(0)
            used.append(1)
            return _join(names)

        out = _PAIR.sub(pair, out)
    return out


def fix_articles(text: str, names: list) -> str:
    """"A Monica in a veil" -> "Monica in a veil"."""
    for n in names:
        text = re.sub(r"\b(?i:an?|the|this|one)\s+(?=" + re.escape(n) + r"(?!\w))", "", text)
    return text


def rewrite_prompt(text: str, names: list) -> str:
    who = (f"The person in the photo is {names[0]}." if len(names) == 1
           else "The people in the photo, from left to right, are " + ", ".join(names) + ".")
    return (f'Here is a description of a photo:\n"{text}"\n\n{who} '
            "Rewrite the description so that it calls them by name instead of \"a man\", \"a woman\", \"a person\", "
            "\"an individual\" or \"two people\".\n"
            "Rules:\n"
            "- Replace those words by the name; do not add a sentence about who is who.\n"
            "- Keep every other fact exactly as it is. Add nothing new.\n"
            "- Do not describe anyone as a man, woman, girl or boy; the name is enough.\n"
            "- If you cannot tell who is who, write the names together, for example "
            f"\"{names[0]}{' and ' + names[1] if len(names) > 1 else ''} ...\".\n"
            "- Output only the rewritten description, nothing else.")


def clean_rewrite(raw: str, original: str, names: list) -> Optional[str]:
    """The model's rewrite if it is usable, else None (then the original text is kept)."""
    text = " ".join((raw or "").split())
    text = re.sub(r"^(?:here is|here's|rewritten|revised)[^:]{0,60}:\s*", "", text, flags=re.I)
    text = text.strip().strip('"“”').strip()
    if not text or "FACE RECOGNITION" in text:
        return None
    text = drop_echo(text, names)
    if names_missing(text, names):
        return None
    if not (0.4 * len(original) <= len(text) <= 1.35 * len(original) + 25):
        return None                                        # cut short, or ran on / invented extra
    return text


def polish(text: str, names: list, rewrite: Optional[Callable[[str], str]], avoid_words: list,
           log: Optional[Callable[[str], None]] = None, total: Optional[int] = None) -> str:
    """`total` = number of faces found in the photo (None = not known: then no word is swapped in code)."""
    say = log or (lambda m: None)
    if names:
        new = drop_echo(text, names)
        if new != text:
            say("polish: removed a sentence that only repeated the names")
            text = new
        if names_missing(text, names) and total is not None and total == len(names):
            new = name_swap(text, names)
            if new != text:
                say("polish: replaced 'a man/woman/person' by the recognised name(s)")
                text = new
        if names_missing(text, names) and rewrite:
            try:
                new = clean_rewrite(rewrite(rewrite_prompt(text, names)), text, names)
            except Exception as exc:                       # a failed edit never fails the description
                new = None
                say(f"polish: name rewrite failed ({exc})")
            if new:
                say("polish: model had left the names out - rewritten with them")
                text = new
            else:
                say("polish: name rewrite not usable - keeping the original text")
        text = fix_articles(text, names)
    cleaned = strip_impressions(text, avoid_words)
    if cleaned != text:
        say("polish: removed talk about lighting/mood")
    return cleaned