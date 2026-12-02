'use strict';

/* ============================================================================
 * people.js — the "People" feature: event folders, face-cluster rosters,
 * selecting a person to filter photos by, and labelling clusters with
 * real names.
 *
 * Roster rendering is delegated to components/person-roster.js.
 * ========================================================================== */
import { api, requireNonEmptyText } from '../../lib/api-client.js';
import { el, log, logError, emptyStateMarkup, escapeHtml, scopedId, setGridLoading } from '../../lib/ui-helpers.js';
import { showResults, clearResults } from '../../providers/results-provider.js';
import { hidePagination } from '../../components/pagination-bar.js';
import { renderPersonRoster } from '../../components/person-roster.js';

let persons          = [];
let folders          = [];
let activePersonId    = null;
let activePersonName  = null;
let activeDatasetId   = null; // which dataset activePersonId came from — person_id alone isn't unique across datasets

export async function loadFolders() {
  try {
    const { folders: loadedFolders = [] } = await api.getFolders();
    folders = loadedFolders;
    const sel = el('folder-select');
    sel.innerHTML = [
      '<option value="">— select an event —</option>',
      ...folders.map(f => `<option value="${escapeHtml(f)}">${escapeHtml(f)}</option>`),
    ].join('');
    log(`${folders.length} event folders loaded`, 'inf');
  } catch (err) {
    logError(err, 'could not load folders');
  }
}

export async function onFolderChange() {
  const folder = el('folder-select').value;
  if (!folder) {
    el('person-roster').innerHTML = `
      <div class="roster-empty">
        <svg width="32" height="32" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24">
          <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/>
          <circle cx="12" cy="7" r="4"/>
        </svg>
        <div class="roster-empty-title">Pick an event to see who's in it</div>
      </div>`;
    el('person-panel-sub').textContent = 'Pick an event to see who appears in it';
    return;
  }
  await loadPersons(folder);
}

export async function refreshPersons() {
  const folder = el('folder-select').value;
  if (folder) await loadPersons(folder);
  else        await loadFolders();
}

async function loadPersons(folder) {
  const roster = el('person-roster');
  roster.innerHTML = '<span class="spinner"></span><span style="font-size:12px;color:var(--muted)">Loading…</span>';
  try {
    const { persons: loadedPersons = [] } = await api.getPersons(folder);
    persons = loadedPersons;
    el('person-panel-sub').innerHTML = persons.length > 0
      ? `${persons.length} person${persons.length > 1 ? 's' : ''} identified in "${escapeHtml(folder)}"`
      : `No faces clustered yet for "${escapeHtml(folder)}" — run <code>face_indexer.py</code> then <code>cluster.py</code>`;
    const activeUid = activePersonId ? scopedId(activeDatasetId, activePersonId) : null;
    renderPersonRoster(persons, {
      activeUid,
      onSelect: (personId, name, datasetId) => selectPerson(personId, name, folder, datasetId),
    });
    log(`${persons.length} persons for "${folder}"`, 'ok');
  } catch (err) {
    roster.innerHTML = `<span style="font-size:12px;color:#DC2626">Could not load persons: ${escapeHtml(err.message)}</span>`;
    logError(err, 'persons error');
  }
}

async function selectPerson(personId, displayName, folder, datasetId) {
  const uid = scopedId(datasetId, personId);
  if (activePersonId === personId && activeDatasetId === datasetId) { clearPersonFilter(); return; }

  activePersonId = personId;
  activePersonName = displayName;
  activeDatasetId = datasetId;

  document.querySelectorAll('.person-chip').forEach(c => c.classList.toggle('active', c.dataset.pid === uid));

  const lf = el('label-form');
  lf.style.display = 'flex';
  el('label-form-info').textContent = `Assign a name to ${displayName}`;
  el('label-input').value = '';
  el('label-input').placeholder = 'Full name — e.g. Rajesh Kumar';

  const pfbar = el('person-filter-bar');
  pfbar.classList.add('visible');
  el('pfbar-name').textContent = displayName;
  el('pfbar-folder').textContent = folder ? ` · ${folder}` : '';

  setGridLoading(`Finding photos of ${displayName}…`);

  try {
    const { count, hits } = await api.searchPerson(personId, folder, datasetId);
    log(`${count} photos with "${displayName}"`, 'ok');
    el('results-count').textContent = `${count} photos`;
    showResults(hits, 'image');
  } catch (err) {
    logError(err, 'person search error');
    el('grid').innerHTML = `<div class="state-empty">${escapeHtml(err.message)}</div>`;
  }
}

export function clearPersonFilter() {
  activePersonId = null;
  activePersonName = null;
  activeDatasetId = null;
  document.querySelectorAll('.person-chip').forEach(c => c.classList.remove('active'));
  el('person-filter-bar').classList.remove('visible');
  el('label-form').style.display = 'none';
  el('grid').innerHTML = emptyStateMarkup('Select a person above to browse their photos');
  el('results-count').textContent = '';
  hidePagination();
  clearResults();
}

export async function saveLabel() {
  if (!activePersonId) return;
  try {
    const name = requireNonEmptyText(el('label-input').value, 'name', 120);
    await api.labelPerson(activePersonId, name, activeDatasetId);
    log(`"${activePersonId}" labelled as "${name}"`, 'ok');
    el('label-input').value = '';
    const folder = el('folder-select').value;
    if (folder) await loadPersons(folder);
  } catch (err) {
    logError(err, 'label error');
  }
}
