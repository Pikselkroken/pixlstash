<template>
  <!-- Settings › Training (#4581): where Train a LoRA trains. The same choice
       as the Models sidebar's slot; Vast.ai unconnected opens its connect
       step rather than becoming the choice. -->
  <SettingsSection title="Where training runs" first>
    <Segmented
      :model-value="store.current"
      full
      :options="OPTIONS"
      aria-label="Where training runs"
      data-testid="training-computer"
      @update:model-value="pick"
    />
    <div class="tcs-line">
      <span class="tcs-status" data-testid="training-computer-status">{{ status }}</span>
      <AppButton
        variant="ghost"
        size="sm"
        data-testid="training-vast-settings"
        @click="store.vastDialogOpen = true"
        >Vast.ai settings…</AppButton
      >
    </div>
    <p v-if="error" class="tcs-error" role="alert">{{ error }}</p>
  </SettingsSection>
</template>

<script setup>
import { computed, onMounted, ref } from "vue";
import {
  gb,
  usd,
  useTrainingComputerStore,
} from "../../stores/useTrainingComputerStore";
import { errorMessage } from "../../utils/apiError";
import AppButton from "../widgets/AppButton.vue";
import Segmented from "../widgets/Segmented.vue";
import SettingsSection from "./SettingsSection.vue";

const OPTIONS = [
  { id: "this", label: "This computer" },
  { id: "vastai", label: "Vast.ai" },
];

const store = useTrainingComputerStore();
const error = ref("");

onMounted(() => store.ensureLoaded());

/** "RTX 4090 · 24 GB", or Vast.ai's credit and limit. */
const status = computed(() => {
  if (store.current === "vastai") {
    const vast = store.vast;
    if (!vast?.connected) return "Vast.ai is not connected.";
    const parts = [
      usd(vast.balance_usd) && `${usd(vast.balance_usd)} credit`,
      usd(vast.limit_usd) && `limit ${usd(vast.limit_usd)} a run`,
    ].filter(Boolean);
    return parts.length ? `Vast.ai · ${parts.join(" · ")}` : "Vast.ai";
  }
  const card = store.listing?.this;
  const parts = [card?.gpu_name, gb(card?.vram_mb)].filter(Boolean);
  return parts.length ? parts.join(" · ") : "No GPU PixlStash can train on here.";
});

async function pick(computer) {
  error.value = "";
  if (computer === store.current) return;
  if (computer === "vastai" && !store.vast?.connected) {
    store.vastDialogOpen = true;
    return;
  }
  try {
    await store.choose(computer);
  } catch (err) {
    error.value = errorMessage(err, "Where training runs could not be changed.");
  }
}
</script>

<style scoped>
.tcs-line {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  margin-top: var(--space-2);
}

.tcs-status {
  flex: 1;
  font-size: var(--text-sm);
  opacity: var(--opacity-text-secondary);
}

.tcs-error {
  margin: var(--space-2) 0 0;
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-surface-error));
}
</style>
