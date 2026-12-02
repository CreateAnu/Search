"""Regression test for CHANGES.md's event-loop-blocking fix — the one it
calls out as "the important one". Before the fix, ImageSearchService and
DocSearchService called their (CPU-bound) embedding provider directly
inside `async def`, with no `run_in_threadpool` — so one slow embedding
call stalled the entire server for every other concurrent request, not
just the caller that triggered it.

This can't be proven by asserting "run_in_threadpool was called" alone —
a mock would happily record that call whether or not it actually matters.
Instead this proves the *behavior* the fix is supposed to guarantee:
two concurrent search_by_text() calls, each backed by a slow (blocking)
embed_text(), complete in roughly the time of ONE call, not the sum of
both — which is only possible if the blocking call is actually off the
event loop, not just wrapped in something that looks like it is.
"""
from __future__ import annotations

import time

import pytest

from services.image_search_service import ImageSearchService


class _SlowBlockingTextEmbedder:
    """A stand-in for the real (torch/Nomic) embedder: embed_text() is a
    plain synchronous function that blocks for a fixed duration — the
    same shape a real CPU-bound embedding call has from asyncio's point
    of view. If ImageSearchService calls this directly instead of via
    run_in_threadpool, it blocks the whole event loop for that duration;
    if it's correctly offloaded, two concurrent calls run in parallel
    threads and don't serialize."""

    def __init__(self, delay_seconds: float):
        self._delay = delay_seconds

    def embed_text(self, query: str):
        time.sleep(self._delay)
        return [0.1, 0.2, 0.3]


class _EmptyResultStore:
    async def count(self):
        return 1  # non-empty, so search_by_text doesn't short-circuit

    async def query(self, embeddings, n_results, where=None, include=None):
        # Nested one-list-per-query-embedding shape, matching the real
        # vector store's result format (see hit_helpers.py's
        # results["ids"][0] indexing) — a single query embedding in means
        # one inner list back, empty since nothing is indexed here.
        return {"ids": [[]], "metadatas": [[]], "distances": [[]]}


class _NoOpEventMatcher:
    async def match(self, remainder: str):
        return None  # forces the plain-semantic path (line 77's run_in_threadpool)

    async def match_range(self, remainder: str, year_range):
        return []

    def stem(self, folder: str) -> str:
        return folder


@pytest.mark.asyncio
async def test_concurrent_text_searches_do_not_serialize_on_embedding():
    delay = 0.25
    service = ImageSearchService(
        image_store=_EmptyResultStore(),
        text_embedder=_SlowBlockingTextEmbedder(delay),
        image_embedder=None,  # not used by search_by_text
        event_matcher=_NoOpEventMatcher(),
        max_n_results=50,
        dataset_id="test-dataset",
    )

    import asyncio

    start = time.monotonic()
    await asyncio.gather(
        service.search_by_text("first query", n=10, threshold=0.5),
        service.search_by_text("second query", n=10, threshold=0.5),
        service.search_by_text("third query", n=10, threshold=0.5),
    )
    elapsed = time.monotonic() - start

    # Serialized (the pre-fix bug): ~3 * delay (0.75s+). Correctly
    # offloaded to threadpool: ~1 * delay (0.25s) since all three sleep
    # concurrently in worker threads. Generous margin for CI jitter —
    # this only needs to catch "did it serialize", not measure precisely.
    assert elapsed < delay * 2, (
        f"three concurrent searches took {elapsed:.2f}s with a {delay}s embed "
        f"delay each — expected ~{delay:.2f}s if offloaded to a threadpool, "
        f"got something close to {delay * 3:.2f}s (serialized on the event loop)"
    )
