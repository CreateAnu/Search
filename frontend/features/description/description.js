'use strict';

/* ============================================================================
 * description.js — short descriptions for photos and documents.
 *
 * Two pieces, both talking to the backend's /descriptions/* routes:
 *
 *  1. The "auto description" section of the account panel (profile
 *     drawer): an on/off switch (off by default), a checklist of photo
 *     albums and document folders,
 *     Start / Pause and a progress bar. The server walks the chosen albums
 *     one photo at a time; this file only starts it, polls for progress and
 *     shows whatever error the server reports (including "the daily free
 *     limit has been reached"). Nothing here mentions allowances up front —
 *     the message appears only when the server says the limit was hit.
 *
 *  2. A small description box (renderDescriptionBox) that the lightbox,
 *     the inspection sheet and the document viewer each mount: shows the
 *     description, lets the signed-in user type their own (capped at a
 *     few words) and, when auto description is on, ask the AI to write
 *     one for a photo. A typed description is never overwritten by the AI.
 *
 * Descriptions feed search on the server (they are blended into the
 * item's search vector), so saving one here changes what a search finds.
 * Guests see descriptions but cannot edit them.
 * ========================================================================== */
import { el } from '../../lib/ui-helpers.js';
import { api } from '../../lib/api-client.js';
import { tenancyManager } from '../../providers/tenancy-provider.js';

const POLL_MS = 2000;
const DEFAULT_MAX_WORDS = 40;

// Server-reported feature state, shared by the panel and every box.
const state = {
  loaded: false,
  configured: false,
  enabled: false,
  maxWords: DEFAULT_MAX_WORDS,
  extraContext: '',
  loadError: '',
  extraContextMax: 1000,
};
let settingsPromise = null;
let pollTimer = null;
// One list for the checklist: photo albums {kind:'image'} then document
// folders {kind:'doc'}. A photo album and a document folder can share a
// name, so a pick is keyed "kind:name".
let albums = [];
const picked = new Set();
const pickKey = (a) => `${a.kind}:${a.folder_name}`;

function token() { return tenancyManager.token; }
function canUse() { return tenancyManager.isSignedIn && !tenancyManager.isGuest; }

export function countWords(text) {
  return (String(text || '').trim().match(/\S+/g) || []).length;
}

/** Loads {configured, enabled, max_words} once (and again on demand). Never
 * throws — a failure just leaves the feature looking switched off. */
export function loadDescriptionSettings(force = false) {
  if (!canUse()) return Promise.resolve(state);
  if (settingsPromise && !force) return settingsPromise;
  settingsPromise = api.descriptionSettings(token())
    .then((s) => {
      state.loaded = true;
      state.loadError = '';
      state.configured = !!s.configured;
      state.enabled = !!s.enabled;
      state.maxWords = Number(s.max_words) > 0 ? Number(s.max_words) : DEFAULT_MAX_WORDS;
      state.extraContext = typeof s.extra_context === 'string' ? s.extra_context : '';
      state.extraContextMax = Number(s.extra_context_max) > 0 ? Number(s.extra_context_max) : 1000;
      return state;
    })
    .catch((err) => {
      settingsPromise = null;                 // try again next time the drawer opens
      state.configured = false;
      state.loadError = err?.status === 404 || err?.status === 405
        ? 'This server does not have auto description yet — the latest backend still needs to be deployed.'
        : (err?.message || 'Could not reach the server.');
      return state;
    });
  return settingsPromise;
}

/* ───────────────────────── description box ───────────────────────── */

/** Fills `container` with the description for `hit`. kind: 'image' | 'doc'.
 * The hit object is updated in place after a save so the grid, lightbox and
 * sheet all show the new text without a refetch. */
export function renderDescriptionBox(container, hit, kind) {
  if (!container) return;
  container.textContent = '';
  container.classList.add('desc-box');
  const itemId = kind === 'doc' ? hit?.file_id : hit?.id;
  const text = (hit?.description || '').trim();
  const editable = canUse() && !!itemId;

  if (!text && !editable) { container.hidden = true; return; }
  container.hidden = false;

  // The user may click through photos quickly; a late reply for a photo
  // that is no longer on screen must not repaint the new one.
  const stillShowing = () => container.dataset.descFor === `${kind}:${itemId}`;
  container.dataset.descFor = `${kind}:${itemId}`;

  const view = document.createElement('div');
  view.className = 'desc-view';
  const label = document.createElement('span');
  label.className = 'desc-text' + (text ? '' : ' empty');
  label.textContent = text || 'No description yet';
  view.appendChild(label);
  if (editable) {
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'desc-edit';
    edit.title = text ? 'Edit description' : 'Add a description';
    edit.setAttribute('aria-label', edit.title);
    edit.innerHTML = '<svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>';
    edit.addEventListener('click', (e) => { e.stopPropagation(); openEditor(); });
    view.appendChild(edit);
  }
  container.appendChild(view);

  const errorEl = document.createElement('div');
  errorEl.className = 'desc-error';
  errorEl.setAttribute('role', 'alert');
  errorEl.hidden = true;
  container.appendChild(errorEl);

  function showError(message) {
    errorEl.textContent = message || '';
    errorEl.hidden = !message;
  }

  function finish(newText) {
    hit.description = newText;
    renderDescriptionBox(container, hit, kind);
  }

  async function openEditor() {
    await loadDescriptionSettings();
    if (!stillShowing()) return;
    view.hidden = true;
    showError('');

    const form = document.createElement('div');
    form.className = 'desc-form';
    const area = document.createElement('textarea');
    area.className = 'desc-input';
    area.rows = 3;
    area.maxLength = 600;
    area.value = text;
    area.placeholder = 'Describe it in a few words…';
    area.setAttribute('aria-label', 'Description');
    const counter = document.createElement('span');
    counter.className = 'desc-count';
    const updateCount = () => {
      const n = countWords(area.value);
      counter.textContent = `${n} / ${state.maxWords} words`;
      counter.classList.toggle('over', n > state.maxWords);
    };
    area.addEventListener('input', updateCount);
    // Keys typed here must not reach the lightbox / grid shortcuts.
    area.addEventListener('keydown', (e) => {
      e.stopPropagation();
      if (e.key === 'Escape') { e.preventDefault(); closeEditor(); }
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(); }
    });
    updateCount();

    const row = document.createElement('div');
    row.className = 'desc-actions';
    const saveBtn = makeBtn('Save', 'desc-btn primary');
    const cancelBtn = makeBtn('Cancel', 'desc-btn');
    row.append(saveBtn, cancelBtn);
    let aiBtn = null;
    if (state.configured && state.enabled && !text) {
      aiBtn = makeBtn('Describe with AI', 'desc-btn');
      row.appendChild(aiBtn);
    }
    form.append(area, counter, row);
    container.insertBefore(form, errorEl);
    area.focus();

    function closeEditor() { form.remove(); view.hidden = false; showError(''); }
    function busy(on) { [saveBtn, cancelBtn, aiBtn, area].forEach((n) => { if (n) n.disabled = on; }); }

    async function save() {
      const value = area.value.trim();
      if (countWords(value) > state.maxWords) { showError(`Keep it to ${state.maxWords} words or fewer.`); return; }
      if (value === text) { closeEditor(); return; }
      busy(true); showError('');
      try {
        const res = await api.descriptionSave(kind, itemId, value, token());
        if (stillShowing()) finish(res?.description ?? value);
        else hit.description = res?.description ?? value;
      } catch (err) {
        if (stillShowing()) { busy(false); showError(err.message || 'Could not save the description.'); }
      }
    }
    async function askAi() {
      busy(true); showError('');
      aiBtn.textContent = 'Describing…';
      try {
        const res = await api.descriptionDescribe(itemId, token(), kind);
        if (stillShowing()) finish(res?.description || '');
        else hit.description = res?.description || '';
      } catch (err) {
        if (stillShowing()) {
          busy(false); aiBtn.textContent = 'Describe with AI';
          // The server's own wording, e.g. the daily-limit message.
          showError(err.message || `Could not describe this ${kind === 'doc' ? 'document' : 'photo'}.`);
        }
      }
    }
    saveBtn.addEventListener('click', save);
    cancelBtn.addEventListener('click', closeEditor);
    aiBtn?.addEventListener('click', askAi);
  }
}

function makeBtn(label, cls) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = cls;
  b.textContent = label;
  return b;
}

/* ───────────────────────── account-panel section ───────────────────────── */

function setText(id, value) { const n = el(id); if (n) n.textContent = value; }

function showMsg(id, message) {
  const n = el(id);
  if (!n) return;
  n.textContent = message || '';
  n.classList.toggle('visible', !!message);
}

function renderToggleState() {
  const toggle = el('pf-desc-toggle');
  const body = el('pf-desc-body');
  const note = el('pf-desc-note');
  if (!toggle) return;
  toggle.checked = state.enabled;
  toggle.disabled = !state.configured;
  if (body) body.hidden = !(state.configured && state.enabled);
  renderContext();
  if (note) {
    note.textContent = state.configured ? '' : (state.loadError
      || 'Auto description is not switched on for this server yet — the Cloudflare keys (CF_ACCOUNT_ID and CF_API_TOKEN) are missing or the server has not restarted since they were added.');
    note.hidden = state.configured;
  }
}

function renderAlbums() {
  const list = el('pf-desc-albums');
  if (!list) return;
  list.textContent = '';
  if (!albums.length) {
    const empty = document.createElement('div');
    empty.className = 'pf-hint visible';
    empty.textContent = 'No photo albums or document folders yet.';
    list.appendChild(empty);
  }
  // Headings only when both kinds exist, so a photos-only library looks as before.
  const groups = new Set(albums.map((a) => a.kind));
  let lastKind = null;
  for (const a of albums) {
    if (groups.size > 1 && a.kind !== lastKind) {
      const head = document.createElement('div');
      head.className = 'pf-desc-group';
      head.textContent = a.kind === 'doc' ? 'Document folders' : 'Photo albums';
      list.appendChild(head);
    }
    lastKind = a.kind;
    const row = document.createElement('label');
    row.className = 'pf-desc-album';
    row.dataset.kind = a.kind;
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = picked.has(pickKey(a));
    cb.addEventListener('change', () => {
      cb.checked ? picked.add(pickKey(a)) : picked.delete(pickKey(a));
      syncStartButton();
    });
    const name = document.createElement('span');
    name.className = 'pf-desc-album-name';
    name.textContent = a.folder_name || '(no album)';
    const count = document.createElement('span');
    count.className = 'pf-desc-album-count';
    count.textContent = `${a.described} / ${a.total}`;
    row.append(cb, name, count);
    list.appendChild(row);
  }
  syncStartButton();
}

let running = false;

function syncStartButton() {
  const start = el('pf-desc-start-btn');
  const pause = el('pf-desc-pause-btn');
  if (start) { start.hidden = running; start.disabled = picked.size === 0; }
  if (pause) { pause.hidden = !running; }
  el('pf-desc-albums')?.querySelectorAll('input').forEach((i) => { i.disabled = running; });
  const all = el('pf-desc-all-btn');
  if (all) all.disabled = running || !albums.length;
}

async function refreshAlbums() {
  try {
    const res = await api.descriptionAlbums(token());
    const photos = Array.isArray(res?.albums) ? res.albums : [];
    const docs = Array.isArray(res?.doc_folders) ? res.doc_folders : [];
    albums = [...photos.map((a) => ({ ...a, kind: 'image' })), ...docs.map((a) => ({ ...a, kind: 'doc' }))];
    for (const key of [...picked]) if (!albums.some((a) => pickKey(a) === key)) picked.delete(key);
  } catch (err) {
    albums = [];
    showMsg('pf-desc-error', err.message);
  }
  renderAlbums();
}

function renderProgress(p) {
  const wrap = el('pf-desc-status');
  if (!wrap) return;
  const total = p.total || 0;
  const done = p.processed || 0;
  wrap.classList.add('visible');
  const fill = el('pf-desc-progress-fill');
  if (fill) fill.style.width = total ? `${Math.min(100, Math.round((done / total) * 100))}%` : '0%';
  const where = p.current_folder ? ` · ${p.current_folder}` : '';
  setText('pf-desc-progress-text', total ? `${done} / ${total}${where}` : 'Nothing to do');
}

function renderOutcome(p) {
  showMsg('pf-desc-error', p.message || '');
  if (p.message) { showMsg('pf-desc-result', ''); return; }
  if (p.paused) { showMsg('pf-desc-result', `Paused — ${p.described} described so far.`); return; }
  if (p.total === 0) { showMsg('pf-desc-result', 'Everything in the chosen albums and folders already has a description.'); return; }
  const failed = p.failed ? ` (${p.failed} could not be read)` : '';
  showMsg('pf-desc-result', `Done — ${p.described} item${p.described === 1 ? '' : 's'} described${failed}.`);
}

function stopPolling() { if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; } }

async function poll() {
  stopPolling();
  let p;
  try {
    p = await api.descriptionProgress(token());
  } catch (err) {
    // A hiccup mid-run: keep trying quietly rather than showing a scary error.
    if (running) pollTimer = setTimeout(poll, POLL_MS * 2);
    return;
  }
  if (p.idle) { running = false; syncStartButton(); return; }
  running = !!p.running;
  renderProgress(p);
  syncStartButton();
  if (running) { pollTimer = setTimeout(poll, POLL_MS); return; }
  renderOutcome(p);
  refreshAlbums();
}

async function onToggle(e) {
  const toggle = e.target;
  const wanted = toggle.checked;
  toggle.disabled = true;
  showMsg('pf-desc-error', '');
  try {
    await api.descriptionSetEnabled(wanted, token());
    state.enabled = wanted;
    if (!wanted && running) { try { await api.descriptionPause(token()); } catch { /* stops on its own next step */ } }
  } catch (err) {
    toggle.checked = !wanted;
    showMsg('pf-desc-error', err.message);
  }
  renderToggleState();
  if (state.enabled) { await refreshAlbums(); poll(); }
}

async function onStart() {
  if (!picked.size) return;
  showMsg('pf-desc-error', ''); showMsg('pf-desc-result', '');
  // Keep the order the albums are listed in.
  const folders = albums.filter((a) => a.kind === 'image' && picked.has(pickKey(a))).map((a) => a.folder_name);
  const docFolders = albums.filter((a) => a.kind === 'doc' && picked.has(pickKey(a))).map((a) => a.folder_name);
  const start = el('pf-desc-start-btn');
  if (start) start.disabled = true;
  try {
    const p = await api.descriptionStart(folders, token(), docFolders);
    running = !!p.running;
    renderProgress(p);
    syncStartButton();
    if (running) pollTimer = setTimeout(poll, POLL_MS);
    else { renderOutcome(p); refreshAlbums(); }
  } catch (err) {
    // 429 daily_limit, 409 running/disabled, 503 not set up — the server's
    // own sentence is the message.
    running = err.code === 'running';
    showMsg('pf-desc-error', err.message);
    syncStartButton();
    if (running) poll();
  }
}

async function onPause() {
  const btn = el('pf-desc-pause-btn');
  if (btn) btn.disabled = true;
  try { await api.descriptionPause(token()); } catch (err) { showMsg('pf-desc-error', err.message); }
  if (btn) btn.disabled = false;
  poll();
}

function renderContext() {
  const box = el('pf-desc-context');
  if (!box) return;
  box.maxLength = state.extraContextMax;
  // Don't clobber text the user is in the middle of typing.
  if (document.activeElement !== box) box.value = state.extraContext;
  syncContextButton();
}

function syncContextButton() {
  const box = el('pf-desc-context');
  const btn = el('pf-desc-context-save');
  if (btn && box) btn.disabled = box.value.trim() === state.extraContext.trim();
}

async function onSaveContext() {
  const box = el('pf-desc-context');
  const btn = el('pf-desc-context-save');
  if (!box || !btn) return;
  btn.disabled = true;
  showMsg('pf-desc-error', '');
  try {
    const res = await api.descriptionSaveContext(box.value, token());
    state.extraContext = typeof res?.extra_context === 'string' ? res.extra_context : box.value.trim();
    box.value = state.extraContext;
    setText('pf-desc-context-hint', 'Saved. Applies to everything described from now on.');
  } catch (err) {
    showMsg('pf-desc-error', err.message);
  }
  syncContextButton();
}

function onSelectAll() {
  const everyPicked = albums.length > 0 && albums.every((a) => picked.has(pickKey(a)));
  picked.clear();
  if (!everyPicked) albums.forEach((a) => picked.add(pickKey(a)));
  renderAlbums();
}

/** Called when the account panel opens (and after sign-in): pulls the
 * feature's state and, if it is on, the album list and any running job. */
export async function refreshAutoDescriptionPanel() {
  const section = el('pf-desc-wrap');
  if (!section) return;
  if (!canUse()) { section.hidden = true; return; }
  section.hidden = false;
  await loadDescriptionSettings(true);
  renderToggleState();
  if (state.configured && state.enabled) { await refreshAlbums(); poll(); }
}

export function initAutoDescription() {
  el('pf-desc-toggle')?.addEventListener('change', onToggle);
  el('pf-desc-start-btn')?.addEventListener('click', onStart);
  el('pf-desc-pause-btn')?.addEventListener('click', onPause);
  el('pf-desc-all-btn')?.addEventListener('click', onSelectAll);
  el('pf-desc-context')?.addEventListener('input', () => {
    setText('pf-desc-context-hint', 'Applies to everything described from now on.');
    syncContextButton();
  });
  el('pf-desc-context')?.addEventListener('keydown', (e) => e.stopPropagation());
  el('pf-desc-context-save')?.addEventListener('click', onSaveContext);
  // Ask the server again each time the drawer opens, so a job that kept
  // running while it was closed shows its real progress.
  const panel = el('pf-panel');
  if (panel) {
    new MutationObserver(() => {
      if (panel.classList.contains('open')) refreshAutoDescriptionPanel();
      else stopPolling();
    }).observe(panel, { attributes: true, attributeFilter: ['class'] });
  }
  refreshAutoDescriptionPanel().catch(() => {});
}
