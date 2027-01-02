import { computed, onScopeDispose, ref } from "vue";
import { defineStore } from "pinia";
import { onSessionReset, setRequestClientId } from "../utils/apiClient";
import { isLightboxWindowQuery } from "./useLightboxWindowStore";

const MAIN_CLIENT_ID_STORAGE_KEY = "pixlstash:clientId";
// The detached Lightbox window (#3331) is opened with `window.open`, which
// hands it a copy of the main window's sessionStorage, client id included.
// Sharing the id made each window read the other's changes as its own echo
// and skip them (#3773), so that window keeps its id under a key of its own.
const LIGHTBOX_WINDOW_CLIENT_ID_STORAGE_KEY = "pixlstash:clientId:lightbox";
const CLIENT_ID_CHANNEL_NAME = "pixlstash:clientId";

// Generate (or restore) a stable per-tab client id. Persisted in sessionStorage
// so it survives a reload but stays unique per tab. Private-browsing modes can
// throw on sessionStorage access, so every access is wrapped and falls back to
// an in-memory id (logged, never silently swallowed).
function resolveClientId() {
  const storageKey = clientIdStorageKey();
  let stored = null;
  try {
    stored = window.sessionStorage.getItem(storageKey);
  } catch (e) {
    console.warn(
      "pixlstash: sessionStorage unavailable, using an in-memory client id",
      e,
    );
  }
  if (stored) return stored;
  return generateClientId(storageKey);
}

function clientIdStorageKey() {
  return isLightboxWindowQuery(
    Object.fromEntries(new URLSearchParams(window.location.search)),
  )
    ? LIGHTBOX_WINDOW_CLIENT_ID_STORAGE_KEY
    : MAIN_CLIENT_ID_STORAGE_KEY;
}

function generateClientId(storageKey) {
  const generated =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `cid-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  try {
    window.sessionStorage.setItem(storageKey, generated);
  } catch (e) {
    console.warn(
      "pixlstash: could not persist client id to sessionStorage; it will not survive a reload",
      e,
    );
  }
  return generated;
}

// A tab made with the browser's "Duplicate tab" also starts with a copy of
// sessionStorage, so it would load with the client id of a tab that is still
// open. This page asks the other pages whether one of them holds its id; the
// page that loaded last takes a new one when the answer is yes. A reload finds
// nobody holding it, so the id still survives a reload.
function watchForDuplicateClientId(clientId, onTaken) {
  if (typeof BroadcastChannel === "undefined") {
    console.warn(
      "pixlstash: this browser has no BroadcastChannel; a duplicated tab keeps the client id it copied",
    );
    return () => {};
  }
  const channel = new BroadcastChannel(CLIENT_ID_CHANNEL_NAME);
  const claim = Math.random().toString(36).slice(2);
  channel.onmessage = ({ data }) => {
    if (data?.id !== clientId.value) return;
    if (data.type === "claim") {
      channel.postMessage({ type: "taken", id: data.id, claim: data.claim });
    } else if (data.type === "taken" && data.claim === claim) {
      onTaken();
    }
  };
  channel.postMessage({ type: "claim", id: clientId.value, claim });
  return () => channel.close();
}

export const useWsStore = defineStore("ws", () => {
  const wsTagUpdate = ref({ key: 0, pictureIds: [] });
  const wsDescriptionUpdate = ref({ key: 0, pictureIds: [] });
  // Signals a smart_score recompute landed for the given pictures. Unlike the
  // grid (which only shows/sorts smart_score under SMART_SCORE sort, so it gates
  // this behind pictureChangeAffectsView), the open lightbox ALWAYS shows the
  // score, so it must refresh on any smart_score change regardless of sort or
  // origin. Fired for both origin-stamped (interactive tag edits) and origin-less
  // (bulk penalised-tag settings drain) CHANGED_PICTURES events.
  const wsSmartScoreUpdate = ref({ key: 0, pictureIds: [] });
  // Signals a DetectionTask (Segment) finished for the given pictures. The grid
  // treats `detections` as a card-content field and refreshes the card in place,
  // but that refresh is deferred while the lightbox is open, and the lightbox
  // fetches its boxes from /pictures/{id}/detections rather than from the card.
  // Without this signal an open overlay kept showing the pre-segment boxes until
  // it was closed and reopened.
  const wsDetectionUpdate = ref({ key: 0, pictureIds: [] });
  // Signals the text read from the given pictures (OCR, `ocr_text`) changed.
  // The grid never shows that text, so only the open lightbox listens.
  const wsTextUpdate = ref({ key: 0, pictureIds: [] });
  // Signals the given pictures were TURNED (`orientation`): an in-place rotate,
  // or the undo/redo of one. The grid's card refresh for this is deferred while
  // the lightbox is open (§9.1), and the lightbox builds its `<img>` URL from
  // `orientation`, which none of its other signals re-read - so without this the
  // open lightbox kept showing the picture the wrong way up until it was closed
  // and reopened. Deliberately narrower than `pixels`, which a thumbnail
  // regeneration and a layout move also raise without turning anything.
  const wsOrientationUpdate = ref({ key: 0, pictureIds: [] });
  // The pixels were rewritten, or the file moved: the open lightbox re-reads the picture (its new file_path)
  // and shows the new bitmap. Every producer that rewrites pixels stamps this.
  const wsPixelsUpdate = ref({ key: 0, pictureIds: [] });
  // Signals a "Detect faces again" finished: which pictures, how many faces it
  // added, and which tab asked. The open lightbox re-reads its face boxes, and
  // useFaceRedetect offers a more sensitive run when none were added.
  const wsFacesUpdate = ref({
    key: 0,
    pictureIds: [],
    newFaces: null,
    originClientId: null,
  });
  // Signals pictures were stacked, merged or unstacked by another tab or
  // window (`stack_id`). The grid defers its re-read while the lightbox is
  // open, so an open lightbox folds its filmstrip from this instead (#3773).
  // The tab that made the change has already folded its own.
  const wsStackUpdate = ref({ key: 0, pictureIds: [] });
  // Signals somebody rated or hearted the given pictures, or undid it, in any
  // tab or window. The open lightbox shows both under every filmstrip thumb,
  // from a snapshot the grid's own refresh never reaches.
  const wsRatingUpdate = ref({ key: 0, pictureIds: [] });
  // Bumped when the live stream reopens. The events sent while it was down are
  // not replayed, so whatever follows the signals above re-reads in full.
  const wsResync = ref({ key: 0 });
  const wsPluginProgress = ref({ key: 0, payload: null });
  const isUploadInProgress = ref(false);

  // Stable per-tab client id. Mirrored into apiClient module scope so the
  // request interceptor can attach it as X-Client-Id without a Pinia lookup.
  const clientId = ref(resolveClientId());
  setRequestClientId(clientId.value);
  onScopeDispose(
    watchForDuplicateClientId(clientId, () => {
      clientId.value = generateClientId(clientIdStorageKey());
      setRequestClientId(clientId.value);
    }),
  );

  // Pills are driven by ids (deduplicated), not raw counts, so a click can
  // splice exactly the affected pictures into the grid.
  const pendingExternalImportIds = ref([]);
  const sortChangedExternalIds = ref([]);

  const pendingExternalImportCount = computed(
    () => pendingExternalImportIds.value.length,
  );
  const sortChangedExternalCount = computed(
    () => sortChangedExternalIds.value.length,
  );

  function addPendingExternalImportIds(ids) {
    if (!Array.isArray(ids) || !ids.length) return;
    const next = new Set(pendingExternalImportIds.value);
    for (const id of ids) {
      if (id != null) next.add(id);
    }
    pendingExternalImportIds.value = Array.from(next);
  }

  function clearPendingExternalImportIds() {
    pendingExternalImportIds.value = [];
  }

  // A load can show a picture the pill still holds (a re-read for a tag
  // change, an undo, the lightbox closing): the pill then offers it no more.
  function dropPendingExternalImportIds(ids) {
    if (!Array.isArray(ids) || !ids.length) return;
    if (!pendingExternalImportIds.value.length) return;
    const shown = new Set(ids.map(String));
    const kept = pendingExternalImportIds.value.filter(
      (id) => !shown.has(String(id)),
    );
    if (kept.length !== pendingExternalImportIds.value.length) {
      pendingExternalImportIds.value = kept;
    }
  }

  // A picture the "new pictures" pill holds is placed by that pill's click, so
  // this pill leaves it out, whichever path raises it.
  function addSortChangedExternalIds(ids) {
    if (!Array.isArray(ids) || !ids.length) return;
    const imports = new Set(pendingExternalImportIds.value);
    const next = new Set(sortChangedExternalIds.value);
    for (const id of ids) {
      if (id != null && !imports.has(id)) next.add(id);
    }
    sortChangedExternalIds.value = Array.from(next);
  }

  function clearSortChangedExternalIds() {
    sortChangedExternalIds.value = [];
  }

  // Both pills are picture ids, and a picture id means nothing outside the
  // session that produced it - a different library reuses the same numbers.
  // Logout notifies BEFORE it flips `isAuthenticated`, so anything the app
  // writes here on its way down (`useUpdatesSocket` hands over the ids a tag
  // pass was holding) lands after the reset and would be offered to whoever
  // logs in next, in the same tab, as "pictures that changed". Same reasoning
  // as `useLibrariesStore.reset`: one chokepoint, no second mechanism.
  const unsubscribeSessionReset = onSessionReset(() => {
    clearPendingExternalImportIds();
    clearSortChangedExternalIds();
  });
  onScopeDispose(unsubscribeSessionReset);

  return {
    wsTagUpdate,
    wsDescriptionUpdate,
    wsSmartScoreUpdate,
    wsDetectionUpdate,
    wsTextUpdate,
    wsOrientationUpdate,
    wsPixelsUpdate,
    wsFacesUpdate,
    wsStackUpdate,
    wsRatingUpdate,
    wsResync,
    wsPluginProgress,
    isUploadInProgress,
    clientId,
    pendingExternalImportIds,
    sortChangedExternalIds,
    pendingExternalImportCount,
    sortChangedExternalCount,
    addPendingExternalImportIds,
    clearPendingExternalImportIds,
    dropPendingExternalImportIds,
    addSortChangedExternalIds,
    clearSortChangedExternalIds,
  };
});
