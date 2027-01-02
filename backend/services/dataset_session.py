"""Per-dataset service bundle cache used by the running FastAPI server.

Loading the embedding provider (Nomic text + vision models) is the
expensive part of startup, so exactly one shared instance is created and
reused across every dataset. Only the lightweight, dataset-specific
pieces (vector stores, matchers) are built per dataset, and are cached
after first use — so switching back to a previously used dataset is
instant and never re-embeds anything.

"Active" is now a *set* of datasets, not a single one: Text/Image/Doc
search and Album browsing can all run against every active dataset at
once (each fans out and merges/re-ranks — see
controllers/search_controller.py and album_controller.py).
`active_dataset_id` (singular) is kept as a backward-compatible view
returning the first active dataset, since a handful of operations —
indexing a folder — are inherently single-dataset (folder structure is
per-dataset) and default to it when the caller doesn't name a target
explicitly.

Merge selection is intentionally a *separate* concept from the active
set — merging reuses whichever dataset ids are passed to `merge()`
directly, never `self._active_dataset_ids` — so checking a dataset
"active" for browsing never implicitly enrolls it in a merge.

Every method that touches Chroma (directly, or via a service that does)
is a coroutine — this bundle is built from the async `DatasetRegistry`
(services/dataset_registry.py), which talks to the Chroma server via
`AsyncHttpClient`. See services/sync_dataset_registry.py for the
synchronous twin used by the CLI pipeline scripts.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from services.album_service import AlbumService
from services.catalog import RecordCatalog
from services.dataset_registry import DatasetInfo, DatasetRegistry, MergeStats
from services.doc_indexing_service import DocIndexingService
from services.doc_library_service import DocLibraryService
from services.doc_search_service import DocSearchService
from services.document_photo_router import DocumentPhotoRouter
from services.drive_storage import DriveStorage
from services.embedding_providers import ImageEmbeddingProvider, TextEmbeddingProvider
from services.image_search_service import ImageSearchService
from services.indexing_service import IndexingService
from services.ocr_provider import OcrProvider
from services.relevance import RelevanceCutoff
from services.text_matching import DocNameMatcher, EventMatcher
from services.vector_store import VectorStore


@dataclass
class DatasetServiceBundle:
    dataset_id: str
    indexing_service: IndexingService
    image_search_service: ImageSearchService
    doc_search_service: DocSearchService
    doc_indexing_service: DocIndexingService
    doc_library_service: DocLibraryService
    album_service: AlbumService
    image_store: VectorStore
    doc_store: VectorStore
    # Exposed alongside the higher-level services above (which already
    # each hold their own private reference) for callers that need to
    # touch a catalog record directly rather than running a full
    # index_folder/search call — e.g. scripts/reclassify_photo_library.py
    # walks image_catalog directly rather than through IndexingService.
    image_catalog: RecordCatalog
    doc_catalog: RecordCatalog
    # Built for every dataset regardless of
    # config.doc_photo_classification_enabled (only get_or_build's
    # IndexingService construction above checks that flag) — used
    # directly by controllers/admin_controller.py's
    # reclassify_photo_to_document / reclassify_document_to_photo
    # (the manual per-item admin action), which need both directions
    # available regardless of whether auto-classification at ingest is on.
    document_photo_router: DocumentPhotoRouter

    async def status(self) -> dict:
        return {
            "dataset_id": self.dataset_id,
            "count": await self.image_store.count(),
            "doc_count": await self.doc_store.count(),
        }


class DatasetSessionManager:
    def __init__(
        self,
        registry: DatasetRegistry,
        embedding_provider: "ImageEmbeddingProvider | TextEmbeddingProvider",
        max_n_results: int,
        default_doc_threshold: float,
        default_dataset_id: str,
        default_image_threshold: float = 0.75,
        doc_chunk_size: int = 1200,
        doc_chunk_overlap: int = 200,
        ingest_batch_size: int = 64,
        ocr_provider: "OcrProvider | None" = None,
        ocr_min_chars_per_page: int = 20,
        drive_storage: "DriveStorage | None" = None,
        doc_photo_classification_enabled: bool = False,
        doc_photo_min_words: int = 12,
        doc_photo_min_confidence: float = 60.0,
        image_cutoff: "RelevanceCutoff | None" = None,
        doc_cutoff: "RelevanceCutoff | None" = None,
    ):
        self._image_cutoff = image_cutoff
        self._doc_cutoff = doc_cutoff
        self._registry = registry
        self._embedder = embedding_provider
        self._max_n_results = max_n_results
        self._default_doc_threshold = default_doc_threshold
        self._default_image_threshold = default_image_threshold
        self._doc_chunk_size = doc_chunk_size
        self._doc_chunk_overlap = doc_chunk_overlap
        self._ingest_batch_size = ingest_batch_size
        # Shared across every dataset's DocIndexingService, same "build
        # once, reuse everywhere" treatment as self._embedder — None
        # when OCR isn't configured (see ocr_provider.create_ocr_provider).
        self._ocr_provider = ocr_provider
        self._ocr_min_chars_per_page = ocr_min_chars_per_page
        # The single, module-level app.state.drive_storage (see app.py's
        # lifespan and dependencies.get_drive_storage) — None when Drive
        # isn't configured. Threaded down to each dataset's
        # DocumentPhotoRouter below so it can re-fetch a Drive-backed
        # original photo's bytes for revert_to_photo — see
        # services/document_photo_router.py's load_photo_bytes. Since
        # Issue 6 (DRIVE_LABELS_SELECTION_PLAN.md), convert() itself
        # never writes anything to Drive (or local disk) at all.
        self._drive_storage = drive_storage
        # See DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md and config.py's
        # doc_photo_classification_enabled field comment for why this is
        # off by default. Only affects whether get_or_build below hands
        # each dataset's IndexingService a DocumentPhotoRouter at all —
        # the reclassify endpoints (controllers/admin_controller.py) use
        # a dataset's DocumentPhotoRouter directly regardless of this
        # flag, same as they always could hit POST /index-doc-folder by
        # hand regardless of whether OCR is configured.
        self._doc_photo_classification_enabled = doc_photo_classification_enabled
        self._doc_photo_min_words = doc_photo_min_words
        self._doc_photo_min_confidence = doc_photo_min_confidence
        self._cache: Dict[str, DatasetServiceBundle] = {}
        self._active_dataset_ids: List[str] = [default_dataset_id]

    @property
    def default_image_threshold(self) -> float:
        return self._default_image_threshold

    @property
    def embedder(self) -> "ImageEmbeddingProvider | TextEmbeddingProvider":
        """The shared embedding provider — same object every dataset's
        IndexingService/ImageSearchService/DocSearchService already use.
        Exposed publicly so callers outside a dataset bundle (e.g.
        admin_controller.calibrate_threshold, which needs embed_text()
        but works from an image_store rather than a full ImageSearchService)
        don't have to reach into a private `_embedder`."""
        return self._embedder

    @property
    def default_doc_threshold(self) -> float:
        return self._default_doc_threshold

    @property
    def active_dataset_id(self) -> str:
        """Back-compat single-dataset view — the first active dataset.
        Used by operations that are inherently single-target (indexing)
        when no explicit dataset_id is given."""
        return self._active_dataset_ids[0]

    @property
    def active_dataset_ids(self) -> List[str]:
        """Every currently active dataset, in the order they were set."""
        return list(self._active_dataset_ids)

    async def set_active_dataset(self, dataset_id: str) -> DatasetServiceBundle:
        """Back-compat single-dataset activation — replaces the whole active
        set with just this one dataset."""
        bundles = await self.set_active_datasets([dataset_id])
        return bundles[0]

    async def set_active_datasets(self, dataset_ids: List[str]) -> List[DatasetServiceBundle]:
        """Replace the active set with `dataset_ids` (order preserved,
        duplicates dropped). Returns the built/cached bundle for each,
        same order."""
        deduped: List[str] = []
        for dataset_id in dataset_ids:
            dataset_id = (dataset_id or "").strip()
            if dataset_id and dataset_id not in deduped:
                deduped.append(dataset_id)
        if not deduped:
            raise ValueError("set_active_datasets requires at least one dataset_id")

        bundles = [await self.get_or_build(dataset_id) for dataset_id in deduped]
        self._active_dataset_ids = deduped
        return bundles

    async def get_active_bundles(self) -> List[DatasetServiceBundle]:
        """The service bundle for every currently active dataset."""
        return [await self.get_or_build(dataset_id) for dataset_id in self._active_dataset_ids]

    def resolve_dataset_ids(self, requested: Optional[List[str]]) -> List[str]:
        """Order-preserving, deduplicated `requested` ids if any were given
        (explicit request scope always wins), otherwise every active
        dataset. Shared by every fan-out controller (search, albums, status,
        folders) so "no explicit scope -> use what's active" is defined in
        exactly one place."""
        if requested:
            deduped: List[str] = []
            for dataset_id in requested:
                dataset_id = (dataset_id or "").strip()
                if dataset_id and dataset_id not in deduped:
                    deduped.append(dataset_id)
            if deduped:
                return deduped
        return list(self._active_dataset_ids)

    async def get_or_build(self, dataset_id: str) -> DatasetServiceBundle:
        cached = self._cache.get(dataset_id)
        if cached is not None:
            return cached

        context = self._registry.get_context(dataset_id)
        image_store = await self._registry.open_image_store(context)
        doc_store = await self._registry.open_doc_store(context)

        image_catalog = RecordCatalog(context.image_catalog_file)
        doc_catalog = RecordCatalog(context.doc_catalog_file)
        event_matcher = EventMatcher(image_store, image_catalog)
        doc_name_matcher = DocNameMatcher(doc_store, doc_catalog)

        # See DatasetServiceBundle.document_photo_router's own comment —
        # built unconditionally; only whether IndexingService actually
        # gets handed a reference to it (just below) depends on
        # self._doc_photo_classification_enabled. image_store/
        # image_catalog/image_embedder are always supplied too (self._embedder
        # implements ImageEmbeddingProvider as well as TextEmbeddingProvider
        # — see embedding_providers.py) so revert_to_photo (the document
        # -> photo direction, used by controllers/admin_controller.py's
        # reclassify_document_to_photo) is always available on this
        # instance, regardless of whether auto-classification at ingest
        # is turned on.
        document_photo_router = DocumentPhotoRouter(
            dataset_id=dataset_id,
            doc_store=doc_store,
            doc_catalog=doc_catalog,
            text_embedder=self._embedder,
            chunk_size=self._doc_chunk_size,
            chunk_overlap=self._doc_chunk_overlap,
            min_words=self._doc_photo_min_words,
            min_confidence=self._doc_photo_min_confidence,
            drive_storage=self._drive_storage,
            image_store=image_store,
            image_catalog=image_catalog,
            image_embedder=self._embedder,
        )

        bundle = DatasetServiceBundle(
            dataset_id=dataset_id,
            indexing_service=IndexingService(
                image_store, self._embedder, image_catalog, batch_size=self._ingest_batch_size,
                document_photo_router=document_photo_router if self._doc_photo_classification_enabled else None,
            ),
            image_search_service=ImageSearchService(
                image_store, self._embedder, self._embedder,
                event_matcher, self._max_n_results, dataset_id,
                cutoff=self._image_cutoff,
            ),
            doc_search_service=DocSearchService(
                doc_store, self._embedder, self._max_n_results, self._default_doc_threshold, dataset_id,
                doc_name_matcher, cutoff=self._doc_cutoff,
            ),
            doc_indexing_service=DocIndexingService(
                doc_store, self._embedder, doc_catalog, self._doc_chunk_size, self._doc_chunk_overlap,
                batch_size=self._ingest_batch_size,
                ocr_provider=self._ocr_provider,
                ocr_min_chars_per_page=self._ocr_min_chars_per_page,
            ),
            doc_library_service=DocLibraryService(doc_store, doc_catalog, dataset_id),
            album_service=AlbumService(image_store, image_catalog, dataset_id),
            image_store=image_store, doc_store=doc_store,
            image_catalog=image_catalog, doc_catalog=doc_catalog,
            document_photo_router=document_photo_router,
        )
        self._cache[dataset_id] = bundle
        return bundle

    async def list_datasets(self) -> List[DatasetInfo]:
        return await self._registry.list_datasets()

    async def merge(self, source_dataset_ids: List[str], target_dataset_id: str) -> MergeStats:
        stats = await self._registry.merge(source_dataset_ids, target_dataset_id)
        self._cache.pop(stats.target_dataset_id, None)  # rebuild target with fresh data next use
        await self.set_active_dataset(stats.target_dataset_id)  # merged dataset becomes the active one
        return stats
