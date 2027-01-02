<template>
  <!-- Settings › Training (#4581): the folder every trained LoRA lands in,
       local or rented. PixlStash's own until the owner picks; the old one
       stays on the shelf when they change it. -->
  <SettingsSection title="Trained LoRAs go to">
    <div class="tos-row">
      <span
        class="tos-path"
        :class="{ 'tos-path--bad': folder?.problem }"
        data-testid="training-output-path"
        >{{ folder?.path || "…" }}</span
      >
      <AppButton
        v-if="!folder?.problem"
        variant="secondary"
        size="sm"
        :disabled="busy || !folder"
        data-testid="training-output-change"
        @click="browseOpen = true"
        >Change…</AppButton
      >
      <AppButton
        v-else
        variant="primary"
        size="sm"
        :disabled="busy"
        data-testid="training-output-change"
        @click="browseOpen = true"
        >Choose another…</AppButton
      >
    </div>
    <div
      v-if="folder?.problem"
      class="tos-warn"
      role="alert"
      data-testid="training-output-problem"
    >
      <span class="tos-warn__text"
        >{{ folder.problem }} No run can start until it goes somewhere this
        computer can write.</span
      >
      <AppButton
        variant="ghost"
        size="sm"
        :disabled="busy"
        data-testid="training-output-default"
        @click="useDefault"
        >Use PixlStash's folder</AppButton
      >
    </div>
    <p v-else class="tos-hint">
      Every run lands here, trained on this computer or rented, and the model
      shelf shows it. Change it, and the old folder stays on the shelf.
    </p>
    <p v-if="error" class="tos-error" role="alert">{{ error }}</p>
    <FolderBrowser
      :open="browseOpen"
      :initial-path="folder?.problem ? null : folder?.path"
      allow-create-folder
      @select="choose"
      @close="browseOpen = false"
    />
  </SettingsSection>
</template>

<script setup>
import { onMounted, ref } from "vue";
import { getTrainingOutputFolder, setTrainingOutputFolder } from "../../api/training";
import { useTrainingStore } from "../../stores/useTrainingStore";
import { errorMessage } from "../../utils/apiError";
import FolderBrowser from "../editors/FolderBrowser.vue";
import AppButton from "../widgets/AppButton.vue";
import SettingsSection from "./SettingsSection.vue";

const training = useTrainingStore();
const folder = ref(null);
const busy = ref(false);
const error = ref("");
const browseOpen = ref(false);

onMounted(async () => {
  try {
    folder.value = await getTrainingOutputFolder();
  } catch (err) {
    error.value = errorMessage(err, "Where trained LoRAs go could not be read.");
  }
});

async function save(path) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    folder.value = await setTrainingOutputFolder(path);
    refreshToolkitCard();
  } catch (err) {
    error.value = errorMessage(err, "That folder could not be used.");
  } finally {
    busy.value = false;
  }
}

/** The AI-toolkit card below names this folder and counts its runs too. */
async function refreshToolkitCard() {
  if (!training.aiToolkitConfigured) return;
  try {
    await training.fetchInstallStatus();
  } catch (err) {
    console.warn("[settings] could not read the AI-toolkit folders", err);
  }
}

function choose(path) {
  browseOpen.value = false;
  save(path);
}

function useDefault() {
  save(null);
}
</script>

<style scoped>
.tos-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.tos-path {
  flex: 1;
  min-width: 0;
  padding: var(--space-2) var(--space-3);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-sm);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tos-path--bad {
  text-decoration: line-through;
  opacity: var(--opacity-text-secondary);
}

.tos-hint {
  margin: var(--space-2) 0 0;
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.tos-warn {
  display: flex;
  align-items: flex-start;
  gap: var(--space-3);
  margin-top: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border: 1px solid rgb(var(--v-theme-surface-warning));
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-warning), 0.12);
  font-size: var(--text-sm);
}

.tos-warn__text {
  flex: 1;
}

.tos-error {
  margin: var(--space-2) 0 0;
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-surface-error));
}
</style>
