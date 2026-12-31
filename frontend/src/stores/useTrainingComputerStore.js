import { computed, ref } from "vue";
import { defineStore } from "pinia";

import {
  connectVast,
  disconnectVast,
  forgetHuggingFaceToken,
  getTrainingComputers,
  setDefaultComputer,
  storeHuggingFaceToken,
  updateVastTerms,
} from "../api/trainingComputers";
import { onSessionReset } from "../utils/apiClient";
import { errorMessage } from "../utils/apiError";

/**
 * The computer training runs on (#4581): this one or Vast.ai.
 *
 * A store because three surfaces read one choice: the Models sidebar's slot
 * sets it, the Train a LoRA row names it, and the Train dialog quotes for it.
 * Every write answers the whole listing, which replaces what is held.
 */
export const useTrainingComputerStore = defineStore("trainingComputer", () => {
  const listing = ref(null);
  const loading = ref(false);
  const error = ref("");
  /** The Vast.ai settings dialog is open (the slot's menu and the quote open it). */
  const vastDialogOpen = ref(false);
  /** The Train dialog's Vast.ai quote found a machine within the terms. */
  const quotePicked = ref(false);
  /** Why the chosen recipe's model licences stop Start; "" when they do not. */
  const licenceBlock = ref("");

  const current = computed(() => listing.value?.default ?? "this");
  const vast = computed(() => listing.value?.vast ?? null);
  const onVast = computed(() => current.value === "vastai");
  const huggingface = computed(() => listing.value?.huggingface ?? null);

  // One read at a time: a second caller waits for the same answer, so it
  // never reads the listing before that answer is in.
  let inFlight = null;

  function load() {
    if (inFlight) return inFlight;
    loading.value = true;
    inFlight = (async () => {
      try {
        listing.value = await getTrainingComputers();
        error.value = "";
      } catch (err) {
        error.value = errorMessage(err, "Where training runs could not be read.");
      } finally {
        loading.value = false;
        inFlight = null;
      }
    })();
    return inFlight;
  }

  function ensureLoaded() {
    if (!listing.value) load();
  }

  async function choose(computer) {
    listing.value = await setDefaultComputer(computer);
  }

  async function connect(apiKey) {
    listing.value = await connectVast(apiKey);
  }

  async function disconnect() {
    listing.value = await disconnectVast();
  }

  async function saveTerms(patch) {
    listing.value = await updateVastTerms(patch);
  }

  async function saveHuggingFaceToken(token) {
    listing.value = await storeHuggingFaceToken(token);
  }

  async function forgetHuggingFace() {
    listing.value = await forgetHuggingFaceToken();
  }

  onSessionReset(() => {
    listing.value = null;
    error.value = "";
    vastDialogOpen.value = false;
    quotePicked.value = false;
    licenceBlock.value = "";
  });

  return {
    listing,
    loading,
    error,
    vastDialogOpen,
    quotePicked,
    licenceBlock,
    current,
    vast,
    onVast,
    huggingface,
    load,
    ensureLoaded,
    choose,
    connect,
    disconnect,
    saveTerms,
    saveHuggingFaceToken,
    forgetHuggingFace,
  };
});

/** Dollars as Vast.ai bills them: "$18.40"; "" for no number. */
export function usd(amount) {
  return typeof amount === "number" && Number.isFinite(amount)
    ? `$${amount.toFixed(2)}`
    : "";
}

/** A GPU's memory in whole GB: "24 GB"; "" when unknown. */
export function gb(mb) {
  return mb > 0 ? `${Math.round(mb / 1024)} GB` : "";
}
