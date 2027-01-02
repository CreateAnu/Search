"""Exact-word matching on descriptions.

Search ranks by meaning (a text embedding of the query against each photo's /
document's stored vector, into which the description is blended). That is the
right tool for "people laughing at a picnic", but a word someone typed into a
description — a name, a nickname, a place — is a poor fit: a single rare word
embeds to something vague and the item can land far down the list, or outside
the results entirely. So the words of a query are also looked up in the
descriptions directly, and whatever contains all of them is put first.
"""
from __future__ import annotations

import re
from typing import Optional

# Words that carry no meaning on their own; a query of only these matches nothing here.
_STOP = frozenset(
    "a an and are as at be by for from has have i in is it its me my of on or our that the their "
    "this to was we were with you your photo photos picture pictures image images pic pics "
    "doc docs document documents file files".split()
)
_MAX_TERMS = 6


def query_terms(query: str) -> list:
    """The searchable words of a query: lower-cased, de-duplicated, without
    filler words, at most six. [] when nothing is left."""
    seen, terms = set(), []
    for word in re.findall(r"[\w']+", (query or "").lower()):
        word = word.strip("'")
        if len(word) < 2 or word in _STOP or word in seen:
            continue
        seen.add(word)
        terms.append(word)
    return terms[:_MAX_TERMS]


def description_contains(description: Optional[str], terms: list) -> bool:
    """True when every term appears in the description (case-insensitive)."""
    if not description or not terms:
        return False
    text = description.lower()
    return all(term in text for term in terms)


def like_patterns(terms: list) -> list:
    """SQL LIKE patterns for substring matching, with LIKE's own wildcards
    in the terms neutralised."""
    def escape(term: str) -> str:
        return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return [f"%{escape(t)}%" for t in terms]


async def find_by_description(store, query: str, limit: int = 100) -> dict:
    """{"ids": [...], "metadatas": [...]} of the store's rows whose description
    contains every word of `query`. Empty when the query has no searchable
    word or the store can't do it."""
    terms = query_terms(query)
    matcher = getattr(store, "match_descriptions", None)
    if not terms or matcher is None:
        return {"ids": [], "metadatas": []}
    return await matcher(terms, limit)
