'use strict';

/* ============================================================================
 * upload-progress.js — a shared, honest progress model for anything that
 * uploads or imports files into this app (admin.html's file upload, Drive
 * photo import, Drive document import — see providers/admin-provider.js's
 * uploadMixed and providers/drive-provider.js's pickAndImportFiles /
 * pickAndImportDocuments, its three callers).
 *
 * Every one of those flows is really TWO phases wrapped in one HTTP
 * request/response, because the backend embeds/indexes each file before it
 * ever sends a response back (see lib/api-client.js's #uploadForm doc
 * comment):
 *
 *   1. "uploading"  — bytes leaving the browser. Real, byte-accurate
 *      progress from xhr.upload.onprogress. Only applies when there's an
 *      actual file body (the local upload form); Drive imports send file
 *      *references*, not bytes, so they start straight in phase 2.
 *   2. "processing" — the server is embedding/extracting with zero signal
 *      back to the browser. There is no honest percentage here — a single
 *      response ends the request, nothing streams in between — so this is
 *      a deliberately-labeled ESTIMATE, animated on a curve that
 *      approaches (but is capped short of) 100% and never overtakes the
 *      real response. See AppConfig.embedSecondsPer{Image,Document} for
 *      the per-file time budget this estimate is built from.
 *
 * Nothing in this file ever calls the caller's onUpdate with percent: 100
 * except finish() — that's the one signal a caller can trust to mean "the
 * server actually said this is done," not "the estimate ran out."
 *
 * `percent` is a SINGLE continuous number across both phases, not a
 * restart-from-zero-per-phase number. It used to be phase-relative (0→100
 * while uploading, then a fresh 0→95 once processing began), which reads
 * fine in isolation but means the two phases' bars don't line up — the
 * instant the last byte lands, "uploading" reports a real 100% and
 * "processing" immediately starts its own estimate back near 0%, so any
 * caller driving a progress-bar's width straight from this number sees it
 * visibly snap backward. Now the uploading phase only ever climbs to
 * UPLOAD_END_PERCENT (leaving the rest of the bar for the processing
 * estimate that follows), and processing climbs from there up to
 * PROCESSING_CAP_PERCENT — so the number a caller receives never goes
 * down. Flows with no byte phase at all (Drive import — see
 * beginProcessing()'s doc comment) skip straight to using the full
 * 0..PROCESSING_CAP_PERCENT range for their estimate instead, since
 * there's no upload segment to leave room for.
 * ========================================================================== */

const TICK_MS = 250;
const UPLOAD_END_PERCENT = 40; // where the bar sits once bytes finish sending and processing takes over — only used when there was an upload phase at all
const PROCESSING_CAP_PERCENT = 95; // never claim done while still guessing

export function createProgressTracker({ imageCount = 0, docCount = 0, embedSecondsPerImage, embedSecondsPerDocument, onUpdate } = {}) {
  const startedAt = Date.now();
  let phase = 'uploading'; // 'uploading' | 'processing' | 'done' | 'error'
  let uploadFraction = 0;
  let hadUploadPhase = false; // set the moment onByteProgress is first called — distinguishes "0% because bytes just started" from "0% because this flow has no byte phase at all" (see beginProcessing)
  let processingStartedAt = null;
  let tickHandle = null;

  const estimatedProcessingMs = Math.max(
    1200, // floor — a single small file shouldn't read as "stuck at 0%" for a full tick
    imageCount * (embedSecondsPerImage ?? 1.2) * 1000 +
    docCount * (embedSecondsPerDocument ?? 3.5) * 1000
  );

  function emit() {
    if (!onUpdate) return;
    const elapsedMs = Date.now() - startedAt;

    if (phase === 'uploading') {
      // Capped at UPLOAD_END_PERCENT (not 100) — the processing estimate
      // that follows picks up from here, see this file's header comment.
      const percent = Math.round(uploadFraction * UPLOAD_END_PERCENT);
      onUpdate({ phase, percent, elapsedMs, etaMs: null });
      return;
    }
    if (phase === 'processing') {
      const rangeStart = hadUploadPhase ? UPLOAD_END_PERCENT : 0;
      const rangeSpan = PROCESSING_CAP_PERCENT - rangeStart;
      const inPhaseMs = Date.now() - processingStartedAt;
      // Exponential approach within this phase's slice of the bar: ~63% of
      // the way there at one estimated duration, ~86% at two, all the way
      // at the cap beyond that — reads as "still working, getting close"
      // for a batch that runs long, instead of a linear bar that either
      // finishes way too early or visibly stalls at 99%.
      const ratio = 1 - Math.exp(-inPhaseMs / estimatedProcessingMs);
      const percent = Math.min(PROCESSING_CAP_PERCENT, Math.round(rangeStart + ratio * rangeSpan));
      const etaMs = Math.max(0, Math.round(estimatedProcessingMs - inPhaseMs));
      onUpdate({ phase, percent, elapsedMs, etaMs, estimated: true });
      return;
    }
    if (phase === 'done') {
      onUpdate({ phase, percent: 100, elapsedMs, etaMs: 0 });
    }
  }

  function startTicking() {
    stopTicking();
    tickHandle = setInterval(emit, TICK_MS);
  }
  function stopTicking() {
    if (tickHandle) { clearInterval(tickHandle); tickHandle = null; }
  }

  const tracker = {
    /** Feed a 0–1 fraction straight from ApiClient's onProgress. If several
     * uploads are running at once (uploadMixed's images + docs requests),
     * combine them into one overall byte fraction before calling this —
     * see uploadMixed for that math. Automatically flips to the
     * "processing" phase once the fraction reaches 1.
     *
     * Deliberately does NOT call emit() on every invocation. This is fed
     * straight from xhr.upload.onprogress (lib/api-client.js's
     * #uploadForm) — a browser can fire that many times a second, and
     * uploadMixed above combines *two* concurrent xhr streams (images +
     * docs) into this one tracker, so the raw call rate here is bursty
     * and effectively unbounded. Every onUpdate call this drives a
     * caller's progress-bar width write (renderProgress in admin-page.js,
     * renderProgress in profile.js) — a real layout
     * recalculation each time, not a free operation. So this only ever
     * records the latest fraction; a person can't perceive updates
     * faster than the TICK_MS interval below anyway, and the first call
     * starts that same interval immediately (see startTicking() below)
     * so the uploading phase renders on the exact same steady cadence
     * the processing/estimate phase already used — no visible change in
     * responsiveness, just a bounded, predictable render rate instead of
     * "as fast as the network fires events." */
    onByteProgress(fraction) {
      if (phase !== 'uploading') return;
      hadUploadPhase = true;
      uploadFraction = Math.min(1, Math.max(0, fraction));
      if (!tickHandle) {
        startTicking();
        emit(); // paint immediately on the very first byte — don't leave the bar blank for up to one full TICK_MS
      }
      if (uploadFraction >= 1) tracker.beginProcessing();
    },
    /** For flows with no byte phase at all (Drive import sends file
     * references, not bytes) — call this right after the request starts
     * instead of onByteProgress. Since onByteProgress (and its
     * hadUploadPhase side effect) never ran, the processing estimate below
     * gets the *full* 0..PROCESSING_CAP_PERCENT range to climb through,
     * rather than leaving room for an upload segment that isn't happening. */
    beginProcessing() {
      if (phase === 'processing' || phase === 'done') return;
      phase = 'processing';
      processingStartedAt = Date.now();
      startTicking(); // safe even if onByteProgress above already started it — just resets the interval
      emit();
    },
    /** Call once the real response has come back successfully. */
    finish() {
      stopTicking();
      phase = 'done';
      emit();
    },
    /** Call on failure — stops the ticking estimate without emitting a
     * misleading final percentage; the caller's own catch block is
     * responsible for the error UI. */
    fail() {
      stopTicking();
      phase = 'error';
    },
    get elapsedMs() { return Date.now() - startedAt; },
  };
  return tracker;
}

/** "45s" under a minute, "3m 12s" at/above one — used anywhere elapsed/ETA
 * milliseconds need to become a label a person can read at a glance. */
export function formatDuration(ms) {
  if (ms == null || !Number.isFinite(ms)) return '';
  const totalSeconds = Math.max(0, Math.round(ms / 1000));
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}m ${seconds}s`;
}