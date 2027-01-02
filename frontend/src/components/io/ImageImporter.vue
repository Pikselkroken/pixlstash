<script setup>
import { nextTick, onBeforeUnmount, ref } from "vue";
import { API_BASE_URL, isReadOnly } from "../../utils/apiClient";
import { sleep } from "../../utils/utils";
import { useTasksStore } from "../../stores/useTasksStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useImportArrivalsStore } from "../../stores/useImportArrivalsStore";
import {
  cancelStaging,
  commitStaging,
  fetchStagingStatus,
  openStagingSession,
  stageFiles,
} from "../../api/pictureImport";
import {
  errorDetail,
  errorMessage,
  noServerAnswer,
} from "../../utils/apiError";
import { importRelativePath, isSupportedCaptionFile } from "../../utils/media";

// ── Async streaming-staging import (#459) ────────────────────────────────────
// This component owns the two-phase import over the finalised streaming-staging
// session contract. It renders nothing itself: what the user sees is the
// grid's arriving tiles (useImportArrivalsStore → ArrivingTiles, #2512) and,
// for anyone who navigates away, the Tasks-tab row, both live from the drop.
//   Phase A "staging / unsafe":  open a staging session, then STREAM the files
//     into it batch by batch, each with its arriving tile's key. A beforeunload
//     guard is armed (leaving now aborts the upload) and the band says so; its
//     Cancel (and the Tasks row's) discards the not-yet-committed session.
//   Safe transition:  once every byte is staged, commit hands off to a
//     background PictureImportTask; the guard drops and the tiles turn from
//     "uploading" to "checking".
//   Phase B "importing / safe":  polled BY staging id. Each file's outcome
//     (new / duplicate / scrapheaped / failed) marks its tile as it is
//     decided. Refresh is harmless. The grid refreshes off the backend's
//     CHANGED_PICTURES / PICTURE_IMPORTED WS broadcast (no results payload).
//   Scrapheap matches:  a staged file whose content matches a SOFT-DELETED
//     picture is reported in its own bucket. It is not imported again (that
//     would put a second copy of every scrapheaped picture back on disk); the
//     backend restores the picture instead, as one undoable operation.
// ALL import backend calls are isolated behind ../../api/pictureImport.js.
// The public API (startImport + the four emits) is unchanged so existing call
// sites keep working. Drop-target association (project / set / character) is
// passed through startImport options into openStagingSession and applied
// server-side on commit. There is no per-file results[] array - the grid
// refreshes off the WS broadcast, so import-finished carries counts but an
// empty results list. Media, .zip archives and .txt sidecars all stream.

const props = defineProps({
  backendUrl: { type: String, default: () => API_BASE_URL },
});

const emit = defineEmits([
  "import-started",
  "import-finished",
  "import-cancelled",
  "import-error",
]);

const tasksStore = useTasksStore();
const noticeStore = useNoticeStore();
const arrivals = useImportArrivalsStore();

function plural(count, word) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

/**
 * The completion headline, built from the buckets it actually names.
 *
 * The old line asked "did anything import?" and answered "All files were
 * duplicates", which became a lie the moment a third outcome existed: files
 * matching a picture in the Scrapheap are not duplicates: the import restored
 * them, and saying "duplicates" would hide that they are back.
 */
function summariseImport({ imported, duplicate, scrapheaped }) {
  const restored = `${plural(scrapheaped, "picture")} from the Scrapheap`;
  if (imported > 0)
    return scrapheaped > 0
      ? `Imported ${plural(imported, "image")}, restored ${restored}`
      : `Imported ${plural(imported, "image")}`;
  if (scrapheaped > 0) return `Restored ${restored}`;
  if (duplicate > 0) return "All files were duplicates";
  return "Nothing to import";
}

// Whole-flow gate (Phase A + Phase B) used for re-entrancy.
const importActive = ref(false);

const importProgress = ref(0);
const importTotal = ref(0);
const uploadBytesUploaded = ref(0);
const uploadBytesTotal = ref(0);
const importPhase = ref(""); // uploading | processing | done | duplicates | cancelled | error
const cancelImport = ref(false);
const currentImportController = ref(null);

// Unique id for the current import: its Tasks-tab row and its arriving group.
let importRunId = null;
// The current staging session id (Phase A/B backend handle), or null when idle.
let currentStagingId = null;
// True from the commit request on: the bytes are handed over, and a cancel
// asks the server to stop instead of aborting an upload.
let committing = false;
// The committed session (Phase B), which a cancel stops server-side.
let importingStagingId = null;
// A stop the server never got (no connection): the poll sends it again once
// the server answers.
let stopPending = false;
let hideTimerId = null;

// ── beforeunload guard (the hard backstop for the unsafe upload window) ───────
let guardArmed = false;
function beforeUnloadGuard(e) {
  // Standard pattern: preventDefault + assign returnValue makes the browser show
  // its native "leave site?" prompt. We only arm this WHILE uploading (Phase A).
  e.preventDefault();
  e.returnValue = "";
  return "";
}
function armGuard() {
  if (guardArmed || typeof window === "undefined") return;
  window.addEventListener("beforeunload", beforeUnloadGuard);
  guardArmed = true;
}
function disarmGuard() {
  if (!guardArmed || typeof window === "undefined") return;
  window.removeEventListener("beforeunload", beforeUnloadGuard);
  guardArmed = false;
}

const TERMINAL_IMPORT_PHASES = new Set([
  "done",
  "duplicates",
  "cancelled",
  "error",
]);

function clearHideTimer() {
  if (hideTimerId !== null) {
    clearTimeout(hideTimerId);
    hideTimerId = null;
  }
}

function finalizeCancelled() {
  clearHideTimer();
  disarmGuard();
  importPhase.value = "cancelled";
  importActive.value = false;
  cancelImport.value = false;
  currentImportController.value = null;
  if (importRunId) {
    tasksStore.clearImportRun(importRunId);
    tasksStore.unregisterImportAbort(importRunId);
    arrivals.dismiss(importRunId);
  }
  // Discard the not-yet-committed staging session (best-effort) so its streamed
  // files are cleaned up server-side.
  if (currentStagingId) {
    const stagingId = currentStagingId;
    currentStagingId = null;
    cancelStaging({ backendUrl: props.backendUrl, stagingId }).catch((err) => {
      console.warn("Failed to cancel staging session", stagingId, err);
    });
  }
  emit("import-cancelled");
}

function finalizeError(message) {
  clearHideTimer();
  disarmGuard();
  importPhase.value = "error";
  importActive.value = false;
  if (importRunId) {
    // The arriving band holds the reason until it is dismissed; the task row
    // is the record for anyone who has navigated away from the grid.
    arrivals.fail(importRunId, message);
    tasksStore.setImportRun(importRunId, {
      status: "failed",
      percent: 0,
      current: importProgress.value,
      total: importTotal.value,
      message: `Import failed: ${message}`,
      label: "Import failed",
    });
    const runId = importRunId;
    hideTimerId = setTimeout(() => {
      tasksStore.clearImportRun(runId);
      hideTimerId = null;
    }, 8000);
  }
  cancelImport.value = false;
  currentImportController.value = null;
  if (importRunId) tasksStore.unregisterImportAbort(importRunId);
  emit("import-error", { message });
}

// The single client-side abort path, shared by the arriving band's Cancel and
// the Tasks-tab cancel affordance (via tasksStore.abortImportRun → this handler,
// registered in startImport). It stops the in-flight upload by aborting the
// active request controller; the batch loop's cancel checks then unwind cleanly
// through finalizeCancelled (no error toast). Once committed, the import is a
// background server task: Cancel asks the server to stop it at its next file,
// it keeps the pictures already brought in, and the poll lands the run with the
// rest dropped. A cancel during the commit request is sent once it returns.
function handleCancelImport() {
  if (!importActive.value || cancelImport.value) return;
  cancelImport.value = true;
  if (committing) {
    arrivals.markStopping(importRunId);
    if (importingStagingId) stopCommittedImport(importingStagingId);
    return;
  }
  if (currentImportController.value) {
    try {
      currentImportController.value.abort();
    } catch (err) {
      console.warn("Failed to abort current import", err);
    }
  }
}

function stopCommittedImport(stagingId) {
  tasksStore.setImportRun(importRunId, {
    status: "running",
    percent: importTotal.value
      ? Math.min(100, (importProgress.value / importTotal.value) * 100)
      : 0,
    current: importProgress.value,
    total: importTotal.value,
    message: "Stopping - keeping what has arrived…",
    label: "Importing pictures",
  });
  // A refusal (409) means the commit is still being checked ("committing") or
  // the import had already finished. The stop is sent again once a poll reads
  // "importing", which a finished import never does, so the poll still lands
  // the run with whatever the server reports.
  cancelStaging({ backendUrl: props.backendUrl, stagingId }).catch((err) => {
    console.warn("Failed to stop the committed import", stagingId, err);
    // Only for the import still running: a stop for an earlier one that fails
    // late must not stop the next.
    const refused = err?.response?.status === 409;
    if ((noServerAnswer(err) || refused) && stagingId === importingStagingId) {
      stopPending = true;
    }
  });
}

function logImportTrace(message, details = null) {
  if (details !== null && details !== undefined) {
    console.info(`[IMPORT TRACE] ${message}`, details);
    return;
  }
  console.info(`[IMPORT TRACE] ${message}`);
}

// What a read check's race returns once its wait is over: a deadline or Cancel.
const READ_CHECK_STOPPED = Symbol("read-check-stopped");

const BATCH_MAX_FILES = 100;
// Below the 100 MB a proxy in front commonly allows per request (Cloudflare).
const BATCH_MAX_BYTES = 90_000_000;

/**
 * Where the batch that starts at `start` ends (exclusive). A file larger than
 * BATCH_MAX_BYTES goes alone.
 */
function batchEnd(files, start) {
  let bytes = files[start].size || 0;
  let end = start + 1;
  while (end < files.length && end - start < BATCH_MAX_FILES) {
    bytes += files[end].size || 0;
    if (bytes > BATCH_MAX_BYTES) break;
    end += 1;
  }
  return end;
}

/**
 * The positions in `batch` of the files the browser can no longer read: held
 * open by another program, moved or deleted since the drop, or at a Windows
 * path past 260 characters. One such file fails its whole upload request
 * without naming itself, so each file is read before its batch goes up. A
 * file Chromium reports as empty is read whole: a path it cannot reach comes
 * through as zero bytes, and only a whole read touches the disk.
 *
 * A read can hang, as on a network drive that went away, and a browser read
 * cannot be aborted. So a file with no answer by `deadlineMs` counts as
 * unreadable, and an abort of `signal` (Cancel) stops the wait at once.
 */
async function unreadablePositions(batch, signal, deadlineMs) {
  let deadline = null;
  const stop = new Promise((resolve) => {
    deadline = setTimeout(resolve, deadlineMs);
    signal.addEventListener("abort", resolve, { once: true });
  }).then(() => READ_CHECK_STOPPED);
  try {
    const positions = await Promise.all(
      batch.map(async (file, position) => {
        try {
          const read = (file.size ? file.slice(0, 1) : file).arrayBuffer();
          const answer = await Promise.race([read, stop]);
          if (answer !== READ_CHECK_STOPPED) return null;
          if (!signal.aborted) {
            console.warn(
              `[IMPORT] A dropped file gave no answer in ${deadlineMs}ms`,
              file.name,
            );
          }
          return position;
        } catch (error) {
          console.warn(
            "[IMPORT] Could not read a dropped file",
            file.name,
            error,
          );
          return position;
        }
      }),
    );
    return new Set(positions.filter((position) => position !== null));
  } finally {
    clearTimeout(deadline);
  }
}

async function startImport(files, options = {}) {
  if (!files || !files.length) return;
  if (importActive.value) {
    // Recover from a stale terminal state left by the previous run.
    if (TERMINAL_IMPORT_PHASES.has(importPhase.value)) {
      clearHideTimer();
      importActive.value = false;
    } else {
      // Said, not swallowed: this importer runs one import at a time, and a
      // server-side import can take minutes after the upload is done.
      console.info(
        "Import request ignored because another import is in progress.",
      );
      noticeStore.warning(
        "Another import is still running here. Drop these again when it finishes.",
        { key: "import-busy" },
      );
      return;
    }
  }

  clearHideTimer();
  cancelImport.value = false;
  currentStagingId = null;
  committing = false;
  importingStagingId = null;
  stopPending = false;
  // Drop any lingering handler from a previous run before minting a new id.
  if (importRunId) tasksStore.unregisterImportAbort(importRunId);
  importRunId = `import-${crypto?.randomUUID?.() ?? Date.now().toString(36)}`;
  const totalBytes = files.reduce((sum, f) => sum + (f.size || 0), 0);
  // The acknowledgement: the arriving tiles appear on the drop itself, from
  // the files the browser already holds, before anything is sent. Keys are
  // streamed beside each file so the server can name every outcome.
  const fileKeys = arrivals.begin(importRunId, files, {
    bytesTotal: totalBytes,
  });

  if (isReadOnly.value) {
    importActive.value = true;
    finalizeError("Importing is not available with a read-only token.");
    return;
  }

  // Make the (otherwise dead) import-abort subsystem live: register the real
  // client-side abort so tasksStore.abortImportRun(runId) actually stops the
  // in-flight upload. Unregistered
  // on every terminal path (finalizeCancelled / finalizeError / completion) and
  // on unmount.
  tasksStore.registerImportAbort(importRunId, () => handleCancelImport());
  importActive.value = true;
  importProgress.value = 0;
  importTotal.value = files.length;
  uploadBytesUploaded.value = 0;
  uploadBytesTotal.value = totalBytes;
  importPhase.value = "uploading";
  currentImportController.value = null;
  // Arm the unsafe-window guard: leaving/refreshing now aborts the upload.
  armGuard();
  // The Tasks row from the drop, not from the commit: it is the record for
  // anyone who leaves the grid, and while bytes are in flight it can cancel.
  // Reported on every whole percent, so a large batch moves the row while it
  // uploads rather than jumping at its end.
  let reportedPercent = -1;
  const reportUpload = () => {
    const percent = uploadBytesTotal.value
      ? Math.min(100, (uploadBytesUploaded.value / uploadBytesTotal.value) * 100)
      : 0;
    if (Math.floor(percent) === reportedPercent) return;
    reportedPercent = Math.floor(percent);
    tasksStore.setImportRun(importRunId, {
      status: "running",
      percent,
      current: 0,
      total: importTotal.value,
      message: window.pixlstashDesktop
        ? "Uploading"
        : "Uploading - keep this tab open",
      label: "Uploading pictures",
      abortable: true,
    });
  };
  reportUpload();
  emit("import-started", {
    fileCount: files.length,
    projectId: options.projectId ?? null,
  });

  logImportTrace("Import started", {
    fileCount: files.length,
    totalUploadBytes: uploadBytesTotal.value,
    projectId: options.projectId ?? null,
  });

  const MAX_RETRIES = 3;
  const MIN_TIMEOUT_MS = 60000;
  const TIMEOUT_PER_FILE_MS = 4000;
  const TIMEOUT_PER_MB_MS = 100;
  const NO_PROGRESS_ABORT_MS = 15000;
  const FIRST_BYTE_TIMEOUT_MS = 60000;
  const READ_CHECK_TIMEOUT_MS = 60000;
  const overrideTimeout =
    typeof options.timeoutMs === "number" && options.timeoutMs > 0
      ? options.timeoutMs
      : null;

  let uploadedBytesAccum = 0;
  let batchIndex = 0;

  try {
    // ── Phase A: open a staging session, then STREAM every batch into it. The
    // bytes are unsafe until commit - the beforeunload guard is armed. ──
    const session = await openStagingSession({
      backendUrl: props.backendUrl,
      projectId: options.projectId ?? null,
      setId: options.setId ?? null,
      characterId: options.characterId ?? null,
      // The server's file cap counts pictures and archives, not captions.
      totalFiles: files.filter((f) => !isSupportedCaptionFile(f)).length,
    });
    if (!session.stagingId) {
      finalizeError("Could not open an import staging session.");
      return;
    }
    currentStagingId = session.stagingId;

    for (let start = 0, end; start < files.length; start = end) {
      end = batchEnd(files, start);
      batchIndex += 1;
      if (cancelImport.value) {
        finalizeCancelled();
        return;
      }

      let batch = files.slice(start, end);
      let batchKeys = fileKeys.slice(start, end);
      // A file the browser cannot read is set aside by name, so it costs only
      // itself rather than the whole import. Cancel aborts this controller.
      const readCheck = new AbortController();
      currentImportController.value = readCheck;
      const unreadable = await unreadablePositions(
        batch,
        readCheck.signal,
        READ_CHECK_TIMEOUT_MS,
      );
      if (readCheck === currentImportController.value) {
        currentImportController.value = null;
      }
      if (cancelImport.value) {
        finalizeCancelled();
        return;
      }
      if (unreadable.size) {
        const lost = batch.filter((_, n) => unreadable.has(n));
        const lostBytes = lost.reduce((sum, f) => sum + (f.size || 0), 0);
        arrivals.markUnreadable(
          importRunId,
          batchKeys.filter((_, n) => unreadable.has(n)),
          lost,
        );
        uploadBytesTotal.value = Math.max(
          0,
          uploadBytesTotal.value - lostBytes,
        );
        batch = batch.filter((_, n) => !unreadable.has(n));
        batchKeys = batchKeys.filter((_, n) => !unreadable.has(n));
      }
      if (!batch.length) continue;
      // Where each file sat in the drop, so a caption tags only the picture in
      // its own folder.
      const batchRelpaths = batch.map(importRelativePath);
      const batchBytes = batch.reduce((sum, f) => sum + (f.size || 0), 0);
      const batchTimeoutMs =
        overrideTimeout ??
        Math.max(
          MIN_TIMEOUT_MS,
          batch.length * TIMEOUT_PER_FILE_MS,
          Math.ceil(batchBytes / (1024 * 1024)) * TIMEOUT_PER_MB_MS,
        );

      let ok = false;
      let lastError = null;

      for (let attempt = 1; attempt <= MAX_RETRIES; attempt++) {
        if (cancelImport.value) {
          finalizeCancelled();
          return;
        }

        const controller = new AbortController();
        currentImportController.value = controller;
        let firstProgressLogged = false;
        // Unset until the first byte goes out: until then the request may be
        // queued for one of the browser's six connections to this host, held
        // by slow reads, and FIRST_BYTE_TIMEOUT_MS bounds that wait.
        let lastProgressAt = null;
        let noProgressAbortFired = false;
        // True once the browser has sent the batch's last byte. From then on
        // the server is working (unpacking a 12 GB zip takes minutes) and no
        // progress events come, so silence is not a stall. Nor is a failure
        // worth a retry: the server may already have staged the files, and
        // sending them again stages every one twice.
        let bodySent = false;
        const noProgressTimer = setInterval(() => {
          if (cancelImport.value || bodySent) return;
          if (lastProgressAt === null) return;
          const elapsed = Date.now() - lastProgressAt;
          if (elapsed < NO_PROGRESS_ABORT_MS) return;
          noProgressAbortFired = true;
          console.warn(
            `[IMPORT] Aborting batch ${batchIndex} attempt ${attempt} due to no upload progress for ${elapsed}ms.`,
          );
          try {
            controller.abort("no-upload-progress");
          } catch {
            controller.abort();
          }
        }, 1000);
        const abortOnTimeout = () => {
          console.warn(
            `[IMPORT] Aborting batch ${batchIndex} after ${bodySent ? batchTimeoutMs : FIRST_BYTE_TIMEOUT_MS}ms timeout (attempt ${attempt}, bodySent=${bodySent}).`,
          );
          controller.abort();
        };
        let timeout = setTimeout(abortOnTimeout, FIRST_BYTE_TIMEOUT_MS);
        try {
          const stagedBatch = await stageFiles({
            backendUrl: props.backendUrl,
            stagingId: currentStagingId,
            files: batch,
            keys: batchKeys,
            relpaths: batchRelpaths,
            signal: controller.signal,
            // 0 = no axios timeout: the timer above is the only deadline, so
            // it can restart for the server's share of the work.
            timeoutMs: 0,
            onUploadProgress: (progressEvent) => {
              const loaded = progressEvent.loaded ?? 0;
              // While bytes move, only the no-progress watchdog decides: a
              // slow link still sending is not late.
              if (lastProgressAt === null) clearTimeout(timeout);
              lastProgressAt = Date.now();
              if (!firstProgressLogged) firstProgressLogged = true;
              // Without a total, the files' own bytes stand in for it (the
              // multipart framing past them is a few hundred bytes).
              const total =
                progressEvent.total > 0 ? progressEvent.total : batchBytes;
              if (!bodySent && loaded >= total) {
                bodySent = true;
                clearTimeout(timeout);
                timeout = setTimeout(abortOnTimeout, batchTimeoutMs);
              }
              uploadBytesUploaded.value = Math.min(
                uploadBytesTotal.value,
                uploadedBytesAccum + loaded,
              );
              arrivals.setBytesSent(importRunId, uploadBytesUploaded.value);
              reportUpload();
            },
          });
          arrivals.markSkipped(
            importRunId,
            batchKeys,
            batch,
            stagedBatch.skipped,
          );
          clearInterval(noProgressTimer);
          clearTimeout(timeout);
          if (controller === currentImportController.value) {
            currentImportController.value = null;
          }
          ok = true;
          break;
        } catch (err) {
          clearInterval(noProgressTimer);
          clearTimeout(timeout);
          if (controller === currentImportController.value) {
            currentImportController.value = null;
          }
          const isAbort =
            err?.name === "AbortError" || err?.code === "ERR_CANCELED";
          const isTimeout = err?.code === "ECONNABORTED";
          if (isAbort && cancelImport.value) {
            finalizeCancelled();
            return;
          }
          if (isAbort || isTimeout) {
            lastError = new Error(
              noProgressAbortFired
                ? "Copying the files in stalled (no progress)"
                : bodySent
                  ? "The server received the files but did not finish saving them in time"
                  : "Copying the files in timed out",
            );
            console.warn(
              `[IMPORT] Batch ${batchIndex} aborted (attempt ${attempt}). reason=${
                noProgressAbortFired
                  ? "no-progress"
                  : isTimeout
                    ? "timeout"
                    : "abort"
              }`,
            );
          } else {
            lastError = err;
            console.warn(
              `[IMPORT] Batch ${batchIndex} failed (attempt ${attempt}):`,
              err,
            );
          }
          // A refusal is the server's answer, and sending the batch again
          // gets the same one. 408 and 429 ask for a later try instead.
          const status = err?.response?.status;
          const refused =
            status >= 400 && status < 500 && status !== 408 && status !== 429;
          if (bodySent || refused) break;
          if (attempt < MAX_RETRIES) {
            await sleep(1000);
          }
        }
      }

      if (!ok) {
        // Discard the session, or a server still unpacking this batch would
        // go on filling it for nobody.
        const stagingId = currentStagingId;
        currentStagingId = null;
        cancelStaging({ backendUrl: props.backendUrl, stagingId }).catch((e) =>
          console.warn("Failed to cancel staging after upload error", e),
        );
        finalizeError(
          errorMessage(lastError, "The files could not be copied in."),
        );
        return;
      }

      uploadedBytesAccum += batchBytes;
      uploadBytesUploaded.value = uploadedBytesAccum;
      arrivals.setBytesSent(importRunId, uploadedBytesAccum);
      reportUpload();
      await nextTick();
    }

    if (cancelImport.value) {
      finalizeCancelled();
      return;
    }

    // All bytes are staged - commit the SAFE HANDOFF to the background import.
    // From here Cancel stops the server's import (handleCancelImport). The
    // leave guard stays armed until the commit returns:
    // closing the tab mid-commit would strand the staged session.
    uploadBytesUploaded.value = uploadBytesTotal.value;
    committing = true;
    arrivals.markChecking(importRunId);
    tasksStore.setImportRun(importRunId, {
      status: "running",
      percent: 0,
      current: 0,
      total: importTotal.value,
      message: "Handing over to the server…",
      label: "Importing pictures",
      abortable: true,
    });

    let commit = null;
    // Set when the commit got no answer. The server may have started the
    // import, and cancelling the session would stop it, so the first poll
    // past "committing" says which it was.
    let commitError = null;
    try {
      commit = await commitStaging({
        backendUrl: props.backendUrl,
        stagingId: currentStagingId,
      });
    } catch (err) {
      if (!noServerAnswer(err)) {
        // Commit is still inside the unsafe window. Surface the
        // reason (400 empty / face-worker-down, 409 committed, 507 disk) and
        // discard the session. A 409 means it is already handed off, so leave it.
        const detail =
          errorDetail(err) || err?.message || "Import commit failed.";
        const status = err?.response?.status;
        if (status !== 409 && currentStagingId) {
          const stagingId = currentStagingId;
          cancelStaging({ backendUrl: props.backendUrl, stagingId }).catch(
            (e) =>
              console.warn("Failed to cancel staging after commit error", e),
          );
        }
        currentStagingId = null;
        finalizeError(detail);
        return;
      }
      commitError = err;
      console.warn(
        "[IMPORT] No answer to the commit; asking the server whether the import started.",
        err,
      );
    }

    // The session is committed: a cancel now stops the server's import.
    disarmGuard();
    const stagingId = currentStagingId;
    currentStagingId = null;
    importingStagingId = stagingId;
    if (cancelImport.value) {
      if (commitError) stopPending = true;
      else stopCommittedImport(stagingId);
    }
    importTotal.value = commit?.stagedCount || files.length;
    importProgress.value = 0;

    // The safe transition: the bytes are on the server and leaving is harmless.
    importPhase.value = "processing";
    tasksStore.setImportRun(importRunId, {
      status: "running",
      percent: 0,
      current: 0,
      total: importTotal.value,
      message: "Queued on the server…",
      label: "Importing pictures",
      abortable: !cancelImport.value,
    });

    // ── Phase B: poll the staging session by id until the import is done. ──
    // No attempt cap: the server never reaps a session whose import is still
    // running, so "importing" is the truth however long it takes (a 3,000-file
    // zip runs well past ten minutes). A server that restarted has forgotten
    // the session and answers 404, and the poll throws. A poll that gets no
    // answer is sent again: the import goes on without the connection.
    const intervalMs = 1000;
    let finalStatus = null;
    let outcomesSeen = 0;
    // After a Cancel, nothing else can end the run while the server stays out
    // of reach, so MAX_RETRIES polls in a row with no answer end it here.
    let unansweredAfterCancel = 0;

    for (;;) {
      let st;
      try {
        st = await fetchStagingStatus({
          backendUrl: props.backendUrl,
          stagingId,
          outcomesFrom: outcomesSeen,
        });
      } catch (err) {
        // Cancel's stop discards the session of a lost commit that never
        // started, and the server then no longer knows it.
        if (cancelImport.value && commitError && err.response?.status === 404) {
          finalizeCancelled();
          return;
        }
        if (!noServerAnswer(err)) throw err;
        if (cancelImport.value) {
          unansweredAfterCancel += 1;
          if (unansweredAfterCancel >= MAX_RETRIES) throw err;
        }
        console.warn("[IMPORT] No answer to the status poll; retrying.", err);
        tasksStore.setImportRun(importRunId, {
          ...tasksStore.importRuns[importRunId],
          message: "Reconnecting to the server…",
        });
        await sleep(intervalMs);
        continue;
      }
      unansweredAfterCancel = 0;
      // The server's own stage: `st.stage` reads a reply with none, such as a
      // proxy's page, as "staging".
      if (commitError && st.raw.stage === "staging") {
        // The commit that got no answer never started: discard the session,
        // as a refused commit does.
        cancelStaging({ backendUrl: props.backendUrl, stagingId }).catch((e) =>
          console.warn("Failed to cancel staging after commit error", e),
        );
        if (cancelImport.value) finalizeCancelled();
        else
          finalizeError(
            st.error || errorMessage(commitError, "Import commit failed."),
          );
        return;
      }
      // Past "committing" the commit has started. A refused commit goes back
      // from "committing" to "staging", so that stage settles nothing.
      if (commitError && st.raw.stage && st.raw.stage !== "committing") {
        commitError = null;
      }
      if (stopPending && st.stage === "importing") {
        stopPending = false;
        stopCommittedImport(stagingId);
      }
      outcomesSeen += st.outcomes.length;
      arrivals.applyOutcomes(importRunId, st.outcomes);

      const total = st.total || importTotal.value || files.length;
      const processed = Math.min(st.processed, total);
      importProgress.value = processed;
      importTotal.value = Math.max(importTotal.value, total);
      arrivals.setProgress(importRunId, processed, total);

      const pct = importTotal.value
        ? Math.min(100, (processed / importTotal.value) * 100)
        : 0;
      const stopping = cancelImport.value;
      tasksStore.setImportRun(importRunId, {
        status: "running",
        percent: pct,
        current: processed,
        total: importTotal.value,
        message: stopping
          ? "Stopping - keeping what has arrived…"
          : st.stage === "importing"
            ? "Checking for duplicates…"
            : "Queued on the server…",
        label: "Importing pictures",
        abortable: !stopping,
      });

      if (st.stage === "completed") {
        finalStatus = st;
        break;
      }
      if (st.stage === "failed") {
        throw new Error(st.error || "Import failed");
      }
      if (st.stage === "cancelled") {
        // A cancel from here lands as "completed" with what arrived; this is
        // the task cancelled some other way (the runner stopping).
        finalizeCancelled();
        return;
      }

      await sleep(intervalMs);
    }

    // Summarise from the terminal status. There is no per-file results[] - the
    // grid reconciles the new pictures off the backend's CHANGED_PICTURES /
    // PICTURE_IMPORTED WebSocket broadcast, which the grid already consumes.
    const importedCount = finalStatus.importedCount ?? 0;
    const duplicateCount = finalStatus.duplicateCount ?? 0;
    // The third bucket: content that matched a picture in the Scrapheap. Not
    // imported again (that would put a second copy back on disk); the backend
    // restored the picture instead.
    const scrapheapedCount = finalStatus.scrapheapedCount ?? 0;
    const scrapheapedPictureIds = finalStatus.scrapheapedPictureIds ?? [];

    // Files a stopped import never reached: not in the library, so dropped.
    const cancelledCount = finalStatus.cancelledCount ?? 0;

    importPhase.value = importedCount === 0 ? "duplicates" : "done";
    arrivals.land(importRunId, { cancelled: cancelledCount });
    importTotal.value = Math.max(importTotal.value, files.length);
    importProgress.value = importTotal.value;
    currentImportController.value = null;
    cancelImport.value = false;
    importActive.value = false;

    // Punctuate completion on the task row, then let it leave the list.
    tasksStore.setImportRun(importRunId, {
      status: "completed",
      percent: 100,
      current: importTotal.value,
      total: importTotal.value,
      message: `${cancelledCount ? "Stopped. " : ""}${summariseImport({
        imported: importedCount,
        duplicate: duplicateCount,
        // Per picture, and only what the server actually restored.
        scrapheaped: scrapheapedPictureIds.length,
      })}`,
      label: "Importing pictures",
    });
    const finishedRunId = importRunId;
    tasksStore.unregisterImportAbort(finishedRunId);
    setTimeout(() => tasksStore.clearImportRun(finishedRunId), 2600);

    // The public emit contract is unchanged, but the streaming-staging contract
    // returns no per-file results - the grid refreshes off the WS broadcast, so
    // `results` is empty. (Consumers that relied on results[].picture_id, e.g.
    // SideBar drop-to-set/character association, no longer receive ids here.)
    emit("import-finished", {
      importedCount,
      total: importTotal.value,
      phase: importPhase.value,
      results: [],
    });
    logImportTrace("Import finished", {
      importedCount,
      duplicateCount,
      scrapheapedCount,
      scrapheapedPictureIds,
      phase: importPhase.value,
    });
  } catch (error) {
    // The server's reason first: opening the session onto a locked set answers
    // 409 with why, and axios's own message says only the status code.
    const message = errorMessage(error, String(error));
    finalizeError(message);
    logImportTrace("Import failed", { message });
  }
}

// A run outlives the grid (leaving for another view unmounts it), so its Tasks
// row keeps Cancel, and an upload its leave-page guard: every way a run ends
// takes both down.
onBeforeUnmount(clearHideTimer);

defineExpose({ startImport });

// Nothing of its own to draw: the grid's ArrivingTiles and the Tasks-tab row
// show the import (#2512).
defineOptions({ render: () => null });
</script>
