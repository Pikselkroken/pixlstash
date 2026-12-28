import { ref, watch } from "vue";
import { defineStore } from "pinia";

function newRandomSeed() {
  return Math.floor(Math.random() * 2 ** 31);
}

export const useSortStore = defineStore("sort", () => {
  const selectedSort = ref("");
  const selectedDescending = ref(true);
  const sortOptions = ref([]);
  const stackThreshold = ref(null);
  const selectedSimilarityCharacter = ref(null);
  const similarityCharacterOptions = ref([]);
  // Seed for the Random sort (#3822). The same seed keeps the same order
  // across pages, reloads and restarts (`useAppConfig` saves it). Picking
  // Random or pressing Shuffle draws a new one.
  const randomSeed = ref(newRandomSeed());

  // Sync, so the new seed is in place before any fetch reacts to the sort.
  watch(
    selectedSort,
    (next, previous) => {
      if (next === "RANDOM" && previous !== "RANDOM") reshuffleRandom();
    },
    { flush: "sync" },
  );

  // A new Random order. The sort bar's Shuffle button calls it, and the sort
  // menu when Random is picked while it is already the sort, which changes no
  // sort and so wakes no watcher.
  function reshuffleRandom() {
    randomSeed.value = newRandomSeed();
  }

  function setSortOptions(options) {
    sortOptions.value = Array.isArray(options) ? options : [];
  }

  function setSimilarityCharacterOptions(options) {
    similarityCharacterOptions.value = Array.isArray(options) ? options : [];
  }

  return {
    reshuffleRandom,
    setSortOptions,
    setSimilarityCharacterOptions,
    selectedSort,
    selectedDescending,
    sortOptions,
    stackThreshold,
    selectedSimilarityCharacter,
    similarityCharacterOptions,
    randomSeed,
  };
});
