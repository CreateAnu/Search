"""Query parsing: detecting known events mentioned in free text.

Kept isolated from Flask/FastAPI so the matching heuristics can be unit
tested with plain strings and fake data, without a database, a GPU, or a
web server.

EventMatcher and DocNameMatcher used to call `store.get()` with no
`where`/`ids` (a full collection scan) to build their "known folders" /
"known files" lists, and did it on every single text/doc search — see
services/catalog.py's docstring for why that stopped being acceptable
once Chroma moved to a separate server. Both now read from a
`RecordCatalog` (a small, incrementally-updated local JSON index) instead,
falling back to a one-time scan of the store only if that dataset's
catalog hasn't been backfilled yet (see `_backfill_from_store` on each
class below) — so no dataset needs to be manually re-indexed for this fix
to take effect.
"""
from __future__ import annotations

import re
from difflib import get_close_matches
from typing import Optional, Tuple

from services.catalog import RecordCatalog
from services.vector_store import VectorStore

_YEAR_PATTERN = re.compile(r"\b(19|20)\d{2}\b")

# "from 2001 to 2009", "2001-2009", "between 2001 and 2009", "2001 through 2009" …
_YEAR_RANGE_PATTERN = re.compile(
    r"\b(?:from\s+|between\s+)?((?:19|20)\d{2})\s*(?:to|-|–|—|through|until|and)\s*((?:19|20)\d{2})\b",
    re.IGNORECASE,
)

# Words stripped out when checking whether anything semantically-meaningful
# is left over once an event/date-range has already been recognized in a
# query — e.g. "in founders day" -> "" (no residue) vs.
#      "in founders day shaking hands" -> "shaking hands" (residue).
_FILLER_WORDS = {
    "in", "at", "on", "of", "the", "a", "an", "from", "and", "with",
    "album", "albums", "photo", "photos", "picture", "pictures", "image", "images",
}


def extract_year(folder_name: str) -> str:
    match = _YEAR_PATTERN.search(folder_name)
    return match.group(0) if match else "unknown"


def extract_year_range(query: str) -> Tuple[str, Optional[Tuple[int, int]]]:
    """Detect an explicit two-sided date range anywhere in the query.

    Returns (query_with_the_range_phrase_removed, (start_year, end_year)),
    or (query, None) if no range is present. A single stray year on its own
    ("founders day 2005") is deliberately left alone here — that's handled
    by extract_year()/EventMatcher.match() as before; this only fires on an
    explicit "X to Y" style range.
    """
    match = _YEAR_RANGE_PATTERN.search(query)
    if not match:
        return query, None

    y1, y2 = int(match.group(1)), int(match.group(2))
    start, end = (y1, y2) if y1 <= y2 else (y2, y1)
    remainder = query[:match.start()] + " " + query[match.end():]
    remainder = re.sub(r"\s+", " ", remainder).strip()
    return remainder, (start, end)


def semantic_residue(text: str, consumed_phrases: list) -> str:
    """What's left of `text` once known phrases (matched folder names, event
    stems, ...) and common filler words are removed.

    Used to decide whether a folder/date-scoped query also carries a Nomic
    semantic-meaning component, e.g. "in founders day people shaking hands"
    has residue "people shaking hands" after "founders day" is consumed,
    while "in founders day" has none.
    """
    remaining = text
    for phrase in consumed_phrases:
        if phrase:
            remaining = re.sub(re.escape(phrase), " ", remaining, flags=re.IGNORECASE)
    words = [w for w in re.findall(r"[A-Za-z0-9']+", remaining) if w.lower() not in _FILLER_WORDS]
    return " ".join(words)


class EventMatcher:
    """Matches free-text queries against known event folder names.

    Two passes before the fuzzy fallback:
      1. Full folder name appears inside the query.
      2. The query appears as a >=2-word prefix of the folder name —
         catches abbreviated queries like "Founders Day" matching
         "Founders Day Celebration Year 2011".
    A fuzzy fallback (difflib) handles typos.
    """

    def __init__(self, image_store: VectorStore, image_catalog: RecordCatalog, fuzzy_cutoff: float = 0.62):
        self._store = image_store  # kept only for the one-time backfill below
        self._catalog = image_catalog
        self._fuzzy_cutoff = fuzzy_cutoff

    async def known_folders(self) -> list[str]:
        if not self._catalog.exists():
            await self._backfill_from_store()
        return self._catalog.known_folder_names()

    async def _backfill_from_store(self) -> None:
        """One-time recovery path for a dataset indexed before the catalog
        existed: scan the store exactly once (not on every request) and
        persist what's found, so every call after this one is a plain
        local file read instead of a network round-trip to Chroma."""
        if await self._store.count() == 0:
            return
        result = await self._store.get(include=["metadatas"])
        records = {}
        for file_id, metadata in zip(result["ids"], result["metadatas"]):
            folder_name = metadata.get("folder_name")
            if not folder_name:
                continue
            records[file_id] = {
                "filepath": metadata.get("filepath", ""),
                "filename": metadata.get("filename", file_id),
                "folder_name": folder_name,
                "year": metadata.get("year", "unknown"),
            }
        self._catalog.upsert_many(records)

    async def match(self, query: str) -> Optional[str]:
        folders = await self.known_folders()
        if not folders:
            return None

        q = query.lower()
        for folder in folders:
            folder_lower = folder.lower()
            if folder_lower in q:
                return folder
            if q in folder_lower and len(q.split()) >= 2:
                return folder

        lowered = [f.lower() for f in folders]
        fuzzy = get_close_matches(q, lowered, n=1, cutoff=self._fuzzy_cutoff)
        if fuzzy:
            return folders[lowered.index(fuzzy[0])]
        return None

    def stem(self, folder_name: str) -> str:
        """Folder name with any year token removed, so the same recurring
        event can be recognized across years, e.g. 'Founders Day 2005' and
        'Founders Day 2009' both stem to 'founders day'."""
        stripped = _YEAR_PATTERN.sub("", folder_name).lower()
        return re.sub(r"\s+", " ", stripped).strip(" -_")

    async def match_range(self, query_stem: str, year_range: Tuple[int, int]) -> list[str]:
        """All known folders whose event stem matches `query_stem` (substring
        or fuzzy, ignoring the year) AND whose own year falls inside
        `year_range` (inclusive) — e.g. "founders day" + (2001, 2009) picks
        up "Founders Day 2001" through "Founders Day 2009".

        An empty `query_stem` matches every folder in range regardless of
        event name — a pure date-range browse like "2001 to 2009".
        """
        folders = await self.known_folders()
        if not folders:
            return []

        start, end = year_range
        in_range = []
        for folder in folders:
            year_str = extract_year(folder)
            if year_str == "unknown":
                continue
            if start <= int(year_str) <= end:
                in_range.append(folder)

        stem_query = re.sub(r"\s+", " ", query_stem.lower()).strip()
        if not stem_query:
            return sorted(in_range)

        stems = {folder: self.stem(folder) for folder in in_range}

        matches = [folder for folder, stem in stems.items() if stem_query in stem or stem in stem_query]
        if matches:
            return sorted(matches)

        # fuzzy fallback for typos in the event-name part of a range query
        stem_values = list(stems.values())
        fuzzy = set(get_close_matches(stem_query, stem_values, n=len(stem_values), cutoff=self._fuzzy_cutoff))
        return sorted(folder for folder, stem in stems.items() if stem in fuzzy)


_DOC_EXTENSION_PATTERN = re.compile(
    r"\.(pdf|docx?|txt|md|rtf|pptx?|xlsx?|csv)$", re.IGNORECASE
)


def normalize_filename(text: str) -> str:
    """Normalize a filename (or a query meant to match one) so
    'Q3_Budget_Report_2020.pdf' and 'q3 budget report 2020' compare equal:
    strip a *known* document extension, turn separators into spaces,
    collapse whitespace, lowercase.

    Deliberately not `Path(text).stem` — that blindly cuts at the last '.'
    in the string, which mangles a query like "v1.2 report" into
    ".2 report". Only stripping a recognized extension suffix avoids that.
    """
    stripped = _DOC_EXTENSION_PATTERN.sub("", text.strip())
    spaced = re.sub(r"[_\-]+", " ", stripped)
    cleaned = re.sub(r"[^\w\s]", " ", spaced)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


class DocNameMatcher:
    """Matches free-text queries against known, indexed document filenames.

    Mirrors EventMatcher's two-pass containment + fuzzy-fallback shape
    (see class docstring above), but matches against document filenames
    instead of folder names. Unlike EventMatcher.match(), which returns a
    single folder name, this returns every matching file's representative
    metadata record — a filename search is naming a specific *file*, and
    more than one indexed file can plausibly share a normalized name.

    "Representative" means the same thing it does in
    DocLibraryService.get_folder_documents: the (chunk_id, metadata) pair
    with the lowest chunk_idx for that file_id, so a matched file always
    resolves to one card, not one card per chunk.
    """

    def __init__(self, doc_store: VectorStore, doc_catalog: RecordCatalog, fuzzy_cutoff: float = 0.62):
        self._store = doc_store  # kept only for the one-time backfill below
        self._catalog = doc_catalog
        self._fuzzy_cutoff = fuzzy_cutoff

    async def known_files(self) -> dict[str, Tuple[str, dict]]:
        """file_id -> (representative chunk_id, representative metadata)
        for every indexed file. DocIndexingService writes exactly one
        catalog record per file (keyed by file_id, holding its first
        chunk's id/metadata as the representative), so this is a direct
        read with no chunk-collapsing needed here."""
        if not self._catalog.exists():
            await self._backfill_from_store()
        return {
            file_id: (record.get("chunk_id", file_id), record)
            for file_id, record in self._catalog.load().items()
        }

    async def _backfill_from_store(self) -> None:
        """One-time recovery path for a dataset indexed before the catalog
        existed — see EventMatcher._backfill_from_store above, same idea,
        collapsing chunk-level records down to one representative
        (lowest chunk_idx) record per file_id."""
        if await self._store.count() == 0:
            return
        result = await self._store.get(include=["metadatas"])
        by_file: dict[str, dict] = {}
        for chunk_id, metadata in zip(result["ids"], result["metadatas"]):
            file_id = metadata.get("file_id", chunk_id)
            existing = by_file.get(file_id)
            if existing is None or metadata.get("chunk_idx", 0) < existing.get("chunk_idx", 0):
                by_file[file_id] = {**metadata, "chunk_id": chunk_id, "file_id": file_id}
        self._catalog.upsert_many(by_file)

    async def match(self, query: str) -> list[Tuple[str, dict]]:
        """Every indexed file whose filename literally matches `query`,
        returned as (representative_chunk_id, metadata) pairs. Containment
        matches (either direction) take priority; fuzzy (typo-tolerant)
        matching is only used as a fallback when no file contains/is
        contained by the query."""
        files = await self.known_files()
        if not files:
            return []

        q = normalize_filename(query)
        if not q:
            return []

        contained = []
        for chunk_id, metadata in files.values():
            name = normalize_filename(metadata.get("filename", ""))
            if not name:
                continue
            if name in q or (q in name and len(q.split()) >= 2):
                contained.append((chunk_id, metadata))
        if contained:
            return contained

        names = {file_id: normalize_filename(metadata.get("filename", ""))
                  for file_id, (_, metadata) in files.items()}
        name_values = list(names.values())
        fuzzy = set(get_close_matches(q, name_values, n=len(name_values), cutoff=self._fuzzy_cutoff))
        return [files[file_id] for file_id, name in names.items() if name in fuzzy]
