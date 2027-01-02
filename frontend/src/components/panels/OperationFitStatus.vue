<template>
  <!-- A row's fit on an operation's page: Fits, the reason it does not, or
       that it is being or has yet to be checked. A row that lacks only
       models PixlStash can fetch gets a download button after its words. -->
  <span
    class="ofs"
    :class="{
      'ofs--ok': fit.fits,
      'ofs--no': fit.checked && !fit.fits,
    }"
  >
    <span class="ofs-said">
      <Tooltip v-if="fit.tip" :text="fit.tip" activator="parent" />
      <v-progress-circular
        v-if="fit.busy"
        indeterminate
        size="14"
        width="2"
        aria-hidden="true"
      />
      <v-icon v-else-if="fit.fits" size="14" aria-hidden="true">mdi-check</v-icon>
      <v-icon v-else-if="fit.checked" size="14" aria-hidden="true"
        >mdi-alert-outline</v-icon
      >
      <span>{{ words }}</span>
    </span>
    <AppButton
      v-if="files.length"
      icon-only
      size="sm"
      variant="ghost"
      icon-left="download"
      :loading="busy"
      :tooltip="downloadTip"
      :aria-label="downloadTip"
      data-testid="fit-download"
      @click="start"
    />
  </span>
</template>

<script setup>
import { computed, ref } from "vue";
import { VIcon } from "vuetify/components";

import {
  downloadModels,
  modelBaseName,
} from "../../composables/useModelDownloads";
import { useTasksStore } from "../../stores/useTasksStore";
import { isReadOnly } from "../../utils/apiClient";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";

const props = defineProps({
  /** `{fits, checked, text, tip, pending?, busy?, download?}` from the page. */
  fit: { type: Object, required: true },
});

const tasksStore = useTasksStore();
const starting = ref(false);

const words = computed(() => {
  if (props.fit.busy) return "Checking…";
  if (props.fit.pending) return "Waiting to check";
  return props.fit.text;
});

/** The missing models this row can download; none for a read-only token. */
const files = computed(() =>
  isReadOnly.value || props.fit.busy ? [] : props.fit.download || [],
);
const names = computed(() => files.value.map(modelBaseName));

const busy = computed(
  () =>
    starting.value ||
    names.value.some((file) => tasksStore.runningDownload({ file })),
);

const downloadTip = computed(() =>
  busy.value
    ? `Downloading ${names.value.join(", ")}`
    : `Download ${names.value.join(", ")}`,
);

async function start() {
  if (busy.value) return;
  starting.value = true;
  try {
    await downloadModels(files.value);
  } finally {
    starting.value = false;
  }
}
</script>

<style scoped>
.ofs {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: var(--space-2);
  width: calc(2 * var(--space-9) + var(--space-7));
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.ofs-said {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}

.ofs--ok {
  color: rgb(var(--v-theme-surface-success));
}

.ofs--no {
  color: rgb(var(--v-theme-surface-warning));
}
</style>
