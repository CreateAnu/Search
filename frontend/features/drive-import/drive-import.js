'use strict';

/* ============================================================================
 * drive-import.js — Google Picker integration: lets a connected Drive
 * account browse their own Drive and pick existing photos to import.
 *
 * Deliberately the ONLY thing in this app that talks to Google's Picker
 * script — everything it needs (access_token, developer_key, app_id) is
 * handed in by the caller rather than fetched here, and everything it
 * returns is a plain array of {file_id, name, mime_type, url}. That keeps
 * this module from ever needing to know our own Drive session token
 * exists at all; see providers/drive-provider.js's pickAndImportFiles(),
 * the only caller, which owns that token and turns picked files into a
 * real import via ApiClient.driveImportFiles() (lib/api-client.js).
 *
 * Needs GOOGLE_PICKER_API_KEY (and GOOGLE_PICKER_APP_ID, or a
 * GOOGLE_OAUTH_WEB_CLIENT_ID it can be derived from) set on the backend
 * — see backend/config.py. This module never talks to Google Cloud
 * Console credentials directly, it only ever gets a short-lived
 * access_token + developer_key + app_id from GET /auth/google/picker-token
 * (see ApiClient.drivePickerToken()), which the backend is responsible
 * for keeping current. app_id in particular is what makes drive.file's
 * per-file access grant actually register when a file gets picked below
 * — omitting it doesn't break the picker UI at all, it just means every
 * file picked through it silently fails to import later.
 * ========================================================================== */

const PICKER_SCRIPT_SRC = 'https://apis.google.com/js/api.js';

let _pickerApiLoaded = null;

function loadPickerApi() {
  if (_pickerApiLoaded) return _pickerApiLoaded;
  _pickerApiLoaded = new Promise((resolve, reject) => {
    if (window.google?.picker) return resolve();
    const script = document.createElement('script');
    script.src = PICKER_SCRIPT_SRC;
    script.onload = () => {
      window.gapi.load('picker', { callback: resolve, onerror: reject });
    };
    script.onerror = () => reject(new Error('could not load the Google Picker script'));
    document.head.appendChild(script);
  });
  return _pickerApiLoaded;
}

/**
 * Opens Google's Picker, restricted to images (this archive only ever
 * indexes photos — see backend's IndexingService.VALID_IMAGE_EXTENSIONS,
 * which silently skips anything else anyway; filtering the view here just
 * saves the user from picking something that would get rejected).
 *
 * Resolves with an array of {file_id, name, mime_type, url} — the exact
 * shape ApiClient.driveImportFiles() expects each entry of `files` to be —
 * or an empty array if the user cancelled without picking anything.
 */
export function pickDriveFiles(accessToken, developerKey, appId) {
  return loadPickerApi().then(() => new Promise((resolve) => {
    const view = new google.picker.DocsView(google.picker.ViewId.DOCS_IMAGES)
      .setIncludeFolders(false)
      .setSelectFolderEnabled(false);

    const picker = new google.picker.PickerBuilder()
      .addView(view)
      .setOAuthToken(accessToken)
      .setDeveloperKey(developerKey)
      // Required for drive.file scope's per-file access grant to
      // actually register when a file gets picked — without this, the
      // picker UI works fine and looks identical, but the app never
      // actually gets access to whatever was picked, surfacing later as
      // an inexplicable Drive API 404 on import. See
      // backend/config.py's google_picker_app_id comment.
      .setAppId(appId)
      .enableFeature(google.picker.Feature.MULTISELECT_ENABLED)
      .setCallback((data) => {
        if (data.action === google.picker.Action.CANCEL) return resolve([]);
        if (data.action !== google.picker.Action.PICKED) return;
        resolve(data.docs.map((doc) => ({
          file_id: doc.id,
          name: doc.name,
          mime_type: doc.mimeType,
          url: doc.url,
        })));
      })
      .build();
    picker.setVisible(true);
  }));
}

/**
 * Lets a connected Drive account pick an existing *folder* rather than
 * files — the "select an existing folder" half of login.js's storage-folder
 * step (the other half, creating a new one, is a plain Drive API call in
 * that file — no Picker involved there).
 *
 * Resolves with {id, name} for the picked folder, or null if the picker
 * was cancelled without picking anything.
 */
export function pickDriveFolder(accessToken, developerKey, appId) {
  return loadPickerApi().then(() => new Promise((resolve) => {
    const view = new google.picker.DocsView(google.picker.ViewId.FOLDERS)
      .setIncludeFolders(true)
      .setSelectFolderEnabled(true)
      .setMimeTypes('application/vnd.google-apps.folder');

    const picker = new google.picker.PickerBuilder()
      .addView(view)
      .setOAuthToken(accessToken)
      .setDeveloperKey(developerKey)
      .setAppId(appId)
      .setCallback((data) => {
        if (data.action === google.picker.Action.CANCEL) return resolve(null);
        if (data.action !== google.picker.Action.PICKED) return;
        const doc = data.docs[0];
        resolve(doc ? { id: doc.id, name: doc.name } : null);
      })
      .build();
    picker.setVisible(true);
  }));
}

/**
 * Documents counterpart to pickDriveFiles above — see
 * V3_GOOGLE_SURFACES_PLAN.md Step 8. Restricted (via setMimeTypes, since
 * there's no ViewId.DOCS_DOCUMENTS-style shortcut the way DOCS_IMAGES
 * covers photos) to what backend's VALID_DOC_EXTENSIONS plus native
 * Google Docs/Sheets/Slides can actually index — see
 * backend/services/doc_indexing_service.py and
 * backend/controllers/drive_import_controller.py's _GOOGLE_NATIVE_EXPORT.
 * Filtering here just saves the user picking something the backend would
 * reject anyway; POST /drive/import-documents re-checks server-side
 * regardless (defense in depth, same posture pickDriveFiles takes on
 * images).
 *
 * Same resolved shape as pickDriveFiles: an array of
 * {file_id, name, mime_type, url} (mime_type is what
 * ApiClient.driveImportDocuments() / the backend uses to tell a native
 * Google file apart from a plain PDF/DOCX/TXT/MD/CSV upload), or an
 * empty array if the user cancelled without picking anything.
 */
export function pickDriveDocuments(accessToken, developerKey, appId) {
  return loadPickerApi().then(() => new Promise((resolve) => {
    const view = new google.picker.DocsView()
      .setIncludeFolders(false)
      .setSelectFolderEnabled(false)
      .setMimeTypes([
        'application/pdf',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document', // .docx
        'text/plain',                                                              // .txt
        'text/markdown',                                                           // .md
        'text/csv',                                                                // .csv
        'application/vnd.google-apps.document',                                    // native Google Doc
        'application/vnd.google-apps.spreadsheet',                                 // native Google Sheet
        'application/vnd.google-apps.presentation',                                // native Google Slides
      ].join(','));

    const picker = new google.picker.PickerBuilder()
      .addView(view)
      .setOAuthToken(accessToken)
      .setDeveloperKey(developerKey)
      .setAppId(appId)
      .enableFeature(google.picker.Feature.MULTISELECT_ENABLED)
      .setCallback((data) => {
        if (data.action === google.picker.Action.CANCEL) return resolve([]);
        if (data.action !== google.picker.Action.PICKED) return;
        resolve(data.docs.map((doc) => ({
          file_id: doc.id,
          name: doc.name,
          mime_type: doc.mimeType,
          url: doc.url,
        })));
      })
      .build();
    picker.setVisible(true);
  }));
}

/**
 * Combined counterpart to pickDriveFiles/pickDriveDocuments above: one
 * Picker session offering both images and documents together, so
 * "Upload from Drive" can pick both in one go the same way the local
 * Upload button's file input already does (see storage-provider.js's
 * splitFilesByType). Restricted to the same real extensions the backend
 * actually accepts (see backend/services/doc_indexing_service.py's
 * VALID_DOC_EXTENSIONS) — deliberately NOT the native Google
 * Docs/Sheets/Slides mime types pickDriveDocuments above also lists;
 * those need a Drive export step (Drive's files.export, not
 * files.get?alt=media) that nothing in this app implements yet, so
 * picking one here would just fail downloading it server-side instead
 * of actually importing it.
 *
 * Same resolved shape as pickDriveFiles/pickDriveDocuments: an array of
 * {file_id, name, mime_type, url}, or empty if cancelled. Splitting the
 * result by type is the caller's job — see
 * providers/drive-provider.js's pickAndImportMixed(), which mirrors
 * storage-provider.js's splitFilesByType for Drive picks instead of
 * local File objects.
 */
export function pickDriveMixed(accessToken, developerKey, appId) {
  return loadPickerApi().then(() => new Promise((resolve) => {
    const view = new google.picker.DocsView()
      .setIncludeFolders(false)
      .setSelectFolderEnabled(false)
      .setMimeTypes([
        'image/jpeg',
        'image/png',
        'image/webp',
        'image/bmp',
        'image/tiff',
        'application/pdf',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document', // .docx
        'text/plain',                                                              // .txt
        'text/markdown',                                                           // .md
      ].join(','));

    const picker = new google.picker.PickerBuilder()
      .addView(view)
      .setOAuthToken(accessToken)
      .setDeveloperKey(developerKey)
      .setAppId(appId)
      .enableFeature(google.picker.Feature.MULTISELECT_ENABLED)
      .setCallback((data) => {
        if (data.action === google.picker.Action.CANCEL) return resolve([]);
        if (data.action !== google.picker.Action.PICKED) return;
        resolve(data.docs.map((doc) => ({
          file_id: doc.id,
          name: doc.name,
          mime_type: doc.mimeType,
          url: doc.url,
        })));
      })
      .build();
    picker.setVisible(true);
  }));
}
