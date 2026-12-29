<template>
  <AppDialog
    :open="open"
    :title="replace ? 'Change the Comfy Cloud key' : 'Connect Comfy Cloud'"
    size="sm"
    @close="emit('close')"
  >
    <div class="ccc">
      <p class="ccc__lead">
        Run workflows on Comfy Cloud's machines instead of your own. It needs a
        paid Comfy Cloud plan, and each run uses its credits.
      </p>
      <p class="ccc__lead" data-testid="comfy-cloud-own-models">
        To use your own LoRAs there, Comfy Cloud needs its Creator or Pro plan.
        This is Comfy Cloud's rule, not PixlStash's.
      </p>
      <AppInput
        ref="field"
        v-model="apiKey"
        label="API key"
        type="password"
        mono
        autofocus
        :error="error"
        :disabled="busy"
        data-testid="comfy-cloud-key"
        @enter="connect"
      />
      <a
        class="ccc__link"
        :href="COMFY_CLOUD_KEYS_URL"
        target="_blank"
        rel="noopener noreferrer"
      >
        Get an API key
        <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon>
      </a>
      <p class="ccc__note">
        The key stays on the computer PixlStash runs on. Pictures a run uses
        are uploaded to Comfy Cloud as they are, with any details saved in the
        file.
      </p>
    </div>
    <template #footer>
      <AppButton key-hint="esc" :disabled="busy" @click="emit('close')"
        >Cancel</AppButton
      >
      <AppButton
        variant="primary"
        key-hint="enter"
        :loading="busy"
        :disabled="!apiKey.trim()"
        data-testid="comfy-cloud-connect"
        @click="connect"
        >{{ replace ? "Save" : "Connect" }}</AppButton
      >
    </template>
  </AppDialog>
</template>

<script setup>
/**
 * Connect Comfy Cloud: one key, checked by the server before anything is
 * saved. Runs go to Comfy Cloud from then on, so the config store follows here,
 * whichever screen opened the dialog. With `replace`, it is connected already
 * and the new key takes the old one's place.
 */
import { nextTick, ref } from "vue";
import { VIcon } from "vuetify/components";

import { connectComfyCloud } from "../../api/comfyui";
import { useFilterStore } from "../../stores/useFilterStore";
import { errorMessage } from "../../utils/apiError";
import { COMFY_CLOUD_KEYS_URL } from "../../utils/comfyCloud";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";

defineProps({
  open: { type: Boolean, default: false },
  replace: { type: Boolean, default: false },
});

const emit = defineEmits(["close", "connected"]);

const filterStore = useFilterStore();
const apiKey = ref("");
const error = ref("");
const busy = ref(false);
const field = ref(null);

async function connect() {
  const key = apiKey.value.trim();
  if (!key || busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    const list = await connectComfyCloud(key);
    apiKey.value = "";
    const current = list.connections.find((c) => c.id === list.current);
    filterStore.comfyuiUrl = current?.url || filterStore.comfyuiUrl;
    filterStore.comfyuiConfigured = true;
    emit("connected", list);
  } catch (err) {
    // Not the error itself: the request it carries holds the key.
    console.warn("[workflows] could not connect Comfy Cloud", err?.response?.status);
    error.value = errorMessage(err, "Could not connect Comfy Cloud.");
  } finally {
    busy.value = false;
  }
  if (error.value) {
    // Selected, so pasting another key replaces this one.
    await nextTick();
    field.value?.select();
  }
}
</script>

<style scoped>
.ccc {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.ccc__lead {
  margin: 0;
  font-size: var(--text-base);
}

.ccc__link {
  display: inline-flex;
  align-items: center;
  align-self: flex-start;
  gap: var(--space-1);
  font-size: var(--text-sm);
  font-weight: var(--weight-medium);
  color: rgb(var(--v-theme-on-surface));
  text-decoration: underline;
}

.ccc__note {
  margin: 0;
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
</style>
