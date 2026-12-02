'use strict';

/* ============================================================================
 * person-roster.js — renderPersonRoster: DOM builder for the face-cluster
 * chip list in the People panel.
 *
 * Takes the list of persons and an onSelect callback as parameters rather
 * than importing the people feature's selectPerson directly — this file is
 * called BY features/people/people.js, so importing it back would create a
 * cycle.
 *
 * Like grid-view's thumbnail loading, the per-chip face-crop fetch
 * (loadFaceCrop) is kept here rather than split out: a face crop is
 * meaningless without the chip it belongs to.
 * ========================================================================== */
import { api } from '../lib/api-client.js';
import { el, escapeHtml, scopedId, makeFocusable } from '../lib/ui-helpers.js';
import { datasetManager } from '../providers/dataset-provider.js';

export function renderPersonRoster(persons, { activeUid, onSelect }) {
  const roster = el('person-roster');
  roster.innerHTML = '';

  if (!persons.length) {
    roster.innerHTML = `
      <div class="roster-empty">
        <svg width="32" height="32" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24">
          <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/>
          <circle cx="12" cy="7" r="4"/>
        </svg>
        <div class="roster-empty-title">No people found yet</div>
        <div class="roster-empty-sub">Run <code>face_indexer.py</code> then <code>cluster.py</code> to detect and group faces in this archive.</div>
      </div>`;
    return;
  }

  // person_id is only unique *within* the dataset it was clustered in (see
  // backend/models.py), so once several datasets are active at once, two
  // different people can share the same person_id — scope the DOM key by
  // dataset_id, and only show the dataset badge when it's actually needed
  // to tell chips apart.
  const showDatasetBadge = datasetManager.activeIds.length > 1;

  persons.forEach(({ dataset_id, person_id, name, count, face_crop_path }) => {
    const uid = scopedId(dataset_id, person_id);
    const chip = document.createElement('div');
    chip.className = `person-chip${activeUid === uid ? ' active' : ''}`;
    chip.dataset.pid = uid;

    const label = name || person_id;
    const datasetBadge = showDatasetBadge
      ? `<span class="chip-dataset" title="From dataset \u201c${escapeHtml(dataset_id)}\u201d">${escapeHtml(dataset_id)}</span>` : '';
    chip.innerHTML = `
      <div class="chip-face" id="chipface-${escapeHtml(uid)}">?</div>
      <span class="chip-name" title="${escapeHtml(label)}">${escapeHtml(label)}</span>
      <span class="chip-count">${Number(count) || 0}</span>
      ${datasetBadge}`;

    chip.onclick = () => onSelect(person_id, label, dataset_id);
    makeFocusable(chip);
    roster.appendChild(chip);

    if (face_crop_path) loadFaceCrop(face_crop_path, uid);
  });
}

async function loadFaceCrop(cropPath, uid) {
  try {
    const { data } = await api.getFaceCrop(cropPath);
    if (!data) return;
    const target = el(`chipface-${uid}`);
    if (!target) return;
    const img = document.createElement('img');
    img.src = data;
    img.alt = '';
    target.innerHTML = '';
    target.appendChild(img);
  } catch {
    /* keep the placeholder glyph — a missing thumbnail isn't fatal */
  }
}

