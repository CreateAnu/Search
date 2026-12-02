'use strict';

/* ============================================================================
 * dataset-provider.js — dataset *state*: which dataset(s) are active, the
 * list of known datasets, and the in-progress merge selection. Talks to the
 * API via an injected client (Loose coupling — this class doesn't import
 * api-client.js's singleton by name, it's handed one) and knows nothing
 * about the DOM.
 *
 * "Active" is a *set*, not a single id — the backend's DatasetSessionManager
 * fans search/albums/status out across every active dataset at once
 * (see backend/services/dataset_session.py). `activeId` is kept as a
 * back-compat single-dataset view (the first active one) for the handful of
 * places that only ever care about one, e.g. a status log line.
 *
 * The modal open/close/merge/switch *flow* lives in features/datasets/
 * datasets.js; the list rendering lives in components/dataset-list.js.
 * Both read this provider's singleton, datasetManager.
 * ========================================================================== */
import { api, ValidationError, requireNonEmptyText } from '../lib/api-client.js';
import { tenancyManager } from './tenancy-provider.js';

export class DatasetManager {
  #api;
  #activeIds = ['default'];
  #datasets = [];
  #mergeSelection = new Set();

  constructor(apiClient) { this.#api = apiClient; }

  get activeId()        { return this.#activeIds[0]; }   // back-compat single-dataset view
  get activeIds()        { return this.#activeIds.slice(); }
  get datasets()          { return this.#datasets.slice(); }
  get mergeSelection()    { return [...this.#mergeSelection]; }

  isActive(datasetId) { return this.#activeIds.includes(datasetId); }

  async refresh() {
    // Threads the signed-in tenant's token through so a tenant only ever
    // sees their own dataset here — see lib/api-client.js's listDatasets()
    // and backend/controllers/dataset_controller.py's list_datasets
    // docstring for what happens when this is omitted (every tenant's
    // datasets, pooled).
    const { active_dataset_id, active_dataset_ids, datasets = [] } = await this.#api.listDatasets(tenancyManager.token);
    if (Array.isArray(active_dataset_ids) && active_dataset_ids.length) this.#activeIds = active_dataset_ids;
    else if (active_dataset_id) this.#activeIds = [active_dataset_id];
    this.#datasets = datasets;
    return this;
  }

  /** Replaces the whole active set with exactly `datasetIds` (order kept,
   * duplicates dropped). Used both for "activate just this one" (a
   * single-element array) and for restoring a full multi-dataset selection. */
  async setActiveDatasets(datasetIds) {
    const ids = [...new Set((datasetIds || []).map(d => requireNonEmptyText(d, 'dataset id', 63)))];
    if (!ids.length) throw new ValidationError('Select at least one dataset');
    const result = await this.#api.setActiveDatasets(ids, tenancyManager.token);
    this.#activeIds = (result.active_dataset_ids?.length ? result.active_dataset_ids : ids);
    return result;
  }

  /** Adds or removes one dataset from the active set — the click behaviour
   * for a dataset card. Refuses to drop the last remaining active dataset,
   * since the server always needs at least one to fall back to. */
  async toggleActive(datasetId) {
    const id = requireNonEmptyText(datasetId, 'dataset id', 63);
    const isActive = this.#activeIds.includes(id);
    if (isActive && this.#activeIds.length === 1) {
      throw new ValidationError('At least one dataset must stay active');
    }
    const next = isActive ? this.#activeIds.filter(x => x !== id) : [...this.#activeIds, id];
    return this.setActiveDatasets(next);
  }

  toggleMergeSelection(datasetId) {
    this.#mergeSelection.has(datasetId) ? this.#mergeSelection.delete(datasetId) : this.#mergeSelection.add(datasetId);
  }

  async merge(targetId) {
    const target = requireNonEmptyText(targetId, 'target dataset id', 63);
    if (this.#mergeSelection.size < 2) throw new ValidationError('Select at least two datasets to merge');
    const result = await this.#api.mergeDatasets([...this.#mergeSelection], target);
    this.#mergeSelection.clear();
    this.#activeIds = [result.active_dataset_id]; // merge target becomes the sole active dataset (see backend)
    return result;
  }
}

export const datasetManager = new DatasetManager(api);

