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
                          r"|,?\s+which\s+(?:suggests|implies|indicates|evokes|conveys)\b[^.!?]*"
                          r"|,?\s+(?:in|with)\s+an?\s+(?:[\w-]+\s+){0,2}?(?:setting|scene|atmosphere|space|environment|room)"
                          r"\s+that\s+(?:suggests|implies|indicates|evokes|conveys)\b[^.!?]*", re.I)
# tails that can also be plain fact (", giving a thumbs up"): only cut when they talk about feel / mood
_TAIL_MAYBE = re.compile(r",\s+(?:giving|creating|adding|enhancing)\b[^.!?]*|,?\s+which\s+(?:gives|creates|adds)\b[^.!?]*", re.I)
_MOODY = re.compile(r"\b(?:feel|feeling|look|sense|impression|environment|setting|space|scene|warm|warmth|cozy|cosy|"
                    r"casual|inviting|welcoming|comfortable|comfort|intimate|relaxed|friendly|calm|peaceful|serene|"
                    r"nostalgic|lively|busy)\b", re.I)
# whole sentences that are only an impression: "The scene suggests a warm environment."
_VERDICT = re.compile(r"^(?:the|this)\s+(?:overall\s+)?(?:scene|setting|image|photo|picture|room|overall)\s+"
                      r"(?:suggests|implies|indicates|evokes|conveys|feels|gives|creates)\b", re.I)
_MOOD_ADJ = (r"casual|domestic|cozy|cosy|warm|calm|relaxed|friendly|intimate|inviting|lively|serene|peaceful|"
             r"nostalgic")
_SUBJECT = r"(?:scene|setting|settings|image|photo|picture|room|space|environment|atmosphere|background)"
_VERDICT_IS = re.compile(r"^(?:the|this)\s+(?:overall\s+)?" + _SUBJECT + r"\s+(?:is|seems|appears|looks|feels)\b(?P<rest>.*)$", re.I)
# words cut out of a sentence in place (the sentence stays): settings.toml soften_words
DEFAULT_SOFTEN = "cozy, cosy, inviting, welcoming, intimate, homey, homely, nostalgic, serene, peaceful"
# fixed in-place rules
_INLINE = [
    (re.compile(r"\b(?:dimly|softly|warmly)[ -]lit\s+", re.I), ""),                       # "a dimly lit room"
    (re.compile(r"\bcasual(?:\s+and\s+\w+)?\s+(?=(?:indoor\s+|outdoor\s+)?(?:setting|environment|space|scene|atmosphere)\b)", re.I), ""),
    (re.compile(r",?\s+(?:with|in)\s+an?\s+(?:indoor\s+|outdoor\s+)?(?:setting|environment|space)(?=[.,;!?]|$)", re.I), ""),
]
_NEVER = re.compile(r"(?!x)x")
# places: settings.toml skip_places - the place is known from your context file, so it is not described again
DEFAULT_PLACES = "setting, environment, space, location, living room, room, indoor, indoors"
_NEXT_PIECE_STARTS_NEW_CLAUSE = re.compile(r",\s+(?!(?:\w{3,}(?:ing|ed)|and|with|in|on|at|while|who|which|that|the|an?)\b)[^,.;]*", re.I)
_DANGLING = {"a", "an", "the", "soft", "warm", "natural", "dim", "bright", "harsh", "gentle", "low", "ambient",
             "golden", "subtle", "diffuse"}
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
# the text itself says there is more than one person: then "a man" / "the man" cannot all be the one recognised person
_MANY = re.compile(r"\b(?:two|three|four|five|six|both|several|many|a group of|a couple of)\s+(?:[\w-]+\s+){0,2}?" + _PEOPLE + r"\b"
                   r"|\b(?:other|another|second|third)\s+(?:man|woman|person|individual|guy|girl)\b"
                   r"|\b(?:man|woman|person)\s+on\s+the\s+(?:left|right)\b|\b(?:a|the)\s+man\s+and\s+(?:a|the)\s+woman\b", re.I)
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


class _Rules:
    def __init__(self, words: list, soften: list, places: list):
        self.places = places
        place = _alternatives(sorted(places, key=len, reverse=True)) if places else "(?!x)x"
        self.place_clause = re.compile(
            r",?\s+(?:in|inside|within|with|at)\s+(?:an?|the)\s+(?:[\w-]+\s+){0,3}?(?:" + place + r")\b"
            r"(?:\s+(?P<with>with|featuring|including)\b[^,.;]*|\s+visible\b)?", re.I)
        self.place_sentence = re.compile(r"^(?:the|this)\s+(?:overall\s+)?(?:[\w-]+\s+){0,2}?(?:" + place + r"|scene)\b", re.I)
        self.alt = _alternatives(words)
        self.pat = re.compile(r"\b(?:" + self.alt + r")\b", re.I) if words else _NEVER
        self.inline = list(_INLINE)
        if soften:
            self.inline.insert(1, (re.compile(r"\b(?:" + _alternatives(soften) + r")\b,?\s+", re.I), ""))
        mood = list(dict.fromkeys(soften + words + _MOOD_ADJ.split("|")))
        self.mood = re.compile(r"\b(?:" + _alternatives(mood) + r"|(?:dimly|softly|warmly)\s+lit)\b", re.I)

    def drop_places(self, sentence: str) -> str:
        """"..., standing in a room with wooden furniture, giving a thumbs up." -> "..., standing, giving a thumbs up."."""
        if not self.places:
            return sentence
        out, pos = [], 0
        for m in self.place_clause.finditer(sentence):
            if m.start() < pos:
                continue
            out.append(sentence[pos:m.start()])
            pos = m.end()
            if m.group("with"):                              # "... with colorful, decorative elements"
                while True:
                    more = _NEXT_PIECE_STARTS_NEW_CLAUSE.match(sentence, pos)
                    if not more:
                        break
                    pos = more.end()
        out.append(sentence[pos:])
        text = "".join(out)
        if text == sentence:
            return sentence
        text = re.sub(r"\s+,", ",", text)
        text = re.sub(r",(?:\s*,)+", ",", text)
        text = re.sub(r",\s*([.!?])", r"\1", text)
        text = re.sub(r"\s+(?:and|with|in|on|at|of|while)\s*([.!?]|$)", r"\1", text)
        text = re.sub(r"^\w+\s+(?:appears|seems|looks)\s+to\s+be\s*,\s*(?:and\s+)?", "", text)     # "She appears to be, and ..."
        text = re.sub(r"\s+(?:appears|seems|looks)\s+to\s+be\s*(?=[,.;!?]|$)", "", text)
        text = text[:1].upper() + text[1:]
        return re.sub(r"\s{2,}", " ", text).strip()

    def is_verdict(self, sentence: str) -> bool:
        """"The setting seems cozy." / "The scene is casual and domestic." / "The scene suggests ..." """
        if _VERDICT.match(sentence):
            return True
        m = _VERDICT_IS.match(sentence.strip())
        return bool(m and len(sentence.split()) <= 18 and self.mood.search(m.group("rest")))


def _clean_sentence(sentence: str, rules: _Rules, first: bool) -> str:
    """The sentence without its talk about lighting/mood; "" if nothing worth keeping is left."""
    if not first and (rules.is_verdict(sentence) or (rules.places and rules.place_sentence.match(sentence))):
        return ""
    if rules.places:
        shorter = rules.drop_places(sentence)
        if shorter != sentence:
            if not shorter or (len(shorter.rstrip(".!? ").split()) < 3 and not first):
                return ""
            sentence = shorter
    for pattern, new in rules.inline:
        sentence = pattern.sub(new, sentence)
    sentence = sentence.strip()
    if not sentence:
        return ""
    end = sentence[-1] if sentence[-1] in ".!?" else "."
    original = body = sentence.rstrip(".!? ")
    pat, alt = rules.pat, rules.alt
    body = _cut_tails(body, pat).rstrip(", ")
    match = pat.search(body)
    if match:
        if len(body[:match.start()].split()) <= 3:        # "The lighting is soft", "Overall mood: ..."
            return ""
        parts = re.split(r",\s+", body)
        kept = [parts[0]]
        for i in range(1, len(parts)):
            if not pat.search(parts[i]):
                kept.append(parts[i])
            elif (len(kept) > 1 and kept[-1] is parts[i - 1] and parts[i - 1].split()[-1].lower() in _DANGLING
                  and not re.match(_PREP + r"\b", parts[i], re.I)):
                kept.pop()                                # "with a soft, warm lighting": the "with a soft" goes too
        body = ", ".join(kept)
        if pat.search(body):                              # "... in a room with natural lighting from a window"
            body = re.sub(r"\s+" + _PREP + r"\s+(?:(?!" + _PREP + r"\b)\S+\s+){0,3}?(?:" + alt + r")\b"
                          r"(?:\s+(?:from|through|of)\s+[^,;]*)?$", "", body, count=1, flags=re.I)
        if pat.search(body) and not first:
            return ""
    if body != original and len(body.split()) < 3:        # what is left is a fragment: "The scene.", "A person."
        return ""
    return (body + end) if body.strip() else ""


def strip_impressions(text: str, words: list, soften: Optional[list] = None, places: Optional[list] = None) -> str:
    """Remove lighting / mood / atmosphere talk. `words`: clauses and sentences containing them go (avoid_words);
    `soften`: these words are cut out of a sentence and the rest stays (soften_words; None = the defaults).
    Never returns an empty text: if everything would go, the original stays."""
    soften = parse_words(DEFAULT_SOFTEN) if soften is None else soften
    places = [] if places is None else places
    if not text or (not words and not soften and not places):
        return text
    rules = _Rules(words, soften, places)
    sentences = [s for s in _SPLIT.split(text.strip()) if s.strip()]
    cleaned = [c for c in (_clean_sentence(s, rules, i == 0) for i, s in enumerate(sentences)) if c]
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


def name_swap(text: str, names: list, exact: bool = True) -> str:
    """"A woman in a white veil ..." -> "Monica in a white veil ...". The caller has checked that the photo
    has enough faces for the names, so the swap cannot put a name on a stranger. `exact`: the number of faces
    equals the number of names ("a man and a woman" is only swapped then)."""
    if not names:
        return text
    if len(names) == 1:
        if _MANY.search(text):          # one face was recognised, but the text describes several people: do not guess who
            return text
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
    if len(names) == 2 and not used and exact:
        def pair(m):
            if used or not (_plain_adjectives(m.group("a1")) and _plain_adjectives(m.group("a2"))):
                return m.group(0)
            used.append(1)
            return _join(names)

        out = _PAIR.sub(pair, out)
    return out


_LISTING = re.compile(r"^(?P<who>[^.!?]*?)\s+(?:are|is)\s+(?:positioned|present|pictured|arranged|shown|located|visible)\b", re.I)


def merge_listing(text: str, names: list, total: Optional[int]) -> str:
    """"Three individuals stand together. Ross, Joey and Chandler are positioned together, ..." -> the names go
    where "Three individuals" was and the listing sentence (mostly left/right guesses) is dropped."""
    if len(names) < 2 or total is None or total < len(names):
        return text
    sentences = [s for s in _SPLIT.split(text.strip()) if s.strip()]
    for idx, sentence in enumerate(sentences):
        m = _LISTING.match(sentence.strip())
        if not m:
            continue
        who = {w.strip().lower() for w in re.split(r",\s*(?:and\s+)?|\s+and\s+|\s*&\s*", m.group("who")) if w.strip()}
        if who != {n.lower() for n in names}:
            continue
        rest = sentences[:idx] + sentences[idx + 1:]
        merged = name_swap(" ".join(rest), names, exact=(total == len(names)))
        return merged if rest and merged != " ".join(rest) else text
    return text


def fix_pronouns(text: str, names: list, total: Optional[int]) -> str:
    """One recognised person alone in the photo: "They are wearing..." -> "Ross is wearing...", "beside them" -> "beside Ross"
    (the folder name says nothing about he/she, so the name is used; "their" is left alone, it reads fine)."""
    if len(names) != 1 or total != 1 or names_missing(text, names):
        return text
    if re.search(r"\b(?:people|others|crowd|group|everyone|persons|men|women)\b", text, re.I) or _MANY.search(text):
        return text
    n = names[0]
    text = re.sub(r"(?<![\w'])They(?:'re|\s+are)\b", n + " is", text)
    text = re.sub(r"(?<![\w'])They(?:'ve|\s+have)\b", n + " has", text)
    text = re.sub(r"(?<![\w'])They\s+were\b", n + " was", text)
    return re.sub(r"\b(?<!\w)them\b", n, text)


def fix_a_an(text: str) -> str:
    """"a indoor setting" -> "an indoor setting"."""
    def fix(m):
        word = m.group(2)
        low = word.lower()
        if low[0] in "aeio" and not low.startswith(("one", "once", "eu", "ew")):
            return m.group(1) + "n " + word
        return m.group(0)

    text = re.sub(r"(?<![\w'])(a)\s+([A-Za-z][\w-]*)", fix, text)
    return re.sub(r"(?:(?<=^)|(?<=[.!?]\s))(A)\s+([A-Za-z][\w-]*)", fix, text)


def fix_articles(text: str, names: list) -> str:
    """"A Monica in a veil" -> "Monica in a veil"."""
    for n in names:
        text = re.sub(r"\b(?i:an?|the|this|one)\s+(?=" + re.escape(n) + r"(?!\w))", "", text)
    return text


# ---------------------------------------------------------------------------
# the model used the background as if it were in the picture
# ---------------------------------------------------------------------------
_CLAIM_WORDS = {"couple", "couples", "dating", "boyfriend", "girlfriend", "husband", "wife", "married", "engaged",
                "love", "loves", "loved", "likes", "enjoys", "hates", "fan"}
_TEXT_CLAIM = re.compile(r"^(?:the\s+)?(?:visible\s+)?(?:text|writing|caption|captions|words)\s+(?:visible\s+)?"
                         r"(?:includes?|reads?|says?|states?|shows?)\b(?P<rest>.*)$", re.I)


def _tokens(text: str) -> list:
    return re.findall(r"[a-z0-9']+", text.lower())


_TEXT_INTRO = re.compile(r"^(?P<intro>(?:the\s+)?(?:visible\s+)?(?:text|writing|captions?|words)\s+(?:visible\s+)?"
                         r"(?:includes?|reads?|says?|states?|shows?))\s*:?\s*(?P<rest>.+?)(?P<end>[.!?]*)$", re.I)


def fix_text_claims(text: str) -> str:
    """"Visible text includes a pearl necklace." - the model used the phrase for things that are not writing.
    Kept only when the rest is quoted or in capitals (real sign text); otherwise it becomes "Also visible: ..."."""
    sentences = [s for s in _SPLIT.split(text.strip()) if s.strip()]
    out = []
    for sentence in sentences:
        m = _TEXT_INTRO.match(sentence.strip())
        if m:
            rest = m.group("rest")
            if not re.search(r"[\"“”'‘’]|\b[A-Z]{3,}\b", rest):
                sentence = "Also visible: " + rest.strip() + (m.group("end") or ".")
        out.append(sentence)
    return " ".join(out)


def drop_leaks(text: str, context: str) -> str:
    """Remove sentences that repeat the background text (context.md / notes) as if it were seen in the photo:
    "Visible text includes 'Chandler and Joey are couple'", "Joey loves food". A sentence goes when
      - it shares 4 words in a row with the background,
      - it uses a claim word that also stands in the background (couple, loves, likes, married ...), or
      - it says "visible text includes ..." followed by a statement (is/are/loves ...), which is no sign or caption.
    Never leaves nothing."""
    if not text or not context:
        return text
    ctx = _tokens(context)
    grams = {tuple(ctx[i:i + 4]) for i in range(len(ctx) - 3)}
    claims = _CLAIM_WORDS & set(ctx)
    keep = []
    sentences = [s for s in _SPLIT.split(text.strip()) if s.strip()]
    for sentence in sentences:
        toks = _tokens(sentence)
        leak = any(tuple(toks[i:i + 4]) in grams for i in range(len(toks) - 3))
        leak = leak or bool(claims & set(toks))
        m = _TEXT_CLAIM.match(sentence.strip())
        if m and len(m.group("rest").split()) >= 4 and re.search(r"\b(?:is|are|was|were|loves?|likes?)\b", m.group("rest"), re.I):
            leak = True
        if not leak:
            keep.append(sentence)
    return " ".join(keep) if keep and len(keep) < len(sentences) else text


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
           log: Optional[Callable[[str], None]] = None, total: Optional[int] = None,
           soften_words: Optional[list] = None, skip_places: Optional[list] = None, context: str = "") -> str:
    """`total` = number of faces found in the photo (None = not known: then no word is swapped in code)."""
    say = log or (lambda m: None)
    new = fix_text_claims(drop_leaks(text, context))
    if new != text:
        say("polish: dealt with background text or a misused visible-text sentence")
        text = new
    if names:
        new = drop_echo(text, names)
        if new != text:
            say("polish: removed a sentence that only repeated the names")
            text = new
        enough = total is not None and (total == 1 if len(names) == 1 else total >= len(names))
        if names_missing(text, names) and enough:
            new = name_swap(text, names, exact=(total == len(names)))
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
        if not names_missing(text, names):
            new = merge_listing(text, names, total)
            if new != text:
                say("polish: put the names where 'two/three people' was and dropped the listing sentence")
                text = new
        text = fix_articles(text, names)
        new = fix_pronouns(text, names, total)
        if new != text:
            say("polish: replaced 'they/them' by the name")
            text = new
    cleaned = strip_impressions(text, avoid_words, soften_words, skip_places)
    if cleaned != text:
        say("polish: removed talk about lighting/mood")
    return fix_a_an(cleaned)
