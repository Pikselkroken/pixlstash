<template>
  <!-- Settings › Training (#4581): the owner's own HuggingFace token. Local
       runs are given it; a rented machine never is. One row until the owner
       adds a token, so the pane still fits without scrolling. -->
  <SettingsSection title="HuggingFace token">
    <div class="hft-line" data-testid="hf-token-section">
      <span class="hft-text">{{
        connected
          ? "A token is stored. Training on this computer uses it; a rented machine only when you allow it in Vast.ai settings."
          : "None stored. Only some models need one."
      }}</span>
      <AppButton
        v-if="connected"
        variant="ghost"
        size="sm"
        :disabled="busy"
        data-testid="hf-token-remove"
        @click="remove"
        >Remove</AppButton
      >
      <AppButton
        v-else-if="!adding"
        variant="secondary"
        size="sm"
        data-testid="hf-token-add"
        @click="adding = true"
        >Add…</AppButton
      >
    </div>
    <div v-if="adding && !connected" class="hft">
      <a class="hft-link" :href="newTokenUrl" target="_blank" rel="noopener noreferrer"
        >Make a read token on HuggingFace
        <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
      >
      <div class="hft-row">
        <AppInput
          v-model="token"
          type="password"
          label="Token"
          mono
          autofocus
          :error="error"
          data-testid="hf-token-input"
        />
        <AppButton variant="ghost" :disabled="busy" @click="cancel">Cancel</AppButton>
        <AppButton
          variant="primary"
          :disabled="busy || !token.trim()"
          data-testid="hf-token-save"
          @click="save"
          >Save</AppButton
        >
      </div>
      <p class="hft-note">
        It stays on this PixlStash server, unless you let a rented machine use it, and is
        never shown again.
      </p>
    </div>
  </SettingsSection>
</template>

<script setup>
import { computed, onMounted, ref } from "vue";
import { VIcon } from "vuetify/components";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";
import { errorMessage } from "../../utils/apiError";
import AppButton from "../widgets/AppButton.vue";
import AppInput from "../widgets/AppInput.vue";
import SettingsSection from "./SettingsSection.vue";

const store = useTrainingComputerStore();
const connected = computed(() => Boolean(store.huggingface?.connected));
const newTokenUrl = computed(
  () =>
    store.huggingface?.new_token_url ||
    "https://huggingface.co/settings/tokens/new?tokenType=read",
);
const adding = ref(false);
const token = ref("");
const error = ref("");
const busy = ref(false);

onMounted(() => store.ensureLoaded());

function cancel() {
  adding.value = false;
  token.value = "";
  error.value = "";
}

async function save() {
  if (busy.value || !token.value.trim()) return;
  busy.value = true;
  error.value = "";
  try {
    await store.saveHuggingFaceToken(token.value.trim());
    token.value = "";
    adding.value = false;
  } catch (err) {
    error.value = errorMessage(err, "The token could not be saved.");
  } finally {
    busy.value = false;
  }
}

async function remove() {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    await store.forgetHuggingFace();
  } catch (err) {
    error.value = errorMessage(err, "The token could not be removed.");
  } finally {
    busy.value = false;
  }
}
</script>

<style scoped>
.hft {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.hft-row {
  display: flex;
  align-items: flex-end;
  gap: var(--space-2);
}

.hft-row > :first-child {
  flex: 1;
}

.hft-line {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.hft-text {
  flex: 1;
  font-size: var(--text-sm);
}

.hft-link {
  color: rgb(var(--v-theme-primary));
  font-size: var(--text-sm);
}

.hft-note {
  margin: 0;
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}
</style>
