"""Search hides weak matches: within a band of the best result, under a ceiling."""
from dataclasses import dataclass

from services.doc_search_service import DocSearchService
from services.image_search_service import ImageSearchService
from services.relevance import RelevanceCutoff, apply_cutoff
from services.vector_store import VectorStore


@dataclass
class H:
    distance: float


def ds(*values):
    return [H(v) for v in values]


def kept(hits):
    return [h.distance for h in hits]


def test_band_keeps_only_results_close_to_the_best():
    hits = ds(0.70, 0.72, 0.75, 0.90, 0.95)
    assert kept(apply_cutoff(hits, RelevanceCutoff(band=0.08))) == [0.70, 0.72, 0.75]


def test_ceiling_drops_everything_when_even_the_best_is_weak():
    hits = ds(0.96, 0.97, 0.99)
    assert apply_cutoff(hits, RelevanceCutoff(band=0.08, max_distance=0.95)) == []


def test_ceiling_and_band_combine_to_the_stricter_one():
    hits = ds(0.50, 0.55, 0.60, 0.70)
    assert kept(apply_cutoff(hits, RelevanceCutoff(band=0.30, max_distance=0.58))) == [0.50, 0.55]


def test_exact_matches_stay_and_do_not_squash_the_band():
    hits = ds(0.0, 0.70, 0.74, 0.90)
    assert kept(apply_cutoff(hits, RelevanceCutoff(band=0.08))) == [0.0, 0.70, 0.74]


def test_only_exact_matches_all_stay():
    hits = ds(0.0, 0.0)
    assert len(apply_cutoff(hits, RelevanceCutoff(band=0.01, max_distance=0.1))) == 2


def test_exact_match_does_not_rescue_a_hopeless_semantic_list():
    hits = ds(0.0, 0.97, 0.98)
    assert kept(apply_cutoff(hits, RelevanceCutoff(band=0.08, max_distance=0.95))) == [0.0]


def test_exact_only_returns_just_the_exact_matches():
    hits = ds(0.0, 0.0, 0.70, 0.72)
    assert kept(apply_cutoff(hits, RelevanceCutoff(0.08, 0.95, exact_only=True))) == [0.0, 0.0]


def test_zero_switches_it_off():
    hits = ds(0.1, 0.9, 1.4)
    assert kept(apply_cutoff(hits, RelevanceCutoff(0.0, 0.0))) == [0.1, 0.9, 1.4]
    assert kept(apply_cutoff(hits, None)) == [0.1, 0.9, 1.4]
    assert apply_cutoff([], RelevanceCutoff(0.08, 0.9)) == []


class Store(VectorStore):
    def __init__(self, rows, distances):
        self.rows, self.distances = rows, distances

    async def count(self): return len(self.rows)

    async def get(self, ids=None, where=None, include=None):
        rows = [(i, m) for i, m in self.rows.items() if ids is None or i in ids]
        if where:
            (field, spec), = where.items()
            want = spec.get("$eq") if isinstance(spec, dict) else spec
            rows = [(i, m) for i, m in rows if m.get(field) == want]
        return {"ids": [i for i, _ in rows], "metadatas": [m for _, m in rows]}

    async def query(self, embeddings, n_results, where=None, include=None):
        ids = [i for i in self.rows if i in self.distances][:n_results]
        if where:
            (field, spec), = where.items()
            want = spec.get("$eq") if isinstance(spec, dict) else spec
            ids = [i for i in ids if self.rows[i].get(field) == want]
        ids.sort(key=lambda i: self.distances[i])
        return {"ids": [ids], "distances": [[self.distances[i] for i in ids]],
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


class AlbumEvents(NoEvents):
    async def match(self, q): return "Trip" if "trip" in q else None


class NoNames:
    async def match(self, q): return []


def _photo(name, folder="Trip", description=""):
    return {"filepath": f"/p/{name}", "filename": name, "folder_name": folder, "year": "2020",
            "description": description}


def _photos():
    rows = {f"f{i}": _photo(f"{i}.jpg") for i in range(6)}
    dist = {"f0": 0.70, "f1": 0.72, "f2": 0.74, "f3": 0.88, "f4": 0.91, "f5": 0.99}
    return rows, dist


async def test_photo_search_returns_only_the_decent_matches():
    rows, dist = _photos()
    svc = ImageSearchService(Store(rows, dist), Embedder(), None, NoEvents(), 100, "ds",
                             cutoff=RelevanceCutoff(0.08, 0.95))
    result = await svc.search_by_text("sunset", 100, 0.9)
    assert [h.id for h in result.hits] == ["f0", "f1", "f2"]


async def test_photo_search_without_a_cutoff_is_unchanged():
    rows, dist = _photos()
    svc = ImageSearchService(Store(rows, dist), Embedder(), None, NoEvents(), 100, "ds")
    assert len((await svc.search_by_text("sunset", 100, 0.9)).hits) == 6


async def test_a_typed_description_word_still_shows_when_meaning_ranks_it_last():
    rows, dist = _photos()
    rows["f5"] = _photo("5.jpg", description="Ravi waving from the ferry")
    svc = ImageSearchService(Store(rows, dist), Embedder(), None, NoEvents(), 100, "ds",
                             cutoff=RelevanceCutoff(0.08, 0.95))
    result = await svc.search_by_text("ravi", 100, 0.9)
    assert result.hits[0].id == "f5"
    assert [h.id for h in result.hits] == ["f5", "f0", "f1", "f2"]


async def test_a_typed_word_gives_only_its_photo_when_exact_only_is_on():
    rows, dist = _photos()
    rows["f5"] = _photo("5.jpg", description="Ravi waving from the ferry")
    svc = ImageSearchService(Store(rows, dist), Embedder(), None, NoEvents(), 100, "ds",
                             cutoff=RelevanceCutoff(0.08, 0.95, exact_only=True))
    assert [h.id for h in (await svc.search_by_text("ravi", 100, 0.9)).hits] == ["f5"]
    # a word no description contains still gets the normal meaning-based results
    assert [h.id for h in (await svc.search_by_text("sunset", 100, 0.9)).hits] == ["f0", "f1", "f2"]


async def test_a_typed_word_gives_only_its_document_when_exact_only_is_on():
    rows, dist = _doc_rows()
    rows["F/a.pdf::0000"]["description"] = "Kumar family gas connection"
    svc = DocSearchService(Store(rows, dist), Embedder(), 100, 0.5, "ds",
                           name_matcher=NoNames(), cutoff=RelevanceCutoff(0.10, 0.70, True))
    assert [h.file_id for h in await svc.search("kumar", 60, None)] == ["F/a.pdf"]


async def test_asking_for_an_album_by_name_shows_the_whole_album():
    rows, dist = _photos()
    svc = ImageSearchService(Store(rows, dist), Embedder(), None, AlbumEvents(), 100, "ds",
                             cutoff=RelevanceCutoff(0.08, 0.95))
    result = await svc.search_by_text("trip", 100, 0.9)
    assert len(result.hits) == 6


def _doc_rows():
    rows, dist = {}, {}
    for name, d in [("a", 0.40), ("b", 0.45), ("c", 0.62), ("d", 0.80)]:
        cid = f"F/{name}.pdf::0000"
        rows[cid] = {"file_id": f"F/{name}.pdf", "filename": f"{name}.pdf", "filepath": name,
                     "folder_name": "F", "chunk_idx": 0, "chunk_total": 1, "chunk_text": "x"}
        dist[cid] = d
    return rows, dist


async def test_document_search_returns_only_the_decent_matches():
    rows, dist = _doc_rows()
    svc = DocSearchService(Store(rows, dist), Embedder(), 100, 0.5, "ds",
                           name_matcher=NoNames(), cutoff=RelevanceCutoff(0.10, 0.70))
    hits = await svc.search("gas bill", 60, None)
    assert [h.file_id for h in hits] == ["F/a.pdf", "F/b.pdf"]


async def test_document_search_ceiling_hides_everything_for_an_unrelated_query():
    rows, dist = _doc_rows()
    dist = {k: v + 0.35 for k, v in dist.items()}
    svc = DocSearchService(Store(rows, dist), Embedder(), 100, 0.5, "ds",
                           name_matcher=NoNames(), cutoff=RelevanceCutoff(0.10, 0.70))
    assert await svc.search("zzz", 60, None) == []
