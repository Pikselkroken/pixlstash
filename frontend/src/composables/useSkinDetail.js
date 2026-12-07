// The Skin detail data for one person: limits, layers and sets, read from
// GET /characters/{id}/skin-detail. Every change goes through the api layer and
// then re-reads the person, so the screen shows what the server kept.
//
// The re-read also runs when the backend says characters changed (another tab,
// or this one). useUpdatesSocket dispatches SKIN_DETAIL_CHANGED_EVENT for that.

import { onUnmounted, ref, watch } from "vue";
import {
  createSkinLayer,
  createSkinSet,
  copySkinLayer,
  deleteSkinLayer,
  deleteSkinSet,
  getSkinBuild,
  getSkinDetail,
  patchSkinLayer,
  patchSkinSet,
} from "../api/skinDetail";

/** Window event the websocket handler dispatches on `characters_changed`. */
export const SKIN_DETAIL_CHANGED_EVENT = "pixlstash:characters-changed";

/**
 * Poll a freckle build until it is done or failed. Resolves with the final
 * state; rejects only if a read fails. `onProgress` gets each running state.
 * @param {number|string} characterId
 * @param {number|string} buildId
 * @param {{intervalMs?: number, onProgress?: Function, signal?: AbortSignal}} [options]
 * @returns {Promise<{status: string, layer_id?: number, message?: string}>}
 */
export async function pollSkinBuild(
  characterId,
  buildId,
  { intervalMs = 1000, onProgress, signal } = {},
) {
  for (;;) {
    const state = await getSkinBuild(characterId, buildId);
    if (state.status === "done" || state.status === "failed") return state;
    if (signal?.aborted) return { status: "running" };
    if (onProgress) onProgress(state);
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
    if (signal?.aborted) return { status: "running" };
  }
}

/**
 * @param {import("vue").Ref<number|null>} characterIdRef
 */
export function useSkinDetail(characterIdRef) {
  const limits = ref(null);
  const layers = ref([]);
  const sets = ref([]);
  const loading = ref(false);
  const loadError = ref("");
  let requestSeq = 0;

  async function load() {
    const id = characterIdRef.value;
    if (id == null) {
      limits.value = null;
      layers.value = [];
      sets.value = [];
      return;
    }
    const seq = (requestSeq += 1);
    loading.value = true;
    try {
      const data = await getSkinDetail(id);
      if (seq !== requestSeq) return;
      limits.value = data.limits;
      layers.value = data.layers ?? [];
      sets.value = data.sets ?? [];
      loadError.value = "";
    } catch (e) {
      if (seq !== requestSeq) return;
      console.error(`Couldn't read the skin detail of person ${id}`, e);
      loadError.value = "Couldn't read this person's skin detail.";
    } finally {
      if (seq === requestSeq) loading.value = false;
    }
  }

  // Each mutation re-reads on success. A failure is thrown to the caller, which
  // shows the server's sentence; nothing here guesses at the new state.
  async function mutate(run) {
    const id = characterIdRef.value;
    const answer = await run(id);
    await load();
    return answer;
  }

  const createSet = (body) => mutate((id) => createSkinSet(id, body));
  const saveSet = (setId, body) => mutate((id) => patchSkinSet(id, setId, body));
  const removeSet = (setId, options) => mutate((id) => deleteSkinSet(id, setId, options));
  const saveLayer = (layerId, body) => mutate((id) => patchSkinLayer(id, layerId, body));
  const copyLayer = (layerId, options) => mutate((id) => copySkinLayer(id, layerId, options));
  const removeLayer = (layerId) => mutate((id) => deleteSkinLayer(id, layerId));
  const addLayer = (body) => mutate((id) => createSkinLayer(id, body));

  watch(characterIdRef, () => load(), { immediate: true });

  const onChanged = () => {
    load();
  };
  if (typeof window !== "undefined") {
    window.addEventListener(SKIN_DETAIL_CHANGED_EVENT, onChanged);
    onUnmounted(() => window.removeEventListener(SKIN_DETAIL_CHANGED_EVENT, onChanged));
  }

  return {
    limits,
    layers,
    sets,
    loading,
    loadError,
    load,
    createSet,
    saveSet,
    removeSet,
    saveLayer,
    copyLayer,
    removeLayer,
    addLayer,
  };
}
