<template>
  <!-- The credits left on Comfy Cloud, once it is connected. It opens the
       account's own page, where more are bought. -->
  <a
    v-if="store.connected"
    class="bar-btn bar-btn--boxed tcc"
    :class="{ 'tcc--none': none, 'tcc--compact': compact }"
    :href="COMFY_CLOUD_BILLING_URL"
    target="_blank"
    rel="noopener noreferrer"
    :aria-label="label"
    data-testid="titlebar-credits"
  >
    <Tooltip :text="label" activator="parent" :describe="false" />
    <v-icon size="18" aria-hidden="true">{{
      none ? "mdi-cloud-alert-outline" : "mdi-cloud-outline"
    }}</v-icon>
    <span>{{ text }}</span>
  </a>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, watch } from "vue";
import { VIcon } from "vuetify/components";
import { useComfyCloudStore } from "../stores/useComfyCloudStore";
import { useFilterStore } from "../stores/useFilterStore";
import { useTasksStore } from "../stores/useTasksStore";
import { COMFY_CLOUD_BILLING_URL } from "../utils/comfyCloud";
import { runKey } from "../utils/gpuMemory";
import Tooltip from "./widgets/Tooltip.vue";

// A narrow window shortens the number (TitleBar): 12,345 is 12.3K.
const props = defineProps({ compact: { type: Boolean, default: false } });

/** Credits are also spent outside PixlStash, so it asks again by itself. */
const REFRESH_MS = 5 * 60 * 1000;

const store = useComfyCloudStore();
const filterStore = useFilterStore();
const tasksStore = useTasksStore();

const known = computed(() => store.credits !== null);
const none = computed(() => known.value && store.credits <= 0);
const text = computed(() => {
  if (!known.value) return "–";
  return new Intl.NumberFormat(
    "en-US",
    props.compact
      ? { notation: "compact", maximumFractionDigits: 1, roundingMode: "trunc" }
      : {},
  ).format(store.credits);
});
const label = computed(() => {
  if (!known.value) {
    return "Comfy Cloud did not say how many credits are left. Open your Comfy Cloud account";
  }
  const left = store.credits.toLocaleString("en-US");
  return none.value
    ? `No Comfy Cloud credits left (${left}). Open your Comfy Cloud account`
    : `${left} Comfy Cloud credits left. Open your Comfy Cloud account`;
});

function refreshIfSeen() {
  if (store.connected && document.visibilityState === "visible") {
    void store.refresh();
  }
}

let timer = null;
onMounted(() => {
  void store.refresh();
  timer = setInterval(refreshIfSeen, REFRESH_MS);
});
onBeforeUnmount(() => clearInterval(timer));

// Connecting and removing change the address runs go to.
watch(
  () => filterStore.comfyuiUrl,
  () => void store.refresh(),
);
// A run that ended has been paid for.
watch(
  () => (tasksStore.comfyuiRuns ?? []).map(runKey),
  (now, before) => {
    if (before.some((run) => !now.includes(run))) refreshIfSeen();
  },
);
</script>

<style scoped>
.tcc {
  flex-shrink: 0;
  text-decoration: none;
  font-variant-numeric: tabular-nums;
}

.tcc--compact {
  gap: var(--space-1);
  padding: 0 var(--space-1);
}

/* The words say it too, so it is not colour alone. */
.tcc--none {
  color: rgb(var(--v-theme-surface-warning));
}
</style>
