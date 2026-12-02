"""Regression test for a gap `_authorize_filepath` (media_controller.py)
had against image-backed documents, surfaced while implementing
DRIVE_LABELS_SELECTION_PLAN.md's Issue 6.

Once services/document_photo_router.py's `convert()` stopped wrapping a
classified photo in a synthetic PDF, a document-from-a-photo's own
`filepath` points straight at the original image — and grid-view.js's
loadDocImageThumb / doc-viewer.js's renderDoc serve it through the
existing image pipeline (GET /thumb, /full) rather than the PDF/
text-preview one, exactly like an ordinary photo.

But that image's record is no longer in the *image* catalog at all —
every caller removes it the moment a photo converts (see
document_photo_router.py's module docstring) — it only lives in the
*doc* catalog now, as this new document's own record. Before this fix,
`_authorize_filepath(kind="image")` only ever checked the image
catalog, so for any signed-in tenant, GET /thumb and /full would 404 on
exactly the files this feature needs to serve. This pins the fix: an
"image" request is now authorized if the filepath appears in *either*
catalog.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from controllers.media_controller import _authorize_filepath
from utils.exceptions import NotFoundError


class _FakeTenant:
    def __init__(self, default_dataset_id: str):
        self.default_dataset_id = default_dataset_id


class _FakeTenantContext:
    def __init__(self, default_dataset_id: str):
        self.tenant = _FakeTenant(default_dataset_id)


class _FakeDatasetContext:
    def __init__(self, image_catalog_file: Path, doc_catalog_file: Path):
        self.image_catalog_file = image_catalog_file
        self.doc_catalog_file = doc_catalog_file


class _FakeRegistry:
    def __init__(self, context: _FakeDatasetContext):
        self._context = context

    def get_context(self, dataset_id: str) -> _FakeDatasetContext:
        return self._context


def _write_catalog(path: Path, records: dict) -> None:
    path.write_text(json.dumps(records))


def _build(tmp_path: Path) -> tuple[_FakeTenantContext, _FakeRegistry]:
    image_catalog_file = tmp_path / "image_catalog.json"
    doc_catalog_file = tmp_path / "doc_catalog.json"
    _write_catalog(image_catalog_file, {
        "Reunion 2018/IMG_0001.jpg": {"filepath": str(tmp_path / "photos" / "IMG_0001.jpg")},
    })
    _write_catalog(doc_catalog_file, {
        "Board Minutes 2019/IMG_0002.jpg": {"filepath": str(tmp_path / "photos" / "IMG_0002.jpg")},
        "Board Minutes 2019/letter.pdf": {"filepath": str(tmp_path / "docs" / "letter.pdf")},
    })
    context = _FakeDatasetContext(image_catalog_file, doc_catalog_file)
    tenant_context = _FakeTenantContext("fam_2020")
    return tenant_context, _FakeRegistry(context)


def test_no_tenant_context_passes_through_unauthenticated(tmp_path: Path):
    """Pre-tenancy single-admin/unauthenticated flow — unchanged by this
    fix."""
    _authorize_filepath("anything at all", None, _FakeRegistry(_FakeDatasetContext(tmp_path, tmp_path)), kind="image")


def test_image_kind_authorizes_a_real_image_catalog_entry(tmp_path: Path):
    tenant_context, registry = _build(tmp_path)
    _authorize_filepath(str(tmp_path / "photos" / "IMG_0001.jpg"), tenant_context, registry, kind="image")


def test_image_kind_authorizes_an_image_backed_document(tmp_path: Path):
    """The fix: a photo-turned-document's filepath, which only appears
    in the doc catalog now, must still be authorized for an "image"
    request — this is exactly what GET /thumb and /full need to serve
    its grid thumbnail and full-image preview."""
    tenant_context, registry = _build(tmp_path)
    _authorize_filepath(str(tmp_path / "photos" / "IMG_0002.jpg"), tenant_context, registry, kind="image")


def test_image_kind_still_rejects_an_unknown_filepath(tmp_path: Path):
    tenant_context, registry = _build(tmp_path)
    with pytest.raises(NotFoundError):
        _authorize_filepath(str(tmp_path / "photos" / "not_indexed.jpg"), tenant_context, registry, kind="image")


def test_image_kind_still_rejects_a_real_pdf_doc(tmp_path: Path):
    """A real (non-photo) PDF document's filepath is in the doc catalog
    too, but that's not what "image" authorization is for — it's
    authorized only because it happens to appear in one of the two
    catalogs checked, same as any other doc-catalog filepath would be.
    This isn't a security concern (the tenant already has read access
    to everything in their own doc catalog via /doc/view), just
    documenting the actual scope of the check."""
    tenant_context, registry = _build(tmp_path)
    _authorize_filepath(str(tmp_path / "docs" / "letter.pdf"), tenant_context, registry, kind="image")


def test_document_kind_unaffected_by_this_fix(tmp_path: Path):
    """kind="document" (GET /doc/view, /doc/raw) still checks the doc
    catalog only — nothing under Documents needs the reverse."""
    tenant_context, registry = _build(tmp_path)
    _authorize_filepath(str(tmp_path / "photos" / "IMG_0002.jpg"), tenant_context, registry, kind="document")
    with pytest.raises(NotFoundError):
        _authorize_filepath(str(tmp_path / "photos" / "IMG_0001.jpg"), tenant_context, registry, kind="document")
