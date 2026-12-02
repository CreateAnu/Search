'use strict';

/* ============================================================================
 * pagination-bar.js — renderPagination: a pure DOM builder for the prev /
 * page-numbers / next control strip.
 *
 * It takes the current paging state and an onPageChange callback as
 * parameters instead of importing the results-provider's resultsController
 * directly. That's deliberate: results-provider.js is what calls this
 * function every time the page changes, so if this file imported
 * results-provider back, the two modules would import each other.
 * ========================================================================== */
import { el } from '../lib/ui-helpers.js';

export function hidePagination() {
  const pg = el('pagination');
  if (pg) { pg.innerHTML = ''; pg.style.display = 'none'; }
}

export function renderPagination({ currentPage, totalPages, totalItems }, onPageChange) {
  const container = el('pagination');
  if (!container) return;
  if (totalPages <= 1 || totalItems === 0) { hidePagination(); return; }

  container.style.display = 'flex';
  container.innerHTML = '';

  const addButton = (label, page, { active, disabled } = {}) => {
    const btn = document.createElement('button');
    btn.className = `pg-btn${active ? ' active' : ''}`;
    btn.textContent = label;
    btn.disabled = !!disabled;
    if (!disabled && !active) btn.onclick = () => onPageChange(page);
    container.appendChild(btn);
  };
  const addEllipsis = () => {
    const span = document.createElement('span');
    span.className = 'pg-ellipsis';
    span.textContent = '…';
    container.appendChild(span);
  };

  addButton('‹ Prev', currentPage - 1, { disabled: currentPage === 1 });

  const neighbours = Array.from({ length: 3 }, (_, i) => currentPage - 1 + i)
    .filter(p => p >= 1 && p <= totalPages);
  const pageNumbers = [...new Set([1, totalPages, ...neighbours])].sort((a, b) => a - b);

  pageNumbers.reduce((previous, p) => {
    if (p - previous > 1) addEllipsis();
    addButton(String(p), p, { active: p === currentPage });
    return p;
  }, 0);

  addButton('Next ›', currentPage + 1, { disabled: currentPage === totalPages });
}
