import { onScopeDispose, ref } from "vue";
import { defineStore } from "pinia";
import { getComfyCloudCredits } from "../api/comfyui";
import { onSessionReset } from "../utils/apiClient";

/** The credits left on the owner's Comfy Cloud account, for the title bar. */
export const useComfyCloudStore = defineStore("comfyCloud", () => {
  const connected = ref(false);
  /** Null while not known: Comfy Cloud, or PixlStash, did not say. */
  const credits = ref(null);
  let asked = 0;

  async function refresh() {
    const ask = ++asked;
    try {
      const answer = await getComfyCloudCredits();
      if (ask !== asked) return;
      connected.value = answer?.connected === true;
      credits.value = answer?.credits ?? null;
    } catch (err) {
      console.warn("[comfy-cloud] could not read the credits", err);
      // An old number would be taken for what is left now.
      if (ask === asked) credits.value = null;
    }
  }

  /** Another account's balance is not this one's, nor is its answer on the way. */
  function reset() {
    asked += 1;
    connected.value = false;
    credits.value = null;
  }
  onScopeDispose(onSessionReset(reset));

  return { connected, credits, refresh };
});
