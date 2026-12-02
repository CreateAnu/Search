'use strict';

/* ============================================================================
 * file-types.js — the one place that decides whether a browser-picked File
 * is a "photo" or a "document" before it ever leaves the browser.
 *
 * Kept in sync by hand with the doc extensions this app already renders
 * icons for and matches filenames against elsewhere:
 *   - components/grid-view.js and components/doc-folder-grid.js's DOC_ICONS
 *   - features/search/search.js's DOC_FILENAME_PATTERN
 *   - features/drive-import/drive-import.js's pickDriveDocuments mime list
 * Before this file existed, admin.html's local-upload picker only accepted
 * .pdf/.docx/.txt/.md — narrower than every one of the three lists above,
 * so a user could search for or Drive-import a .pptx/.xlsx/.csv but never
 * upload one directly. This is the single source those should all one day
 * point back to; for now it's at least the source the upload path uses.
 *
 * The backend re-validates regardless (see backend's VALID_IMAGE_EXTENSIONS
 * / VALID_DOC_EXTENSIONS) — this only decides which of the two upload
 * endpoints (adminUploadImages vs adminUploadDocuments) a given file gets
 * grouped into, so a wrong guess here costs nothing worse than the
 * backend's own "rejected" count.
 * ========================================================================== */

const IMAGE_EXTENSIONS = /\.(jpe?g|png|webp|gif|heic|heif|bmp|tiff?)$/i;
const DOC_EXTENSIONS   = /\.(pdf|docx?|txt|md|rtf|pptx?|xlsx?|csv)$/i;

export function isImageFile(file) {
  // A file's own reported MIME type is trustworthy when present (it's how
  // accept="image/*" filtered the picker in the first place) — extension
  // is only the fallback for files with no/generic type (some OSes hand
  // .heic to the browser with an empty `type`).
  if (file.type) return file.type.startsWith('image/');
  return IMAGE_EXTENSIONS.test(file.name);
}

export function isDocumentFile(file) {
  return DOC_EXTENSIONS.test(file.name);
}

/** Returns 'image', 'document', or null (neither — unsupported). */
export function classifyFile(file) {
  if (isImageFile(file)) return 'image';
  if (isDocumentFile(file)) return 'document';
  return null;
}

/** Splits a FileList/array into { images, docs, unsupported } — `images`
 * and `docs` are arrays of File, `unsupported` is a plain count (the
 * caller never needs the files themselves, just how many to report). */
export function splitFilesByType(fileList) {
  const images = [];
  const docs = [];
  let unsupported = 0;
  for (const file of fileList) {
    const kind = classifyFile(file);
    if (kind === 'image') images.push(file);
    else if (kind === 'document') docs.push(file);
    else unsupported++;
  }
  return { images, docs, unsupported };
}

// For the <input accept> attribute and its hint line in admin.html — kept
// here so the two stay in sync with the regexes above by construction
// rather than by someone remembering to update both by hand.
export const ACCEPT_ATTR = 'image/*,.pdf,.doc,.docx,.txt,.md,.rtf,.ppt,.pptx,.xls,.xlsx,.csv';
export const ACCEPTED_TYPES_HINT = 'JPG · PNG · WEBP · PDF · DOC/DOCX · PPT/PPTX · XLS/XLSX · TXT · MD · CSV · RTF';
