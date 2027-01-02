import { onUnmounted, watch } from "vue";
import {
  API_BASE_URL,
  appendShareToken,
  bootEpoch,
  checkSession,
  isReadOnly,
  toBackendWebSocketUrl,
} from "../utils/apiClient";
import { useGridRealtimeSync } from "./useGridRealtimeSync";
import { useWsStore } from "../stores/useWsStore";
import { useGridStore } from "../stores/useGridStore";
import { useSortStore } from "../stores/useSortStore";
import { useFilterStore } from "../stores/useFilterStore";
import { useProjectStore } from "../stores/useProjectStore";
import { useSelectionStore } from "../stores/useSelectionStore";
import { useSearchStore } from "../stores/useSearchStore";
import { UNASSIGNED_PICTURES_ID } from "../stores/useViewStore";
import { useOperationStore } from "../stores/useOperationStore";
import { useSnapshotsStore } from "../stores/useSnapshotsStore";
import { useDedupStore } from "../stores/useDedupStore";
import { useMovesStore } from "../stores/useMovesStore";
import { useImportFoldersStore } from "../stores/useImportFoldersStore";
import { useInboxStore } from "../stores/useInboxStore";
import { useReviewSessionsStore } from "../stores/useReviewSessionsStore";
import { useNoticeStore } from "../stores/useNoticeStore";
import { useTasksStore } from "../stores/useTasksStore";
import { useWorkflowsStore } from "../stores/useWorkflowsStore";
import { patchWorkflowCard } from "../api/workflows";
import { useModelFoldersStore } from "../stores/useModelFoldersStore";
import { useModelShelfStore } from "../stores/useModelShelfStore";
import { useWorkflowTemplatesStore } from "../stores/useWorkflowTemplatesStore";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";
import { useFilterListsStore } from "../stores/useFilterListsStore";
import { SKIN_DETAIL_CHANGED_EVENT } from "./useSkinDetail";
import {
  isFullRestoreRequestInFlight,
  markFullRestoreSocketClosed,
  prepareForFullRestoreTransition,
  reloadAfterFullRestore,
} from "../utils/fullRestoreTransition";

const BACKEND_URL = API_BASE_URL;

// Coalescing window for incoming grid-driving WS events. A burst of foreign
// events accumulates over this window and applies once per category instead of
// one fetch-and-rebuild per event.
const GRID_WS_COALESCE_MS = 200;

// The close reasons the server gives code 1012 (Service Restart): a library
// switch, the full-restore barrier, and a socket that fell behind and was not
// sent an event. uvicorn sends a bare 1012 on every graceful shutdown, so a
// 1012 without one of these is a server going away.
const LIBRARY_SWITCH_CLOSE_REASON = "Library switched";
const FULL_RESTORE_CLOSE_REASON = "Database restore in progress";
const MISSED_UPDATES_CLOSE_REASON = "Missed updates";

/** The reasons the server gives when it closes a socket for its credential. */
const CREDENTIAL_CLOSE_REASONS = new Set(["Credential ended", "Token expired"]);

/**
 * Apply the server's WebSocket close contract.
 *
 * Code 1012 with the switch reason is not a transient disconnect: every id and
 * store value in this SPA belongs to the retired library, so reload the
 * document instead of reconnecting the socket underneath stale client state.
 *
 * Code 1008 with one of the credential reasons means the session or token
 * that opened the socket no longer admits it. The session check decides what
 * follows: an ended session signs the tab out (`checkSession` clears
 * `isAuthenticated`, which shows the sign-in screen), and any other answer
 * reconnects, since the cookie may be a newer sign-in from another tab.
 */
export function handleUpdatesSocketClose(event, { reload, reconnect }) {
  if (event?.code === 1012 && event?.reason === LIBRARY_SWITCH_CLOSE_REASON) {
    reload();
    return;
  }
  if (event?.code === 1008 && CREDENTIAL_CLOSE_REASONS.has(event?.reason)) {
    checkSession().then(({ status }) => {
      if (status !== "invalid") reconnect();
    });
    return;
  }
  reconnect();
}

/** Coalescing key for the GPU-memory notice: one card, updated in place, so a
 *  retry sequence reads as one event rather than three stacked warnings. */
export const VRAM_OOM_NOTICE_KEY = "vram-oom";

// How long a "retrying" card stays up. Stated explicitly rather than left to
// the level default (6 s), which is shorter than the backend's pause between
// attempts - the card would expire and the next frame would open a NEW one, so
// the key would coalesce nothing and the user would get a flicker of three
// separate warnings. This has to outlive `TaskRunner.VRAM_OOM_RETRY_PAUSE_S`.
const VRAM_OOM_RETRY_NOTICE_MS = 15000;

// Why the card names another program: the app's own models are sized against
// the configured budget, so the usual reason there is suddenly no room is
// something else on the card - a ComfyUI run, a game, another app's model. That
// is also the one thing the person reading the toast can act on.
const VRAM_CULPRIT = "another program is probably holding the card";

/**
 * The card shown while a GPU task is fighting for VRAM, in its four states.
 *
 * @param {object} payload - the `vram_oom` event.
 * @param {number} payload.attempt - the attempt this frame is about (1-based).
 * @param {number} payload.max_attempts - attempts the task gets in total.
 * @param {boolean} payload.gave_up - the retry sequence ended without the work.
 * @param {boolean} payload.recovered - a later attempt succeeded.
 * @param {Array<{name: string, used_mb: number}>} [payload.other_processes] -
 *   the other processes on the card, largest first, when nvidia-smi could
 *   say; the first one is named in place of the generic guess.
 * @returns {{level: string, text: string, timeout: number|undefined}}
 */
export function vramOomNotice({
  attempt,
  max_attempts: max,
  gave_up,
  recovered,
  other_processes: others = [],
}) {
  const used = Number(attempt) || 0;
  const total = Number(max) || 0;
  // Named when the backend could see it, guessed when it could not.
  const top = Array.isArray(others) && others.length ? others[0] : null;
  const culprit = top
    ? `${top.name} is holding ${(Number(top.used_mb) / 1024).toFixed(1)} GB of the card`
    : VRAM_CULPRIT;
  if (recovered) {
    return {
      level: "success",
      text: `GPU memory freed up - the work finished on attempt ${used} of ${total}.`,
      timeout: undefined,
    };
  }
  if (gave_up) {
    // Only an exhausted sequence can promise the two things below. A sequence
    // that ended early - the task died of something else, or the app is
    // shutting down - says what happened and promises nothing.
    const text =
      used >= total
        ? `Ran out of GPU memory after ${total} attempts - ${culprit}. Nothing was changed; this work will be tried again later.`
        : `Ran out of GPU memory, and the work stopped on attempt ${used} of ${total}.`;
    return { level: "warning", text, timeout: undefined };
  }
  return {
    level: "warning",
    text: `Ran out of GPU memory - ${culprit}. Retrying - attempt ${used} of ${total} used.`,
    timeout: VRAM_OOM_RETRY_NOTICE_MS,
  };
}

/**
 * The live-updates channel: the /updates WebSocket, the filter handshake that
 * tells the backend which events this client cares about, and the reconnect
 * loop.
 *
 * Applying an event to the grid is useGridRealtimeSync's job; this composable
 * owns the socket around it, and hands it an imperative grid surface plus the
 * coalescing scheduler.
 *
 * @param {object} deps
 * @param {import("vue").Ref} deps.gridContainer - the grid's template ref.
 * @param {Function} deps.refreshSidebar
 * @param {Function} deps.refreshSidebarDebounced
 * @param {Function} deps.refreshSidebarPicturesDebounced
 * @param {() => void} [deps.onCharactersChanged] - a person's pictures or
 *   faces changed: the Studio re-reads its cast cards.
 * @param {(modelId: number) => void} [deps.openModel] - opens the shelf on that
 *   model, the "Show" of the notice a Downloads arrival raises.
 */
export function useUpdatesSocket({
  gridContainer,
  refreshSidebar,
  refreshSidebarDebounced,
  refreshSidebarPicturesDebounced,
  onCharactersChanged,
  openModel,
}) {
  const wsStore = useWsStore();
  const tasksStore = useTasksStore();
  const gridStore = useGridStore();
  const sortStore = useSortStore();
  const filterStore = useFilterStore();
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const searchStore = useSearchStore();
  const operationStore = useOperationStore();
  const snapshotsStore = useSnapshotsStore();
  const dedupStore = useDedupStore();
  const movesStore = useMovesStore();
  const importFoldersStore = useImportFoldersStore();
  const inboxStore = useInboxStore();
  const reviewSessionsStore = useReviewSessionsStore();
  const noticeStore = useNoticeStore();
  const workflowsStore = useWorkflowsStore();
  const modelShelfStore = useModelShelfStore();
  const filterListsStore = useFilterListsStore();

  let updatesSocket = null;
  let updatesReconnectTimer = null;
  let reconnectEnabled = false;
  let gridWsCoalesceTimer = null;
  let fullRestorePending = false;
  // The server's epoch from this tab's first socket. Each socket opens with a
  // `connected` frame carrying the current one, which a library switch or a
  // full restore replaces.
  let epoch = null;
  // "A sidebar strip a few seconds after the moves stop" (release plan §4
  // Phase 5): reorganising a folder queues one EXTERNAL_MOVES_PENDING event
  // per scan, and a scan runs once per batch rather than once per file, but
  // this debounce is what keeps a burst of scans (several reference folders
  // settling around the same time) from re-fetching the queue once per event.
  let externalMovesPendingTimer = null;
  const EXTERNAL_MOVES_PENDING_DEBOUNCE_MS = 3000;
  let workflowsChangedTimer = null;
  let pendingWorkflowsChange = null;
  const WORKFLOWS_CHANGED_DEBOUNCE_MS = 1000;
  let fullRestoreTransitioning = false;

  // --- WebSocket ---
  // Event types that can carry a recorded operation (the reversible metadata
  // facets of backend_architecture.md §21). `picture_imported` is deliberately
  // absent: imports are not undoable in v1.9, so they never appear in the stack.
  const OPERATION_BEARING_EVENTS = new Set([
    "pictures_changed",
    "tags_changed",
    "characters_changed",
    "descriptions_changed",
  ]);

  function buildUpdatesSocketUrl() {
    if (!BACKEND_URL) return "";
    // The backend authenticates the WebSocket handshake (the HTTP auth
    // middleware does not cover WebSockets). A full session authenticates via
    // the same-origin session cookie; a share/read-only session has no cookie,
    // so append its READ token as ?token= the same way HTTP requests do.
    return appendShareToken(toBackendWebSocketUrl(`${BACKEND_URL}/ws/updates`));
  }

  // A `pictures_changed` event may carry a `fields` list naming the columns that
  // changed. When every changed field is invisible to the current sort + active
  // filters (e.g. a background `smart_score` recompute while sorting by date),
  // the grid/sidebar don't need to react at all. An event with no `fields`
  // (user edits, imports, plugin output, …) is treated as "unknown" and always
  // refreshes, preserving the previous behaviour.
  function pictureChangeFieldAffectsView(field) {
    if (field === "smart_score") {
      return (
        sortStore.selectedSort === "SMART_SCORE" ||
        filterStore.smartScoreBucketFilter != null
      );
    }
    // Detections are an opt-in overlay layer, never a sort/filter field, so a
    // detection change never affects grid membership or order - don't reload or
    // raise the "view changed" pill for it.
    if (field === "detections") return false;
    // Neither does a rotate: `pixels` means the file's own bytes changed (an
    // in-place rotate, or an undo/redo of one). The card renders differently but
    // does not move - no sort reads orientation, and no filter selects on it -
    // so reloading the grid or raising the "view changed" pill would both be
    // wrong for what is really a repaint of one tile.
    if (field === "pixels") return false;
    // `orientation` rides with `pixels` when that rewrite was a TURN. Same
    // reasoning: no sort reads it and no filter selects on it.
    if (field === "orientation") return false;
    // Text read from a picture (OCR) is shown only in the lightbox's Text tab.
    // A text search reads it, but the results are fetched once per query, so
    // a re-read must not reload the grid or raise the "view changed" pill.
    if (field === "ocr_text") return false;
    // A stack's own order. No sort reads it and no filter selects on it; which
    // member a closed stack shows is the stack branch's to repair (#4015).
    if (field === "stack_position") return false;
    // Where the file lives. Only a folder view selects on it; anywhere else a
    // moved file is the same card in the same place. A layout move of a fresh
    // workflow output arrives with no origin, so treating this as "unknown"
    // raised the "view changed externally" pill after every run.
    if (field === "file_path") {
      const folder = selectionStore.selectedFolderFilter;
      return folder?.pathPrefix != null || folder?.referenceFolderId != null;
    }
    // Unknown field → assume it can affect the view, so refresh to be safe.
    return true;
  }

  function pictureChangeAffectsView(fields) {
    if (!Array.isArray(fields) || fields.length === 0) return true;
    return fields.some(pictureChangeFieldAffectsView);
  }

  // True when a rating, a heart or a face changed elsewhere can move a card in
  // this view, or take one in or out. Those edits name no field.
  function viewReadsRatingOrFaces() {
    return (
      sortStore.selectedSort === "SCORE" ||
      sortStore.selectedSort === "CHARACTER_LIKENESS" ||
      filterStore.minScoreFilter != null ||
      filterStore.maxScoreFilter != null ||
      filterStore.unscoredOnlyFilter ||
      filterStore.favouriteOnlyFilter ||
      filterStore.faceBboxFilter != null ||
      filterStore.noCharacterFilter
    );
  }

  // True when the view picks its pictures by what `fields` names: their sets
  // (`set_ids`), their projects (`project_ids`) or their people
  // (`character_ids`). Unassigned and the Inbox leave out every picture that
  // is in a set or has a person.
  function viewSelectsOnMembership(fields) {
    if (
      fields.includes("project_ids") &&
      projectStore.projectViewMode === "project"
    ) {
      return true;
    }
    const inSet = fields.includes("set_ids");
    const hasPerson = fields.includes("character_ids");
    if (
      (inSet || hasPerson) &&
      (String(selectionStore.selectedCharacter) === UNASSIGNED_PICTURES_ID ||
        !!selectionStore.selectedFolderFilter?.inbox)
    ) {
      return true;
    }
    return (
      (inSet &&
        (selectionStore.selectedSet != null ||
          selectionStore.selectedSetIds.length > 0 ||
          filterStore.noSetFilter)) ||
      (hasPerson && selectionStore.selectedCharacterIds.length > 0)
    );
  }

  function sendUpdatesFilters() {
    if (!updatesSocket) return;
    if (updatesSocket.readyState !== WebSocket.OPEN) return;
    updatesSocket.send(
      JSON.stringify({
        type: "set_filters",
        client_id: wsStore.clientId,
        selected_character: selectionStore.selectedCharacter,
        selected_set: selectionStore.selectedSet,
        selected_sets: selectionStore.selectedSetIds,
        search_query: searchStore.searchQuery,
      }),
    );
  }

  // Imperative grid API surface used by the realtime-sync composable. Each method
  // delegates to the ImageGrid template-ref's defineExpose'd methods (Tier-3
  // imperative API), no-oping safely if the grid isn't mounted yet.
  const gridApi = {
    insertGridImagesById: (ids, options) =>
      gridContainer.value?.insertGridImagesById?.(ids, options),
    refreshGridImage: (id) => gridContainer.value?.refreshGridImage?.(id),
    refreshStackFacets: (ids) => gridContainer.value?.refreshStackFacets?.(ids),
    refreshSetIds: (ids) => gridContainer.value?.refreshSetIds?.(ids),
    applyRotatedCards: (ids) => gridContainer.value?.applyRotatedCards?.(ids),
    hasPendingGridImages: () =>
      gridContainer.value?.hasPendingGridImages?.() === true,
    refreshSmartScoreForImage: (id) =>
      gridContainer.value?.refreshSmartScoreForImage?.(id),
    refetchInPlace: () => gridContainer.value?.refetchInPlace?.(),
    removeImagesById: (ids) => gridContainer.value?.removeImagesById?.(ids),
    isImagesLoading: () => gridContainer.value?.isImagesLoading?.() ?? false,
    isSearchResultsActive: () =>
      gridContainer.value?.isSearchResultsActive?.() ?? false,
    isLightboxOpen: () => gridContainer.value?.isLightboxOpen?.() ?? false,
    markLightboxDeferredRefresh: () =>
      gridContainer.value?.markLightboxDeferredRefresh?.(),
    isScrapheapView: () => gridContainer.value?.isScrapheapView?.() ?? false,
    leaveDeletedLightboxPictures: (ids) =>
      gridContainer.value?.leaveDeletedLightboxPictures?.(ids),
  };

  function fullGridReload() {
    gridStore.wsUpdateKey = Date.now();
    gridStore.refreshGridVersion();
  }

  // Fixed-window scheduler for the realtime-sync coalescer. The composable arms
  // one flush per window (it skips schedule() while a flush is already pending),
  // so the first queued event starts a GRID_WS_COALESCE_MS timer and a
  // back-to-back burst flushes once at its end. cancel() lets onBeforeUnmount
  // drop a pending flush.
  const gridWsScheduler = {
    schedule(flush) {
      if (gridWsCoalesceTimer) clearTimeout(gridWsCoalesceTimer);
      gridWsCoalesceTimer = setTimeout(() => {
        gridWsCoalesceTimer = null;
        flush();
      }, GRID_WS_COALESCE_MS);
    },
    cancel() {
      if (gridWsCoalesceTimer) {
        clearTimeout(gridWsCoalesceTimer);
        gridWsCoalesceTimer = null;
      }
    },
  };

  const gridRealtimeSync = useGridRealtimeSync({
    getMyClientId: () => wsStore.clientId,
    grid: gridApi,
    wsStore,
    pictureChangeAffectsView,
    viewReadsRatingOrFaces,
    viewSelectsOnMembership,
    getSelectedSort: () => sortStore.selectedSort,
    reload: fullGridReload,
    refreshSidebar: (flash) => refreshSidebarPicturesDebounced(flash),
    scheduler: gridWsScheduler,
  });

  function connectUpdatesSocket() {
    reconnectEnabled = true;
    if (updatesSocket) return;
    const url = buildUpdatesSocketUrl();
    if (!url) return;
    const ws = new WebSocket(url);
    updatesSocket = ws;

    // A full restore replaces both the database and the authentication context.
    // The STARTED frame reaches established tabs before the server drains their
    // sockets; close code 1012 is the fallback for a tab that missed that frame.
    // Disconnect first so the reload cannot race the ordinary reconnect timer.
    function transitionAfterFullRestore() {
      if (fullRestoreTransitioning) return;
      fullRestoreTransitioning = true;
      disconnectUpdatesSocket();
      reloadAfterFullRestore();
    }

    ws.onopen = () => {
      sendUpdatesFilters();
    };

    ws.onmessage = (event) => {
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (payload?.type === "connected") {
        if (epoch === null) {
          epoch = payload.epoch;
          // The session check before the tab's first reads saw another
          // epoch: a library switch landed before this socket opened, so
          // those reads may be the old library's.
          const booted = bootEpoch();
          if (booted !== null && booted !== payload.epoch) {
            disconnectUpdatesSocket();
            window.location.reload();
          }
        } else if (payload.epoch !== epoch) {
          // A library switch or a full restore happened while the socket was
          // down, so every id this tab holds may be gone. The tab's own full
          // restore is left to its request, which reloads the tab once it
          // settles, a failure with an answer included.
          if (isFullRestoreRequestInFlight()) {
            // Its events are about the restored library, which this tab does
            // not show yet, so it stops listening until the request settles.
            markFullRestoreSocketClosed();
            disconnectUpdatesSocket();
            return;
          }
          disconnectUpdatesSocket();
          window.location.reload();
        } else {
          // A reconnect does not replay the events sent while the socket was
          // down.
          resyncStores();
        }
        return;
      }
      // The operation log has no WS event of its own: a metadata mutation
      // announces itself as a picture/tag/character change, and that is the
      // signal the undo stack may have moved. Origin is read from the event
      // `data` (never a contextvar) and only decides whether the change may
      // narrate itself; an external one updates the stack silently.
      if (OPERATION_BEARING_EVENTS.has(payload?.type)) {
        operationStore.onPictureEvent(payload);
      }
      // The Duplicates queue holds a snapshot of a server read that a scrapheap
      // move elsewhere invalidates: a soft-deleted picture must not stay in a
      // loaded group, and a group left with one live unit must leave the queue.
      // Routed here rather than through useGridRealtimeSync because it is a
      // different destination with a different decision (rows are dropped, not
      // cards), and here rather than in DuplicateQueue.vue because the store
      // outlives the view. Origin is deliberately not consulted: this store
      // never applies a scrapheap move optimistically, so its own tab's echo is
      // as new to it as another tab's.
      if (payload?.type === "pictures_changed" && !isReadOnly.value) {
        dedupStore.applyPictureEvent(payload);
      }
      const isPictureChange =
        payload?.type === "pictures_changed" ||
        payload?.type === "picture_imported";
      // An arrival joins the Inbox and a filing (a set is a picture change, a
      // person a character change) takes one out: its counts follow.
      if (
        !isReadOnly.value &&
        (isPictureChange || payload?.type === "characters_changed")
      ) {
        inboxStore.refreshSoon();
      }
      // An arrival outdates every open review's scan: its "Vault changed
      // since scan" hint follows.
      if (payload?.type === "picture_imported" && !isReadOnly.value) {
        reviewSessionsStore.refreshSoon();
      }
      if (isPictureChange) {
        // An arrival from an import folder: the Settings table's counts and
        // the Filter menu's "Imported from" follow.
        if (!isReadOnly.value) importFoldersStore.refreshSoon();
        // LIKENESS_GROUPS reorders the whole grid wholesale, so a targeted op
        // can't reconcile it - keep the existing wsTagUpdate signal that lets the
        // grid re-rank in place. (Imports still flow through the normal path.)
        const pictureIds = Array.isArray(payload.picture_ids)
          ? payload.picture_ids
          : [];
        // Signal the open lightbox to re-fetch its card's smart_score. The lightbox
        // always displays the score (independent of grid sort), so this fires for
        // any smart_score change regardless of the current sort and regardless of
        // origin - matching on picture id + field, not origin, so it covers both
        // origin-stamped interactive tag edits and the origin-less bulk drain that
        // rides a penalised-tag settings change. `fields` absent = full change.
        if (payload?.type === "pictures_changed" && pictureIds.length > 0) {
          const changedFields = Array.isArray(payload.fields)
            ? payload.fields
            : [];
          const touchesSmartScore =
            changedFields.length === 0 || changedFields.includes("smart_score");
          if (touchesSmartScore) {
            const nextKey = (wsStore.wsSmartScoreUpdate?.key || 0) + 1;
            wsStore.wsSmartScoreUpdate = { key: nextKey, pictureIds };
          }
          // Signal the open lightbox to re-fetch its detection boxes when a
          // Segment run lands. The grid's card-content refresh is deferred under
          // an open overlay (§9.1) and the overlay reads its boxes straight from
          // the detections endpoint, so it needs its own signal. The backend
          // always stamps this change `fields: ["detections"]`, so match on the
          // explicit field only.
          if (changedFields.includes("detections")) {
            const nextKey = (wsStore.wsDetectionUpdate?.key || 0) + 1;
            wsStore.wsDetectionUpdate = { key: nextKey, pictureIds };
          }
          // A rating, a heart, or the undo of one: none of them names its
          // field, so every unnamed change counts. Only one a client made:
          // background work names no origin and rates nothing. Nor does a
          // delete or a restore.
          if (
            payload.origin_client_id &&
            payload.change_kind === "updated" &&
            changedFields.length === 0
          ) {
            wsStore.wsRatingUpdate = {
              key: (wsStore.wsRatingUpdate?.key || 0) + 1,
              pictureIds,
            };
          }
          // Same for the text read from a picture: the lightbox re-reads it.
          if (changedFields.includes("ocr_text")) {
            const nextKey = (wsStore.wsTextUpdate?.key || 0) + 1;
            wsStore.wsTextUpdate = { key: nextKey, pictureIds };
          }
          // The picture was TURNED - a rotate, or the undo/redo of one. Keyed
          // on `orientation` and not on `pixels`: five producers stamp
          // `pixels` and only these two turn anything, and the lightbox cares
          // about nothing else here. Its `<img>` URL is built from the picture
          // id, the format and the orientation, so a regenerated thumbnail or
          // a moved file leaves it untouched, while a turn moves the
          // `?v=o<n>` AND invalidates the boxes and the text drawn in the
          // file's own coordinate space. The grid's own card refresh for this
          // is deferred under an open lightbox (§9.1), so the lightbox needs a
          // signal of its own to turn without being closed and reopened.
          if (changedFields.includes("faces")) {
            wsStore.wsFacesUpdate = {
              key: (wsStore.wsFacesUpdate?.key || 0) + 1,
              pictureIds,
              newFaces: Number.isInteger(payload.new_faces)
                ? payload.new_faces
                : null,
              originClientId: payload.origin_client_id ?? null,
            };
          }
          if (changedFields.includes("orientation")) {
            const nextKey = (wsStore.wsOrientationUpdate?.key || 0) + 1;
            wsStore.wsOrientationUpdate = { key: nextKey, pictureIds };
          }
          // New bytes or a moved file: the open lightbox re-reads the picture and its `?v=` moves.
          if (changedFields.includes("pixels") || changedFields.includes("file_path")) {
            const nextKey = (wsStore.wsPixelsUpdate?.key || 0) + 1;
            wsStore.wsPixelsUpdate = { key: nextKey, pictureIds };
          }
          // Stacked, merged, unstacked or reordered in another tab or window,
          // or by an undo in any (which names no tab): an open
          // lightbox folds its filmstrip, which the grid's deferred re-read
          // never reaches while it is up. Not for this tab's own change, which
          // was folded where it was made, and not for background work, which
          // the grid too keeps from moving cards under the reader.
          if (
            (changedFields.includes("stack_id") ||
              changedFields.includes("stack_position")) &&
            payload.source === "ui" &&
            payload.origin_client_id !== wsStore.clientId
          ) {
            wsStore.wsStackUpdate = {
              key: (wsStore.wsStackUpdate?.key || 0) + 1,
              pictureIds,
            };
          }
        }
        if (
          pictureIds.length > 0 &&
          sortStore.selectedSort === "LIKENESS_GROUPS" &&
          payload?.type !== "picture_imported" &&
          pictureChangeAffectsView(payload.fields)
        ) {
          if (!wsStore.isUploadInProgress) {
            refreshSidebarPicturesDebounced(true);
          }
          const nextKey = (wsStore.wsTagUpdate?.key || 0) + 1;
          wsStore.wsTagUpdate = { key: nextKey, pictureIds };
          return;
        }
        // Own upload in progress: the import dialog drives the grid; ignore the
        // echo so it doesn't double-count or reload mid-upload.
        if (
          wsStore.isUploadInProgress &&
          payload?.type === "picture_imported"
        ) {
          return;
        }
        // Everything else goes through the origin-aware decision table.
        gridRealtimeSync.handleMessage(payload);
      } else if (payload?.type === "characters_changed") {
        // A face auto-assignment arrives as two of these back to back.
        refreshSidebarDebounced();
        // A sheet's panels join their person only once face extraction has
        // read them, after the Studio's own re-read: its cast card follows.
        onCharactersChanged?.();
        // The open Skin detail section re-reads its person (useSkinDetail).
        window.dispatchEvent(new Event(SKIN_DETAIL_CHANGED_EVENT));
      } else if (payload?.type === "tags_changed") {
        const pictureIds = Array.isArray(payload.picture_ids)
          ? payload.picture_ids
          : [];
        // Origin-aware: only this tab's own tag edits may refresh a tag-filtered
        // grid in place. A tag change from outside (background tagging, another
        // tab) must not reshuffle the user's filtered view - the grid raises a
        // click-to-refresh pill instead (see ImageGrid's wsTagUpdate watcher).
        // The flag rides on wsTagUpdate; the lightbox still refreshes its open
        // card's tags for any origin.
        const isOwn = !!(
          payload.origin_client_id &&
          wsStore.clientId &&
          payload.origin_client_id === wsStore.clientId
        );
        const nextKey = (wsStore.wsTagUpdate?.key || 0) + 1;
        wsStore.wsTagUpdate = { key: nextKey, pictureIds, external: !isOwn };
        // The search field's tag suggestions carry counts, and an undo can
        // bring back a tag the list no longer has: read it again on next use.
        filterListsStore.markStale("tags");
      } else if (payload?.type === "descriptions_changed") {
        const pictureIds = Array.isArray(payload.picture_ids)
          ? payload.picture_ids
          : [];
        const nextKey = (wsStore.wsDescriptionUpdate?.key || 0) + 1;
        const external = !(
          payload.origin_client_id && payload.origin_client_id === wsStore.clientId
        );
        wsStore.wsDescriptionUpdate = { key: nextKey, pictureIds, external };
        // A text search reads descriptions, so an edit made in another window
        // can put a picture in or take one out. Background captions stay quiet.
        if (
          external &&
          payload.source === "ui" &&
          searchStore.isSearchActive
        ) {
          offerRefresh(pictureIds);
        }
      } else if (payload?.type === "plugin_progress") {
        wsStore.wsPluginProgress = {
          key: Date.now(),
          payload,
        };
      } else if (payload?.type === "resource_lease" && !isReadOnly.value) {
        // The GPU's queue moved: the Tasks tab re-reads it from the poll rather
        // than patching rows from the event. `preempted` stays quiet.
        tasksStore.nudge();
        if (payload.change === "warning" && payload.code === "aitoolkit_memory_not_released") {
          // A trainer exited without giving its GPU memory back (#2120); other
          // GPU work counts it as used until those processes end.
          noticeStore.push({
            level: "warning",
            text: payload.text || "AI-toolkit exited but its GPU memory was not released.",
            key: `resource-lease-not-released-${payload.lease_id}`,
          });
        } else if (
          payload.change === "warning" &&
          payload.code === "vram_oom_exclusive" &&
          payload.workflow_id
        ) {
          // The backend switched the workflow to run alone after it ran out
          // of memory several runs in a row; Turn off switches that back off.
          const workflowId = payload.workflow_id;
          noticeStore.push({
            level: "warning",
            text: payload.text || "A workflow ran out of GPU memory several runs in a row and now runs alone.",
            key: `resource-lease-exclusive-${workflowId}`,
            action: {
              label: "Turn off",
              handler: async () => {
                // The notice can outlive a switch to a read-only session.
                if (isReadOnly.value) return;
                try {
                  await patchWorkflowCard(workflowId, { exclusive: false });
                  noticeStore.push({
                    level: "success",
                    text: "Running alone is off for this workflow.",
                    timeout: 4000,
                  });
                } catch (err) {
                  console.warn("Could not undo run-alone for", workflowId, err);
                  noticeStore.push({
                    level: "error",
                    text: "Could not turn off running alone for this workflow.",
                    key: `resource-lease-undo-${workflowId}`,
                  });
                }
              },
            },
          });
        }
      } else if (payload?.type === "vram_oom" && !isReadOnly.value) {
        // A fact about the machine, not about the library, so no grid-filter or
        // origin decision applies. The backend only delivers it to owner-level
        // sockets; the read-only guard matches the sibling branches rather than
        // relying on that alone. One keyed card: the retries and the closing
        // frame update it in place rather than stacking three warnings.
        const notice = vramOomNotice(payload);
        noticeStore.push({ ...notice, key: VRAM_OOM_NOTICE_KEY });
      } else if (
        payload?.type === "external_moves_pending" &&
        !isReadOnly.value
      ) {
        // No count on the wire (server.py's broadcaster deliberately sends
        // none - the queue is reclassified live, so any number sent here
        // could already be wrong by the time it renders). Debounced re-fetch
        // is the whole reaction.
        if (externalMovesPendingTimer) clearTimeout(externalMovesPendingTimer);
        externalMovesPendingTimer = setTimeout(() => {
          externalMovesPendingTimer = null;
          movesStore.fetchPending();
        }, EXTERNAL_MOVES_PENDING_DEBOUNCE_MS);
      } else if (payload?.type === "workflows_changed") {
        // The echo of this tab's own write is skipped: the write re-read the
        // grid itself. Everything else - another tab, the watched inbox, a
        // background regrouping that retired ids - is the store's to follow.
        const isOwn = !!(
          payload.origin_client_id &&
          wsStore.clientId &&
          payload.origin_client_id === wsStore.clientId
        );
        // Debounced as `external_moves_pending` is: the inbox announces one
        // event per file, and each is a whole-vault grid read. The renames
        // and the recipes bump are gathered across the burst, not dropped.
        if (!isOwn) {
          pendingWorkflowsChange = {
            reason:
              pendingWorkflowsChange?.reason === "recipes"
                ? "recipes"
                : payload.reason,
            renamed: {
              ...(pendingWorkflowsChange?.renamed || {}),
              ...(payload.renamed || {}),
            },
          };
          if (workflowsChangedTimer) clearTimeout(workflowsChangedTimer);
          workflowsChangedTimer = setTimeout(() => {
            workflowsChangedTimer = null;
            const change = pendingWorkflowsChange;
            pendingWorkflowsChange = null;
            workflowsStore.onWorkflowsChanged(change);
          }, WORKFLOWS_CHANGED_DEBOUNCE_MS);
        }
      } else if (payload?.type === "models_arrived" && !isReadOnly.value) {
        // Models moved onto the shelf from the Downloads folder, or found by a
        // folder's own scan. Owner-only,
        // like every /models route; the store re-reads its rows and raises the
        // sidebar's `new` tag, and says so when the arrival completed a
        // ComfyUI template (#2001).
        const modelIds = Array.isArray(payload.model_ids)
          ? payload.model_ids
          : [];
        const fromDownloads = payload.from_downloads === true;
        modelShelfStore.onModelsArrived(modelIds, { fromDownloads });
        // Only the Downloads intake is announced: it moves files the owner did
        // not hand to PixlStash by any gesture, so nothing else says they came.
        // A folder scan has its own notice (useModelFoldersStore).
        if (fromDownloads && modelIds.length) {
          noticeStore.push({
            level: "success",
            text:
              modelIds.length === 1
                ? "A new model arrived from your Downloads folder."
                : `${modelIds.length} new models arrived from your Downloads folder.`,
            // Not sticky, as an action would make it: it is news, not a
            // question. The hover / focus pause keeps it up while it is read.
            timeout: 10000,
            action: openModel && {
              label: "Show",
              handler: () => openModel(modelIds[0]),
            },
          });
        }
        // A template's files are marked on the shelf or not as of its read.
        useWorkflowTemplatesStore().onModelsArrived();
        // And the folders' counts, which a scan that found them has changed.
        const modelFolders = useModelFoldersStore();
        if (modelFolders.loaded) modelFolders.refresh({ quiet: true });
      } else if (payload?.type === "snapshot_created" && !isReadOnly.value) {
        snapshotsStore.onSnapshotCreated();
      } else if (payload?.type === "snapshot_deleted" && !isReadOnly.value) {
        snapshotsStore.onSnapshotDeleted(payload);
      } else if (payload?.type === "restore_started" && !isReadOnly.value) {
        if (payload?.resource_type === "full") {
          if (isFullRestoreRequestInFlight()) {
            // Preserve the initiating tab's established behavior: its open POST
            // reports success/failure and RestoreConfirmDialog reloads only once
            // that response settles.
            snapshotsStore.onRestoreStarted(payload);
          } else {
            // Clear every store that contains reads made under the old
            // credential immediately, but keep the socket alive until the
            // server's 1012 drain close. Reloading before the barrier closes
            // could let the new document reconnect to the old database and
            // then reload a second time at cutover.
            fullRestorePending = true;
            prepareForFullRestoreTransition();
          }
          return;
        }
        snapshotsStore.onRestoreStarted(payload);
      } else if (payload?.type === "restore_completed" && !isReadOnly.value) {
        if (payload?.resource_type === "full") {
          transitionAfterFullRestore();
          return;
        }
        snapshotsStore.onRestoreCompleted();
        gridStore.wsUpdateKey = Date.now();
        gridStore.refreshGridVersion();
        refreshSidebar();
      } else if (payload?.type === "restore_failed" && !isReadOnly.value) {
        if (payload?.resource_type === "full") {
          transitionAfterFullRestore();
          return;
        }
        snapshotsStore.onRestoreFailed(payload);
        gridStore.wsUpdateKey = Date.now();
        gridStore.refreshGridVersion();
        refreshSidebar();
      }
    };

    ws.onclose = (event) => {
      if (updatesSocket === ws) updatesSocket = null;
      // Close code 1012 is overloaded, and only the reason separates its
      // senders: a library switch, the restore barrier, and uvicorn shutting
      // down, which gives none. A server stop takes the ordinary reconnect
      // path below. The admission refusal during a restore closes before the
      // handshake is accepted, so the browser sees 1006, not 1012.
      const isLibrarySwitch =
        event?.code === 1012 && event?.reason === LIBRARY_SWITCH_CLOSE_REASON;
      if (!isLibrarySwitch) {
        if (
          event?.code === 1012 &&
          event?.reason === FULL_RESTORE_CLOSE_REASON
        ) {
          // The restore barrier deliberately uses Service Restart (1012). The
          // initiating tab must keep its long-running HTTP request alive; every
          // other tab immediately clears session stores and bootstraps afresh.
          if (isFullRestoreRequestInFlight()) {
            reconnectEnabled = false;
            markFullRestoreSocketClosed();
            return;
          }
          transitionAfterFullRestore();
          return;
        }
        if (
          event?.code === 1012 &&
          event?.reason === MISSED_UPDATES_CLOSE_REASON &&
          isFullRestoreRequestInFlight()
        ) {
          // A socket that fell behind can be dropped while this tab's own
          // restore runs. Leave the tab to that request, which reloads it
          // when it settles, as with the restore close above.
          reconnectEnabled = false;
          markFullRestoreSocketClosed();
          return;
        }
        if (fullRestorePending) {
          // Once STARTED was observed, even a network-shaped close cannot make
          // incremental reconnection safe: the tab has already discarded its
          // pre-restore state and must bootstrap a coherent session.
          transitionAfterFullRestore();
          return;
        }
        if (!reconnectEnabled) return;
      }
      if (updatesReconnectTimer) {
        clearTimeout(updatesReconnectTimer);
      }
      handleUpdatesSocketClose(event, {
        // The detached Lightbox window closes instead: its URL names a picture
        // by an id from the old library, which in the new one is some other
        // picture or none. The main window reloads and opens a new one on
        // the next picture shown.
        reload: () =>
          useLightboxWindowStore().isLightboxWindow
            ? window.close()
            : window.location.reload(),
        reconnect: () => {
          // After a credential close this runs once the session check
          // answers, and the tab may have been torn down by then.
          if (!reconnectEnabled) return;
          updatesReconnectTimer = setTimeout(() => {
            updatesReconnectTimer = null;
            connectUpdatesSocket();
          }, 2000);
        },
      });
    };
  }

  /**
   * Re-read every store the stream feeds, for a socket that has reopened.
   *
   * The grid is re-read in place, not through fullGridReload, which a grid
   * scrolled past half a row skips. A share session is sent no events, so it
   * has missed none, and most of these reads are owner-only.
   */
  function resyncStores() {
    if (isReadOnly.value) return;
    gridApi.refetchInPlace();
    clearPillIds();
    refreshSidebar();
    operationStore.refresh({ narrate: false });
    dedupStore.resync();
    inboxStore.refreshSoon();
    importFoldersStore.refreshSoon();
    reviewSessionsStore.refreshSoon();
    tasksStore.nudge();
    movesStore.fetchPending();
    workflowsStore.onWorkflowsChanged({ reason: "recipes" });
    // As a scan does: a model that arrived while the socket was down is New.
    if (modelShelfStore.loaded) modelShelfStore.fetchRows({ markNew: true });
    useWorkflowTemplatesStore().onModelsArrived();
    const modelFolders = useModelFoldersStore();
    if (modelFolders.loaded) modelFolders.refresh({ quiet: true });
    snapshotsStore.fetchSnapshots();
    snapshotsStore.fetchStatus();
    wsStore.wsResync = { key: wsStore.wsResync.key + 1 };
  }

  function disconnectUpdatesSocket() {
    reconnectEnabled = false;
    if (updatesReconnectTimer) {
      clearTimeout(updatesReconnectTimer);
      updatesReconnectTimer = null;
    }
    if (updatesSocket) {
      updatesSocket.close();
      updatesSocket = null;
    }
  }

  function loadPendingExternalImports() {
    const ids = wsStore.pendingExternalImportIds.slice();
    wsStore.clearPendingExternalImportIds();
    if (!ids.length) {
      fullGridReload();
      return;
    }
    // Splice just the new ids in place; fall back to a full reload if the grid
    // ref isn't available (e.g. unmounted) or is mid-fetch.
    const grid = gridContainer.value;
    if (grid?.insertGridImagesById && !grid.isImagesLoading?.()) {
      grid.insertGridImagesById(ids);
    } else {
      fullGridReload();
    }
  }

  function loadSortChangedExternal() {
    // The user opted in to the reshuffle - reconcile by refetching + re-sorting.
    wsStore.clearSortChangedExternalIds();
    fullGridReload();
  }

  // ImageGrid asks to raise the "view changed externally" pill for an external
  // tag change under an active tag filter (instead of reshuffling the filtered
  // grid under the user).
  //
  // While the tagger is running the ids are held instead: a pass over a
  // library changes tags in eight-picture batches, and raising the pill per
  // batch had it back on screen seconds after every refresh for as long as the
  // run lasted. One pill when the run ends says the same thing once.
  // A Set, so a long pass costs one insert per id rather than a rebuild of
  // everything held so far on every eight-picture batch.
  const heldSortChangedIds = new Set();

  /** Raise the pill, or leave the change to the lightbox's close: no pill
   *  under an open one, as in useGridRealtimeSync. */
  function offerRefresh(ids) {
    if (!ids?.length) return;
    if (gridApi.isLightboxOpen()) {
      gridApi.markLightboxDeferredRefresh();
      return;
    }
    wsStore.addSortChangedExternalIds(ids);
  }

  /** Hand whatever is held to the store. Bypasses the hold test on purpose:
   *  the two callers below release BECAUSE the reason to hold has gone (the
   *  pass ended) or is about to stop being observable (this composable is
   *  being torn down), and re-testing `taggingActive` would re-hold them into
   *  a Set nothing will read again. */
  function releaseHeldSortChangedIds() {
    if (!heldSortChangedIds.size) return;
    const ids = Array.from(heldSortChangedIds);
    heldSortChangedIds.clear();
    wsStore.addSortChangedExternalIds(ids);
  }

  function onFlagSortChanged(ids) {
    if (!Array.isArray(ids) || !ids.length) return;
    if (tasksStore.taggingActive) {
      for (const id of ids) heldSortChangedIds.add(id);
      return;
    }
    wsStore.addSortChangedExternalIds(ids);
  }

  watch(
    () => tasksStore.taggingActive,
    (active) => {
      if (active) return;
      releaseHeldSortChangedIds();
    },
  );

  // The backend only sends events this client's current view could care about,
  // so any change to what the view is has to be re-announced.
  watch(
    [
      () => selectionStore.selectedCharacter,
      () => selectionStore.selectedSet,
      () => selectionStore.selectedSetIds,
      () => searchStore.searchQuery,
      () => wsStore.clientId,
    ],
    () => {
      sendUpdatesFilters();
    },
  );

  // A grid rebuild or re-read has reconciled whatever the pills were offering,
  // so the queued ids are stale.
  function clearPillIds() {
    wsStore.clearPendingExternalImportIds();
    wsStore.clearSortChangedExternalIds();
    heldSortChangedIds.clear();
  }
  watch(() => gridStore.gridVersion, clearPillIds);

  onUnmounted(() => {
    // The held ids are the one piece of state here the store does not already
    // hold: a tag pass still running when this composable goes away would
    // otherwise take the whole batch with it and the next view would never be
    // told it had changed. Hand them over rather than dropping them.
    //
    // The one production unmount is the session ending (`Root.vue` swaps App
    // out when `isAuthenticated` goes false) - route changes reuse this
    // instance. `logout()` notifies its reset BEFORE flipping that flag, so
    // this hand-over lands AFTER the reset; `useWsStore` subscribes to the
    // same reset and clears both pills, which is what keeps the outgoing
    // session's picture ids from being offered to the next login in this tab.
    releaseHeldSortChangedIds();
    disconnectUpdatesSocket();
    gridWsScheduler.cancel();
    if (workflowsChangedTimer) {
      clearTimeout(workflowsChangedTimer);
      workflowsChangedTimer = null;
    }
    pendingWorkflowsChange = null;
    if (externalMovesPendingTimer) {
      clearTimeout(externalMovesPendingTimer);
      externalMovesPendingTimer = null;
    }
  });

  return {
    connectUpdatesSocket,
    disconnectUpdatesSocket,
    sendUpdatesFilters,
    fullGridReload,
    loadPendingExternalImports,
    loadSortChangedExternal,
    onFlagSortChanged,
  };
}
