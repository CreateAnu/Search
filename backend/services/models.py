"""Immutable result types.

Frozen dataclasses ensure that once a service builds a result, nothing
downstream (including route handlers) can accidentally mutate it before it
is serialized and sent to the client.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional


@dataclass(frozen=True)
class ImageHit:
    dataset_id: str
    id: str
    filepath: str
    filename: str
    drive_url: str
    modality: str
    year: str
    folder_name: str
    event: str
    similarity: float
    distance: float
    match: bool
    # Short free-text description (typed by the person or written by the
    # auto-description feature) — "" when there isn't one. Last and
    # defaulted so every existing ImageHit(...) call keeps working.
    description: str = ""
    # Saved clockwise turn for display: 0, 90, 180 or 270. The file itself is
    # never changed — see services/photo_rotation.py.
    rotation: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DocHit:
    dataset_id: str
    id: str
    file_id: str
    filename: str
    filepath: str
    folder_name: str
    year: str
    doc_type: str
    chunk_idx: int
    chunk_total: int
    chunk_text: str
    similarity: float
    distance: float
    match: bool
    # "photo" when this document was produced by DocumentPhotoRouter.convert()
    # (see DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md) — "" for a document
    # uploaded/imported directly (a PDF/DOCX/etc. that was never a photo).
    # The frontend uses this to decide whether a "Move to Photos" action
    # makes sense for a given card; the backend's own
    # DocumentPhotoRouter.revert_to_photo is the real source of truth and
    # re-derives this from doc_catalog itself rather than trusting
    # whatever the client sends back.
    source_type: str = ""
    # See ImageHit.description.
    description: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class IndexStats:
    folder: str
    added: int
    skipped: int
    failed: int
    # Only ever nonzero for IndexingService.index_folder (images) — a
    # candidate image classified as a photo-of-a-document (services/
    # document_photo_router.py, when config.doc_photo_classification_enabled)
    # and indexed into Documents instead. Defaults to 0 so
    # DocIndexingService's own IndexStats(...) calls (which never pass
    # this) keep constructing the same way they always have — see
    # DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 4.
    routed_to_documents: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class UploadedImage:
    """One browser-uploaded photo already sitting in Google Drive, on its
    way into IndexingService.index_uploaded_batch (services/indexing_service.py).
    Unlike `index_folder`'s Path-based candidates, there's no local file
    behind this — `content` is only used to compute the embedding and is
    discarded after, never written to disk."""

    filename: str
    content: bytes
    content_type: str
    drive_file_id: str
    drive_web_view_link: str


@dataclass(frozen=True)
class AlbumSummary:
    """One (dataset_id, folder_name) grouping, browsable as an 'album'.

    dataset_id is part of the album's identity, not just metadata: the same
    folder_name can exist in two different datasets (e.g. two people's
    archives both have a "Diwali 2015" folder), and those are two distinct
    albums, not one merged album. The frontend needs dataset_id to know
    which dataset to target when fetching this album's photos.
    """

    dataset_id: str
    folder_name: str
    year: str
    count: int
    cover_filepath: str
    cover_filename: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DocFolderSummary:
    """One (dataset_id, folder_name) grouping of indexed documents,
    browsable as a document-library 'folder'. Mirrors AlbumSummary."""

    dataset_id: str
    folder_name: str
    year: str
    count: int
    doc_types: tuple

    def to_dict(self) -> dict:
        return {
            "dataset_id": self.dataset_id,
            "folder_name": self.folder_name,
            "year": self.year,
            "count": self.count,
            "doc_types": list(self.doc_types),
        }


@dataclass(frozen=True)
class TextSearchResult:
    query: str
    matched_folder: Optional[str]           # single-folder case, kept for back-compat
    matched_folders: tuple                  # every folder in scope (1 for a normal event match, N for a date-range)
    matched_year_range: Optional[tuple]     # (start_year, end_year) when an explicit range was parsed out of the query
    hits: tuple

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "matched_folder": self.matched_folder,
            "matched_folders": list(self.matched_folders),
            "matched_year_range": list(self.matched_year_range) if self.matched_year_range else None,
            "hits": [hit.to_dict() for hit in self.hits],
        }
