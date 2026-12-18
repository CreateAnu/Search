"""The second description: a short line with who is in the photo and what is going on.

    Chandler and Joey: birthday party

The names come from face recognition (so they are exact); only the few words about the event or activity
come from the model, as a plain text-only question about the full description (fast, and it cannot
invent names). If the model cannot be asked, a rule-based fallback takes the activity from the first
sentence. `settings.toml`: short_description, short_max_words, short_layout.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from .polish import _join

_STOP_END = {"a", "an", "the", "with", "and", "of", "in", "on", "at", "by", "to", "for", "while", "as", "who",
             "that", "his", "her", "their"}
_STOP_END |= {"is", "are", "was", "were"}
_VERBS = {"smiles", "stands", "sits", "holds", "wears", "looks", "leans", "laughs", "gestures", "poses", "kisses", "hugs",
          "reaches", "plays", "rides", "walks", "talks", "eats", "drinks", "reads", "sings", "dances", "points", "waves",
          "stares", "raises", "crosses", "lies", "kneels", "cries", "shouts", "dances"}
_ALWAYS_BREAK = {"at", "near", "beside", "behind", "next", "against", "under", "from", "by"}   # "smiling | at the camera"
_BREAK_AFTER_TWO = {"in", "on", "with"}                           # "holding a white bird | on a blue towel"
LAYOUTS = ("top", "bottom", "short", "full")
STYLES = ("slim", "full", "names")
SLIM_WORDS = 4                                                    # the longest key point in the "slim" style
_NO_ANSWER = {"none", "n/a", "na", "nothing", "unknown", "no event", "not applicable"}
_FILLER = {"the", "and", "with", "for", "from", "into", "onto", "that", "this", "they", "them", "his", "her", "their",
           "are", "was", "were", "has", "have", "who", "while", "over", "out", "its", "some", "very"}
_GENERIC_HEAD = re.compile(r"^(?:an?\s+|the\s+|one\s+)?(?:man|woman|person|guy|girl|lady|gentleman|boy|individual)\b"
                           r"(?:\s+(?:in|with|wearing|on))?\s*", re.I)


def _stems(text: str) -> set:
    """Words reduced to their first four letters, so "smiles" and "smiling" match."""
    return {w[:4] for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in _FILLER}


def grounded(phrase: str, *sources: str) -> bool:
    """Are at least half the words of `phrase` found in the description / file name? A small model asked for "the
    event" invents one ("birthday party", "sunshine beach day") when nothing in the picture says so."""
    words = _stems(phrase)
    if not words:
        return False
    known = set().union(*[_stems(s) for s in sources])
    return len(words & known) * 2 >= len(words)


def _words(text: str) -> int:
    return len(text.split())


def file_hint(name: str) -> str:
    """"f27a9de3_8c12...jpg" -> "", "66ed48f1_25 Moments When Joey And Chandler Won.jpg" -> "25 Moments When Joey
    And Chandler Won" - a file name sometimes names the event, hash-like ones say nothing."""
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name or "")
    stem = re.sub(r"[_\-]+", " ", stem)
    stem = re.sub(r"\b[0-9a-f]{6,}\b", " ", stem, flags=re.I)         # hash pieces
    stem = re.sub(r"\(\d+\)", " ", stem)                              # "(12)"
    stem = " ".join(stem.split())
    return stem[:90] if len(re.findall(r"[A-Za-z]{3,}", stem)) >= 1 else ""


def names_part(names: list, max_words: int) -> str:
    """"Chandler, Ross and Joey" - and if that would eat the whole line: "Chandler, Ross +4 more"."""
    if not names:
        return ""
    room = max(2, max_words - 3)                                      # keep at least 3 words for the event
    text = _join(list(names))
    if _words(text) <= room:
        return text
    for n in range(len(names) - 1, 0, -1):
        text = ", ".join(names[:n]) + f" +{len(names) - n} more"
        if _words(text) <= room:
            return text
    return f"{names[0]} +{len(names) - 1} more"


_ALLOWED_NEW = {"duri", "take", "even", "phot", "here", "occa", "part", "imag", "pict", "from", "held", "this", "also", "ther"}


def weave_prompt(text: str, event: str) -> str:
    return (f'Photo description: "{text}"\n'
            f'These photos were taken at / during: "{event}"\n\n'
            "Rewrite the description so that it says this once, in a short natural clause, and keep everything else exactly as it is. "
            "Do not add any person, object, action, place, feeling or detail, and do not say what usually happens at such an event. "
            "Reply with only the rewritten description.")


def weave_event(text: str, event: str, rewrite: Optional[Callable[[str], str]], names: Optional[list] = None,
                log: Optional[Callable[[str], None]] = None) -> str:
    """Let the text model fit the folder's event into the finished description ("... at Founders Day in Pune"), as a
    text-only edit with no picture, so it has nothing to embroider. The edit is only used if it passes checks: it says the
    event, still has every recognised name, adds no more than a couple of new words, and keeps about the same length.
    Otherwise the original comes back and the caller adds a plain "Taken: <event>." instead."""
    say = log or (lambda m: None)
    if not event or not text or rewrite is None:
        return text
    ev = _stems(event)
    if ev and len(ev & _stems(text)) * 2 >= len(ev):                 # already says it
        return text
    try:
        raw = rewrite(weave_prompt(text, event))
    except Exception as exc:
        say(f"event: model call failed ({exc}) - added it as a plain sentence instead")
        return text
    new = " ".join((raw or "").split()).strip().strip("\"“”")
    old_stems, new_stems = _stems(text), _stems(new)
    extra = new_stems - old_stems - ev - _ALLOWED_NEW
    problems = []
    if not new or len(ev & new_stems) * 2 < len(ev):
        problems.append("it left the event out")
    if len(extra) > 2:
        problems.append("it added new things: " + ", ".join(sorted(extra)[:4]))
    if any(n.lower() not in new.lower() for n in (names or []) if n.lower() in text.lower()):
        problems.append("it lost a name")
    if len(new) > len(text) + len(event) + 60 or len(new) < len(text) * 0.8:
        problems.append("it changed the length too much")
    if problems:
        say("event: " + "; ".join(problems) + " - added it as a plain sentence instead")
        return text
    return new


def phrase_prompt(full: str, k: int, hint: str, event: str = "") -> str:
    hint_line = f'File name (it may mention the event): "{hint}"\n' if hint else ""
    if event:
        hint_line += f'Place / occasion (added to the line separately - do not repeat it): "{event}"\n'
    return (f'Photo description: "{full}"\n{hint_line}\n'
            f"Say what is happening in at most {k} words: the event, or what the people are doing.\n"
            "Rules: use only what the description or the file name says - never guess an occasion. "
            "No people's names, no words like man or woman, no clothes, no room or place details unless they ARE the event. "
            "If nothing specific is going on, reply with just: none. "
            "Reply with only those words, no full stop.")


def clean_phrase(raw: str, names: list, k: int) -> str:
    """The model's answer as a short phrase, or "" when it is not usable."""
    text = " ".join((raw or "").split("\n")[0].split()) if raw else ""
    text = re.sub(r"^(?:here is|here's|answer|event|activity)[^:]{0,30}:\s*", "", text, flags=re.I)
    text = text.strip().strip("\"'“”‘’ ").rstrip(".!?;,: ")
    if not text or "FACE RECOGNITION" in text or text.lower() in _NO_ANSWER or re.search(r"\b(?:photo|image|picture) of\b", text, re.I):
        return ""
    for n in sorted(names, key=len, reverse=True):                     # the names are added by the code, not the model
        text = re.sub(r"(?<!\w)" + re.escape(n) + r"(?:'s)?(?!\w)", "", text, flags=re.I)
    text = re.sub(r"\s+,", ",", re.sub(r"^(?:and|with|,)\s+", "", " ".join(text.split()), flags=re.I)).strip(" ,")
    if names:                                                         # "Joey: man in a costume stands" -> "Joey: in a costume stands"
        text = _GENERIC_HEAD.sub("", text).strip()
    return _trim(text, k)


def _trim(text: str, k: int) -> str:
    words = text.split()[:k]
    while words and words[-1].lower().strip(",;") in _STOP_END:
        words.pop()
    return " ".join(words).rstrip(",;:. ")


def fallback_phrase(full: str, names: list, k: int) -> str:
    """No model: what the first sentence says the person is doing ("holding a white bird")."""
    first = re.split(r"(?<=[a-z0-9\"')\]][.!?])\s+", (full or "").strip())[0] if full else ""
    first = re.sub(r"^Pictured:[^.]*\.\s*", "", first)
    for n in sorted(names, key=len, reverse=True):
        first = re.sub(r"(?<!\w)" + re.escape(n) + r"(?:'s)?(?!\w)", "", first, flags=re.I)
    words = first.replace(",", " ,").split()
    for i, w in enumerate(words):
        if (w.lower().endswith("ing") and len(w) > 4) or w.lower() in _VERBS:   # holding, wearing ... / smiles, stands ...
            chunk = []
            for x in words[i:]:
                low = x.lower()
                if x == "," or (chunk and (low in _ALWAYS_BREAK or (len(chunk) >= 2 and low in _BREAK_AFTER_TWO))):
                    break
                chunk.append(x)
            return _trim(" ".join(chunk), k)
    chunk = []                                                        # no "-ing" word: the start of the sentence
    for x in words:
        if x == "," or (len(chunk) >= 3 and x.lower() in _ALWAYS_BREAK | _BREAK_AFTER_TWO):
            break
        chunk.append(x)
    return _trim(" ".join(chunk), k)


def event_part(event: str, max_words: int) -> str:
    """The folder's event line, shortened to fit: "Australia family trip" stays, a long sentence is cut."""
    words = " ".join((event or "").replace("\n", " ").split()).strip(" .,;:").split()
    return _trim(" ".join(words[:max_words]), max_words)


def _without(phrase: str, event: str) -> str:
    """Drop the words of the event the model repeated anyway ("a Disneyland ride" -> "a ride"), the event is added by us."""
    gone = _stems(event)
    if not gone or not phrase:
        return phrase
    kept = [w for w in phrase.split() if w.lower().strip(",;:.")[:4] not in gone or len(w.strip(",;:.")) < 4]
    return _trim(" ".join(kept), 99).strip(" ,")


def _lower_first(phrase: str) -> str:
    """"Birthday party" -> "birthday party" after "Joey: ", but "Central Perk gig" keeps its capitals."""
    words = phrase.split()
    if not words or (len(words) > 1 and words[1][:1].isupper()) or words[0][1:2].isupper():
        return phrase
    return phrase[:1].lower() + phrase[1:]


def make_short(full: str, names: list, filename: str, max_words: int,
               rewrite: Optional[Callable[[str], str]] = None,
               log: Optional[Callable[[str], None]] = None, event: str = "", style: str = "full") -> str:
    """The short line: names first, then the key point of THIS picture (what is going on, from the model), then the
    folder's event if there is one, at most `max_words` words:
      style "full"  Leena and Prashant: walking in a forest, Australia family trip   (key point as long as there is room)
      style "slim"  Leena and Prashant: walking, Australia family trip               (key point of at most 4 words)
      style "names" Leena and Prashant: Australia family trip                        (no key point, no model call)
    The event is the owner's own words, so it is added by the code and never guessed by the model."""
    say = log or (lambda m: None)
    head = names_part(names, max_words)
    used = _words(head)
    ev = ""
    names_only = bool(event) and style == "names" and bool(head)      # "Leena and Prashant: Founders Day in Pune", nothing else
    if event:
        ev = event_part(event, max(2, max_words - used) if names_only else min(5, max(2, max_words - used - 2)))
    k = max_words - used - _words(ev)
    if names_only or k < 2:                                           # no room for a key point: names + event only
        k = 0
    elif head:
        k = max(2, k)
    if style == "slim" and k:
        k = min(k, SLIM_WORDS)                                        # just the key point, a few words
    phrase = ""
    hint = file_hint(filename)
    if k and rewrite is not None and full:
        try:
            phrase = clean_phrase(rewrite(phrase_prompt(full, k, hint, ev)), names, k)
        except Exception as exc:                                      # a failed extra call never fails the image
            say(f"short description: model call failed ({exc}) - used the first sentence instead")
        if phrase and not grounded(phrase, full, hint):
            say(f"short description: '{phrase}' is not in the description - used the first sentence instead")
            phrase = ""
    if k and not phrase:
        phrase = fallback_phrase(full, names, k)
    if ev:
        phrase = _trim(_without(phrase, ev), k) if k else ""
    if head and phrase:
        short = f"{head}: {_lower_first(phrase)}"
    else:
        short = head or phrase
    if ev:
        if not short:
            short = ev
        elif head and not phrase:
            short = f"{short}: {ev}"                                  # "Leena: Australia family trip"
        else:
            short = f"{short}, {ev}"
        short = " ".join(short.split()[:max_words]).rstrip(",;: ")
    else:
        short = _trim(short, max_words) if not head else " ".join(short.split()[:max_words]).rstrip(",;: ")
    return short[:1].upper() + short[1:] if short else ""


def fit(text: str, max_chars: int) -> str:
    """Trim at a word end (the same rule as describers.fit_text, kept here to avoid an import cycle)."""
    text = " ".join((text or "").split())
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= max_chars // 2:
        return cut[: end + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "..."


def compose(short: str, full: str, layout: str, max_chars: int) -> str:
    """The text that goes into Drive's Description field. top = short line, blank line, full description;
    bottom = the other way round; short / full = only one of them. The whole thing stays within max_chars,
    the full description is the part that gets trimmed."""
    short = fit(short, max_chars)
    if layout == "short" and short:
        return short
    if layout == "full" or not short:
        return fit(full, max_chars)
    room = max_chars - len(short) - 2
    if room < 40:                                                     # no space for both: the short one wins
        return short
    body = fit(full, room)
    return f"{short}\n\n{body}" if layout == "top" else f"{body}\n\n{short}"
