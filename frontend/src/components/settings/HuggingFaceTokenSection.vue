<template>
  <!-- Settings › Training (#4581): the owner's own HuggingFace token. Local
       runs are given it; a rented machine never is. -->
  <SettingsSection
    title="HuggingFace token"
    desc="Some models can only be downloaded with an accepted licence and your own token. Make a read-only token on HuggingFace and paste it here. It stays on this PixlStash server, is used by training on this computer only, and is never shown again."
  >
    <div class="hft" data-testid="hf-token-section">
      <template v-if="connected">
        <span class="hft-ok" data-testid="hf-token-connected">
          <v-icon size="16" aria-hidden="true">mdi-check-circle-outline</v-icon>
          A token is stored.
        </span>
        <AppButton
          variant="ghost"
          size="sm"
          :disabled="busy"
          data-testid="hf-token-remove"
          @click="remove"
          >Remove</AppButton
        >
      </template>
      <template v-else>
        <a
          class="hft-link"
          :href="newTokenUrl"
          target="_blank"
          rel="noopener noreferrer"
          >Make a read token on HuggingFace
          <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
        >
        <div class="hft-row">
          <AppInput
            v-model="token"
            type="password"
            label="Token"
            mono
            :error="error"
            data-testid="hf-token-input"
          />
          <AppButton
            variant="secondary"
            :disabled="busy || !token.trim()"
            data-testid="hf-token-save"
            @click="save"
            >Save</AppButton
          >
        </div>
      </template>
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
const token = ref("");
const error = ref("");
const busy = ref(false);

onMounted(() => store.ensureLoaded());

async function save() {
  if (busy.value || !token.value.trim()) return;
  busy.value = true;
  error.value = "";
  try {
    await store.saveHuggingFaceToken(token.value.trim());
    token.value = "";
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

.hft-ok {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  font-size: var(--text-sm);
}

.hft-link {
  color: rgb(var(--v-theme-primary));
  font-size: var(--text-sm);
}
</style>
