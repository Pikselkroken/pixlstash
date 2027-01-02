<template>
  <AppButton
    v-if="!isReadOnly"
    class="cub-btn"
    size="sm"
    variant="secondary"
    icon-left="cloud-upload-outline"
    :loading="busy"
    :aria-label="busy ? `Uploading ${name} to Comfy Cloud` : `Upload ${name} to Comfy Cloud`"
    data-testid="cloud-upload"
    @click="start"
    >{{ busy ? "Uploading…" : "Upload to Comfy Cloud" }}</AppButton
  >
</template>

<script setup>
/**
 * Send one LoRA from the shelf to the owner's Comfy Cloud account
 * (`POST /comfyui/connections/cloud/loras`).
 *
 * Shown beside a LoRA a run on Comfy Cloud lacks, only where the server gave
 * its `upload_sha256`. It says where the file goes in words rather than an
 * icon: the file leaves this computer.
 */
import { computed, ref } from "vue";

import { uploadCloudLora } from "../../api/comfyui";
import { modelBaseName } from "../../composables/useModelDownloads";
import { DEFAULT_TIMEOUTS, useNoticeStore } from "../../stores/useNoticeStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { isReadOnly } from "../../utils/apiClient";
import { errorDetail } from "../../utils/apiError";
import AppButton from "./AppButton.vue";

const props = defineProps({
  /** The LoRA as the workflow's loader spells it. */
  file: { type: String, required: true },
  /** Which file on the shelf it is. */
  sha256: { type: String, required: true },
});

const tasksStore = useTasksStore();
const notices = useNoticeStore();
const starting = ref(false);

const name = computed(() => modelBaseName(props.file));
const busy = computed(
  () => starting.value || Boolean(tasksStore.runningUpload(props.sha256)),
);

async function start() {
  if (busy.value) return;
  starting.value = true;
  try {
    tasksStore.uploadStarted(await uploadCloudLora(props.sha256));
    notices.push({
      level: "info",
      text: `Uploading ${name.value} to Comfy Cloud.`,
      action: {
        label: "Show",
        handler: () => useSidebarStore().showTasksTab(),
      },
      timeout: DEFAULT_TIMEOUTS.info,
      key: `cloud-upload-started-${props.sha256}`,
    });
  } catch (err) {
    notices.error(errorDetail(err) || `Could not upload ${name.value}.`, {
      key: `cloud-upload-refused-${props.sha256}`,
    });
  } finally {
    starting.value = false;
  }
}
</script>

<style scoped>
/* It sits in a line of text, after the file's name. */
.cub-btn {
  vertical-align: middle;
  margin-left: var(--space-2);
}
</style>
