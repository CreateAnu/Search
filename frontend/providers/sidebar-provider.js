'use strict';

/* ============================================================================
 * sidebar-provider.js — "is the nav sidebar open or collapsed". Kept as its
 * own tiny module (same reasoning as mode-provider.js): app.js needs to wire
 * up the toggle button without owning the DOM details itself.
 * ========================================================================== */
import { el } from '../lib/ui-helpers.js';

let isOpen = true;

export function isSidebarOpen() { return isOpen; }

export function toggleSidebar() {
  isOpen = !isOpen;
  el('sidebar').classList.toggle('collapsed', !isOpen);
}
