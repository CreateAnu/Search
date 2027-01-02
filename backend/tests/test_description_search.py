"""A word typed into a description must find its photo / document."""
import pytest

from services.description_search import description_contains, like_patterns, query_terms
from services.doc_search_service import DocSearchService
from services.image_search_service import ImageSearchService
from services.vector_store import VectorStore


def test_query_terms_drop_filler_and_duplicates():
    assert query_terms("The Ravi at the beach, ravi!") == ["ravi", "beach"]
    assert query_terms("photos of the") == []
    assert query_terms("") == []
    assert len(query_terms("one two three four five six seven eight")) == 6


def test_description_contains_needs_every_term_case_insensitively():
    assert description_contains("Ravi blowing out CANDLES", ["ravi", "candles"])
    assert not description_contains("Ravi blowing out candles", ["ravi", "cake"])
    assert not description_contains("", ["ravi"]) and not description_contains(None, ["ravi"])


def test_like_patterns_neutralise_wildcards():
    assert like_patterns(["50%_off"]) == ["%50\\%\\_off%"]


class FakeStore(VectorStore):
    """Just enough of a store: rows are (id, metadata); query ranks by a fixed order."""
    def __init__(self, rows, order):
        self.rows, self.order = rows, order

    async def count(self): return len(self.rows)

    async def get(self, ids=None, where=None, include=None):
        rows = [(i, m) for i, m in self.rows.items() if ids is None or i in ids]
        if where:
            (field, spec), = where.items()
            want = spec.get("$eq") if isinstance(spec, dict) else spec
            rows = [(i, m) for i, m in rows if m.get(field) == want]
        return {"ids": [i for i, _ in rows], "metadatas": [m for _, m in rows]}

    async def query(self, embeddings, n_results, where=None, include=None):
        ids = [i for i in self.order if i in self.rows][:n_results]
        if where:
            (field, spec), = where.items()
            want = spec.get("$eq") if isinstance(spec, dict) else spec
            ids = [i for i in ids if self.rows[i].get(field) == want]
        return {"ids": [ids], "distances": [[0.3 + 0.01 * k for k in range(len(ids))]],
                "metadatas": [[self.rows[i] for i in ids]]}

    async def add(self, *a, **k): ...
    async def upsert(self, *a, **k): ...
    async def update(self, *a, **k): ...
    async def delete(self, *a, **k): ...
    async def get_all_with_embeddings(self): ...


class Embedder:
    def embed_text(self, text): return [0.0, 1.0]


class NoEvents:
    async def match(self, q): return None
    async def match_range(self, q, r): return []
    def stem(self, f): return f


def _photo(name, folder="Trip", description=""):
    return {"filepath": f"/p/{name}", "filename": name, "folder_name": folder, "year": "2020",
            "description": description}


async def test_a_typed_word_brings_its_photo_first_even_when_meaning_ranks_it_last():
    rows = {f"f{i}": _photo(f"{i}.jpg") for i in range(5)}
    rows["f4"] = _photo("4.jpg", description="Ravi waving from the ferry")
    store = FakeStore(rows, order=["f0", "f1", "f2", "f3", "f4"])     # meaning puts f4 last
    svc = ImageSearchService(store, Embedder(), None, NoEvents(), 100, "ds")
    result = await svc.search_by_text("ravi", 3, 0.5)                 # n=3: f4 isn't even in the top 3
    assert result.hits[0].id == "f4" and result.hits[0].match is True and result.hits[0].distance == 0.0
    assert [h.id for h in result.hits[1:]] == ["f0", "f1", "f2"]


async def test_two_words_must_both_be_in_the_description():
    rows = {"a": _photo("a.jpg", description="red car"), "b": _photo("b.jpg", description="blue car"),
            "c": _photo("c.jpg")}
    svc = ImageSearchService(FakeStore(rows, ["c", "b", "a"]), Embedder(), None, NoEvents(), 100, "ds")
    result = await svc.search_by_text("red car", 1, 0.5)
    assert result.hits[0].id == "a" and "b" not in [h.id for h in result.hits[:1]]


async def test_query_with_no_searchable_word_changes_nothing():
    rows = {"a": _photo("a.jpg", description="the photo"), "b": _photo("b.jpg")}
    svc = ImageSearchService(FakeStore(rows, ["b", "a"]), Embedder(), None, NoEvents(), 100, "ds")
    result = await svc.search_by_text("the photos", 5, 0.5)
    assert [h.id for h in result.hits] == ["b", "a"]


def _chunks(file_id, folder, description="", n=2):
    out = {}
    for i in range(n):
        meta = {"file_id": file_id, "filename": file_id.split("/")[-1], "filepath": file_id,
                "folder_name": folder, "chunk_idx": i, "chunk_total": n, "chunk_text": f"text {i}"}
        if description:
            meta["description"] = description
        out[f"{file_id}::{i:04d}"] = meta
    return out


class NoNames:
    async def match(self, q): return []


async def test_a_typed_word_brings_its_document_first_once_per_file():
    rows = {}
    rows.update(_chunks("Bills/a.pdf", "Bills"))
    rows.update(_chunks("Bills/b.pdf", "Bills"))
    rows.update(_chunks("Tax/gas-bill.pdf", "Tax", description="Kumar family gas connection"))
    store = FakeStore(rows, order=list(rows))
    svc = DocSearchService(store, Embedder(), 100, 0.5, "ds", name_matcher=NoNames())
    hits = await svc.search("kumar", 2, None)
    assert hits[0].file_id == "Tax/gas-bill.pdf" and hits[0].chunk_idx == 0 and hits[0].distance == 0.0
    assert sum(1 for h in hits if h.file_id == "Tax/gas-bill.pdf") == 1
    scoped = await svc.search("kumar", 2, "Bills")
    assert all(h.file_id != "Tax/gas-bill.pdf" for h in scoped)
