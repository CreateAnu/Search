"""Drops weak matches from a ranked search result.

Until now search returned everything the vector store found, best first, so
a query with three real matches still came back with a hundred unrelated
photos behind them. Cosine distances for one query sit on a scale of their
own (text-to-photo distances are high even for good matches), so a single
fixed number would be wrong for half the queries. The cutoff therefore has
two parts:

  band          keep a result only if it is within `band` of the best one
                for THIS query. Three good matches at 0.70-0.72 keep the
                ones up to ~0.78 and drop the 0.90s.
  max_distance  an absolute ceiling, so a query with no real match at all
                (best result 0.93) doesn't get its "best of a bad lot"
                shown as if it were a match.

Exact matches (a typed description or a file name, distance 0.0) are never
dropped and don't count as "the best one" - otherwise one exact hit would
pull the band down to 0 and remove every meaning-based result with it.

A value of 0 (or less) turns that part off; both off = no filtering.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Sequence, TypeVar

_log = logging.getLogger(__name__)
_Hit = TypeVar("_Hit")  # anything with a `.distance` field


@dataclass(frozen=True)
class RelevanceCutoff:
    band: float = 0.0
    max_distance: float = 0.0

    @property
    def active(self) -> bool:
        return self.band > 0 or self.max_distance > 0


def apply_cutoff(hits: Sequence[_Hit], cutoff: Optional[RelevanceCutoff], label: str = "") -> list:
    """`hits` must be ranked best-first (they are, everywhere in search)."""
    hits = list(hits)
    if cutoff is None or not cutoff.active or not hits:
        return hits
    semantic = [h for h in hits if h.distance > 0.0]
    if not semantic:
        return hits                                   # only exact matches: all stay
    best = min(h.distance for h in semantic)
    limit = float("inf")
    if cutoff.band > 0:
        limit = best + cutoff.band
    if cutoff.max_distance > 0:
        limit = min(limit, cutoff.max_distance)
    kept = [h for h in hits if h.distance <= 0.0 or h.distance <= limit]
    _log.info(
        "search cutoff [%s]: best=%.3f limit=%.3f kept=%d of %d",
        label or "-", best, limit, len(kept), len(hits),
    )
    return kept
