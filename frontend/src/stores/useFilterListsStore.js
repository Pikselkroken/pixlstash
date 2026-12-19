// useFilterListsStore.js - the names the search field and the tag rail pick
// from: every tag with its count, the ComfyUI models and LoRAs, and (for the
// owner) the workflows; and the tags the rail marks as anomalies.
//
// One copy, read at most every 30 s per list, so the field and a rail that
// remounts per selection share a read instead of each keeping its own. A tag
// change from anywhere (an edit, an undo, the tagger) marks the tag list stale
// through `markStale`, so the next read goes to the server.
//
// `GET /tags`, `/pictures/comfyui_models` and `/pictures/comfyui_loras` answer
// within the calling credential's scope, and the anomaly tags are the calling
// user's own, so the session-reset contract
// (frontend_architecture.md §4.6) applies: the lists are in memory only and
// `reset()` drops them on every auth-context change. A read still in flight
// then no longer owns its list's slot, and only the read that owns the slot
// writes; the same check stops an older read from overwriting a forced one.

import { onScopeDispose, shallowRef } from "vue";
import { defineStore } from "pinia";
import { listTags } from "../api/tags";
import { listComfyuiLoras, listComfyuiModels } from "../api/pictures";
import { listWorkflowCards } from "../api/workflows";
import { getUserConfig } from "../api/config";
import { getPenalisedTags } from "../api/users";
import { isReadOnly, onSessionReset } from "../utils/apiClient";

const STALE_MS = 30_000;

const FETCHERS = {
  tags: () => listTags(),
  models: () => listComfyuiModels(),
  loras: () => listComfyuiLoras(),
  // The Workflows grid is the owner's; a share session has none to pick.
  // Hidden and one-off workflows are included: a picture can come from either.
  workflows: async () =>
    isReadOnly.value
      ? []
      : (await listWorkflowCards({ includeHidden: true, includeOneOffs: true }))
          .cards,
  // The tags smart scores penalise. A READ share session cannot read the
  // whole config, so it asks the narrower endpoint for the same list.
  anomalies: async () => {
    const body = isReadOnly.value
      ? await getPenalisedTags()
      : await getUserConfig();
    const raw = body?.smart_score_penalised_tags;
    return Array.isArray(raw) ? raw : Object.keys(raw || {});
  },
};

function emptyLists() {
  return { tags: [], models: [], loras: [], workflows: [], anomalies: [] };
}

export const useFilterListsStore = defineStore("filterLists", () => {
  // Replaced whole on every write, never mutated in place.
  const lists = shallowRef(emptyLists());
  // kind → epoch-ms of the last successful read.
  let fetchedAt = {};
  // kind → the read that owns the kind's slot.
  const inFlight = new Map();

  /**
   * Read one list unless it was read in the last 30 s.
   *
   * A failed read rejects and leaves the list as it was, so the next call
   * retries; callers log it.
   *
   * @param {"tags"|"models"|"loras"|"workflows"|"anomalies"} kind
   * @param {{force?: boolean}} [options] - force: read now even if fresh or
   *   already reading (after this client changed the list).
   * @returns {Promise<void>}
   */
  function load(kind, { force = false } = {}) {
    const running = inFlight.get(kind);
    if (running && !force) return running;
    if (!force && Date.now() - (fetchedAt[kind] ?? 0) < STALE_MS) {
      return Promise.resolve();
    }
    const request = FETCHERS[kind]()
      .then((rows) => {
        if (inFlight.get(kind) !== request) return;
        lists.value = {
          ...lists.value,
          [kind]: Array.isArray(rows) ? rows : [],
        };
        fetchedAt[kind] = Date.now();
      })
      .finally(() => {
        if (inFlight.get(kind) === request) inFlight.delete(kind);
      });
    inFlight.set(kind, request);
    return request;
  }

  /**
   * Make the next `load(kind)` read from the server.
   *
   * A read already in flight may have been answered before the change, so it
   * no longer owns the slot and does not write. A field open on that read
   * would then wait for nothing, so a new read takes its place.
   *
   * @param {"tags"|"models"|"loras"|"workflows"|"anomalies"} kind
   */
  function markStale(kind) {
    delete fetchedAt[kind];
    if (!inFlight.delete(kind)) return;
    load(kind).catch((error) =>
      console.warn(
        `Could not read the ${kind} list again after it changed:`,
        error,
      ),
    );
  }

  function reset() {
    inFlight.clear();
    fetchedAt = {};
    lists.value = emptyLists();
  }

  const unsubscribe = onSessionReset(reset);
  onScopeDispose(() => unsubscribe());

  return { lists, load, markStale, reset };
});
