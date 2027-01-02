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
  getSkinDetail,
  patchSkinLayer,
  patchSkinSet,
} from "../api/skinDetail";

/** Window event the websocket handler dispatches on `characters_changed`. */
export const SKIN_DETAIL_CHANGED_EVENT = "pixlstash:characters-changed";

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
    // Taken first, so a reading of the person before is dropped when it lands.
    const seq = (requestSeq += 1);
    if (id == null) {
      limits.value = null;
      layers.value = [];
      sets.value = [];
      loading.value = false;
      return;
    }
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

  // Each mutation names its person: it may run after another one came into view.
  // It re-reads the person in view on success. A failure is thrown to the caller,
  // which shows the server's sentence; nothing here guesses at the new state.
  async function mutate(request) {
    const answer = await request;
    await load();
    return answer;
  }

  const createSet = (id, body) => mutate(createSkinSet(id, body));
  const saveSet = (id, setId, body) => mutate(patchSkinSet(id, setId, body));
  const removeSet = (id, setId, options) => mutate(deleteSkinSet(id, setId, options));
  const saveLayer = (id, layerId, body) => mutate(patchSkinLayer(id, layerId, body));
  const copyLayer = (id, layerId, options) => mutate(copySkinLayer(id, layerId, options));
  const removeLayer = (id, layerId) => mutate(deleteSkinLayer(id, layerId));
  const addLayer = (id, body) => mutate(createSkinLayer(id, body));

  /** A set's layers and strengths as the server holds them now, or null when the set is gone. */
  async function readMembership(id, setId) {
    const { sets: current } = await getSkinDetail(id);
    return current?.find((s) => s.id === setId)?.layers ?? null;
  }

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
    readMembership,
    removeSet,
    saveLayer,
    copyLayer,
    removeLayer,
    addLayer,
  };
}
