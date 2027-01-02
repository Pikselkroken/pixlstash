// useImportArrivalsStore.js - the pictures an import is bringing in (#2512).
//
// A drop or an Import shows up at once as a group of "arriving" tiles at the
// top of the grid, drawn from the dropped files themselves, and each tile
// carries what is happening to its file: uploading, being checked, already in
// the library, not supported, landed. The importer (ImageImporter) writes
// here; the grid's ArrivingTiles reads it. Two importers exist (the grid's
// and the sidebar's), so the state lives in a store rather than in either.
//
// Tile states:
//   uploading   bytes still going up (the run's whole upload window)
//   checking    staged; the server has not decided this file yet
//   new         checked, not in the library - imported when the run commits
//   landed      the run committed and this file is now a picture
//   duplicate   already in the library (`pictureId` names the match if known)
//   scrapheaped matched a picture in the Scrapheap, which the import restores
//               (`pictureId` names it)
//   unsupported refused by name before upload, or by the server's staging as
//               not a picture or video
//   failed      the browser or the server could not read it (an empty file
//               included, with `reason: "empty"`), or the server could not
//               ingest it
//
// A run cancelled while it is being checked (`stopping`) keeps what the server
// already brought in; the files it never reached leave the group at landing.

import { defineStore } from "pinia";
import { onScopeDispose, reactive } from "vue";
import { onSessionReset } from "../utils/apiClient";
import { isSupportedImportFile } from "../utils/media";

const IMAGE_EXT = /\.(jpe?g|png|webp|gif|bmp|avif)$/i;
const VIDEO_EXT = /\.(mp4|webm|mov|avi|mkv)$/i;
const ARCHIVE_EXT = /\.zip$/i;
const CAPTION_EXT = /\.txt$/i;

let keySeq = 0;

function tileKind(name) {
  if (IMAGE_EXT.test(name)) return "image";
  if (VIDEO_EXT.test(name)) return "video";
  if (ARCHIVE_EXT.test(name)) return "archive";
  return "other";
}

function previewUrlFor(file, kind) {
  // Only formats an <img> can draw. HEIC/TIFF and video get a named surface
  // tile; the browser would fail to decode them anyway.
  if (kind !== "image" || typeof URL?.createObjectURL !== "function") {
    return null;
  }
  try {
    return URL.createObjectURL(file);
  } catch (error) {
    console.warn("Could not preview a dropped file", file?.name, error);
    return null;
  }
}

function emptyCounts() {
  return {
    added: 0,
    duplicate: 0,
    scrapheaped: 0,
    unsupported: 0,
    failed: 0,
    cancelled: 0,
  };
}

export const useImportArrivalsStore = defineStore("importArrivals", () => {
  /** Newest first. One entry per import still on screen. */
  const runs = reactive([]);
  /**
   * A drop is being read (a folder walk) before any import has started, and
   * the dropped files it already knows are refused by name, held for the run
   * the drop starts.
   */
  const reading = reactive({ active: false, refused: [] });

  function runById(runId) {
    return runs.find((run) => run.id === runId) || null;
  }

  function revoke(run) {
    for (const tile of run.tiles) {
      if (tile.previewUrl) URL.revokeObjectURL(tile.previewUrl);
    }
  }

  function remove(runId) {
    const index = runs.findIndex((run) => run.id === runId);
    if (index < 0) return;
    revoke(runs[index]);
    runs.splice(index, 1);
  }

  /**
   * Start a run with a tile per picture file. Returns one key per entry of
   * `files`, in order, to stream beside each file; caption sidecars get a key
   * but no tile, since they are not pictures.
   *
   * The new run replaces any finished one's receipt rather than stacking a
   * second group under it; a run still in flight (the other importer's) stays.
   */
  function begin(runId, files, { bytesTotal = 0 } = {}) {
    remove(runId);
    dismissFinished();
    const unsupported = reading.refused;
    reading.active = false;
    reading.refused = [];
    const keys = [];
    const tiles = [];
    for (const file of files) {
      const key = `${runId}:${keySeq++}`;
      keys.push(key);
      if (CAPTION_EXT.test(file.name)) continue;
      const kind = tileKind(file.name);
      tiles.push({
        key,
        name: file.name,
        kind,
        previewUrl: previewUrlFor(file, kind),
        state: "uploading",
        pictureId: null,
      });
    }
    // Refused by name before a byte was sent; shown so the drop is accounted
    // for, never streamed.
    const refused = unsupported.filter((file) => !isSupportedImportFile(file));
    for (const file of refused) {
      tiles.push({
        key: `${runId}:${keySeq++}`,
        name: file.name,
        kind: "other",
        previewUrl: null,
        state: "unsupported",
        pictureId: null,
      });
    }
    const counts = emptyCounts();
    counts.unsupported = refused.length;
    runs.unshift({
      id: runId,
      stage: "uploading",
      bytesTotal,
      bytesSent: 0,
      checked: 0,
      total: tiles.length - refused.length,
      error: null,
      stopping: false,
      counts,
      tiles,
    });
    return keys;
  }

  function setBytesSent(runId, bytes) {
    const run = runById(runId);
    if (run) run.bytesSent = bytes;
  }

  /**
   * The server refused these files at staging, each `{key, reason}`. The tile
   * says the server's reason: an empty or unreadable file could not be read,
   * anything else is not supported. An empty file keeps `reason: "empty"` so
   * its tile can say "Empty file"; it still counts as could not be read. A
   * zip the session stopped unpacking is left to the cancel.
   */
  function markSkipped(runId, refused) {
    const run = runById(runId);
    if (!run || !refused?.length) return;
    const byKey = new Map(run.tiles.map((tile) => [tile.key, tile]));
    for (const { key, reason } of refused) {
      const tile = byKey.get(key);
      if (!tile || tile.state !== "uploading" || reason === "cancelled") {
        continue;
      }
      const state =
        reason === "empty" || reason === "unreadable" ? "failed" : "unsupported";
      tile.state = state;
      if (reason === "empty") tile.reason = "empty";
      run.counts[state] += 1;
      run.total = Math.max(0, run.total - 1);
    }
  }

  /**
   * The browser could not read these files, so they are not sent: locked by
   * another program, gone since the drop, or out of its reach. Their bytes no
   * longer count toward the upload. A caption has no tile, so it gets one
   * here: its picture lands without its tags, and the receipt has to say so.
   */
  function markUnreadable(runId, keys, files) {
    const run = runById(runId);
    if (!run) return;
    const bytes = files.reduce((sum, file) => sum + (file.size || 0), 0);
    run.bytesTotal = Math.max(0, run.bytesTotal - bytes);
    files.forEach((file, index) => {
      const tile = run.tiles.find((t) => t.key === keys[index]);
      if (!tile) {
        run.tiles.push({
          key: keys[index],
          name: file.name,
          kind: "other",
          previewUrl: null,
          state: "failed",
          pictureId: null,
        });
        run.counts.failed += 1;
        return;
      }
      if (tile.state !== "uploading") return;
      tile.state = "failed";
      run.counts.failed += 1;
      run.total = Math.max(0, run.total - 1);
    });
  }

  /** Every byte is staged and handed off: what is left is being checked. */
  function markChecking(runId) {
    const run = runById(runId);
    if (!run) return;
    run.stage = "checking";
    run.bytesSent = run.bytesTotal;
    for (const tile of run.tiles) {
      if (tile.state === "uploading") tile.state = "checking";
    }
  }

  /**
   * The server's own progress. Not a count of outcomes: a zip is one tile and
   * many staged files, so only the server knows what "of how many" means.
   */
  function setProgress(runId, processed, total) {
    const run = runById(runId);
    if (!run) return;
    run.checked = processed;
    run.total = total;
  }

  /**
   * Apply the server's per-file outcomes. A zip's entries all carry the zip's
   * key, so its one tile settles on the best thing that happened inside it.
   */
  function applyOutcomes(runId, outcomes) {
    const run = runById(runId);
    if (!run || !outcomes?.length) return;
    const byKey = new Map(run.tiles.map((tile) => [tile.key, tile]));
    for (const { key, outcome, picture_id: pictureId } of outcomes) {
      if (outcome === "new") run.counts.added += 1;
      else if (outcome === "duplicate") run.counts.duplicate += 1;
      else if (outcome === "scrapheaped") run.counts.scrapheaped += 1;
      else run.counts.failed += 1;
      const tile = byKey.get(key);
      if (!tile || tile.state === "new") continue;
      tile.state = outcome === "failed" ? "failed" : outcome;
      tile.pictureId = pictureId ?? null;
    }
  }

  /** A cancel was sent after the handoff: the server stops at its next file. */
  function markStopping(runId) {
    const run = runById(runId);
    if (run) run.stopping = true;
  }

  /**
   * The run committed: what was new is now in the library. `cancelled` counts
   * the files a stopped run never reached; their tiles leave the group.
   */
  function land(runId, { cancelled = 0 } = {}) {
    const run = runById(runId);
    if (!run) return;
    run.stage = "landed";
    run.stopping = false;
    run.counts.cancelled = cancelled;
    if (cancelled) {
      // Undecided means never reached, so these are not in the library.
      const reached = run.tiles.filter((tile) => tile.state !== "checking");
      for (const tile of run.tiles) {
        if (tile.state === "checking" && tile.previewUrl) {
          URL.revokeObjectURL(tile.previewUrl);
        }
      }
      run.tiles.splice(0, run.tiles.length, ...reached);
    }
    for (const tile of run.tiles) {
      if (tile.state === "new") tile.state = "landed";
      // Never decided (an older backend sends no outcomes): the totals are
      // the truth, so the tile stops claiming it is still being checked.
      else if (tile.state === "checking") tile.state = "landed";
    }
  }

  function fail(runId, message) {
    const run = runById(runId);
    if (!run) return;
    run.stage = "error";
    run.error = message;
  }

  /** A drop landed; `refused` are its files already refused by name. */
  function beginReading(refused = []) {
    reading.active = true;
    reading.refused = refused;
  }

  function endReading() {
    reading.active = false;
    reading.refused = [];
  }

  /** Done, or a cancel: the group leaves and the grid keeps the pictures. */
  function dismiss(runId) {
    remove(runId);
  }

  /**
   * The receipt stays until Done, the next navigation, the next import, or
   * the grid's countdown (ArrivingTiles) runs out.
   */
  function dismissFinished() {
    for (const run of [...runs]) {
      if (run.stage === "landed" || run.stage === "error") remove(run.id);
    }
  }

  // A tile names the picture it matched: the next credential may not see it.
  const unsubscribeSessionReset = onSessionReset(() => {
    for (const run of [...runs]) remove(run.id);
    endReading();
  });
  onScopeDispose(() => unsubscribeSessionReset());

  return {
    runs,
    reading,
    begin,
    setBytesSent,
    markSkipped,
    markUnreadable,
    markChecking,
    markStopping,
    setProgress,
    applyOutcomes,
    land,
    fail,
    beginReading,
    endReading,
    dismiss,
    dismissFinished,
  };
});
