<template>
  <!-- Train a LoRA (#4581): a recipe whose model is gated on HuggingFace
       trains only once its licence is accepted there, by the owner's own
       account. Nothing shows for a recipe anyone may download. -->
  <div v-if="models.length" class="ml" data-testid="tld-licences">
    <FieldLabel>Model licences</FieldLabel>
    <p v-if="noToken" class="ml-note">
      This model needs your own HuggingFace token.
      <button type="button" class="ml-link" @click="openSettings">
        Add it in Settings › Training
      </button>
    </p>
    <ul v-else class="ml-list">
      <li v-for="m in models" :key="m.repo" class="ml-row" :data-repo="m.repo">
        <v-icon
          size="16"
          aria-hidden="true"
          :class="m.access === 'accepted' ? 'ml-ok' : 'ml-todo'"
          >{{
            m.access === "accepted" ? "mdi-check-circle-outline" : "mdi-alert-outline"
          }}</v-icon
        >
        <span class="ml-repo">{{ m.repo }}</span>
        <span v-if="m.access === 'accepted'" class="ml-state">Accepted</span>
        <a
          v-else
          class="ml-link"
          :href="m.url"
          target="_blank"
          rel="noopener noreferrer"
          data-testid="tld-licence-open"
          >{{ m.access === "unknown" ? "Open on HuggingFace" : "Accept on HuggingFace" }}
          <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
        >
      </li>
    </ul>
    <div v-if="!allAccepted && !noToken" class="ml-again">
      <span class="ml-note">Accept it there while signed in, then check again.</span>
      <AppButton
        variant="secondary"
        size="sm"
        :loading="loading"
        data-testid="tld-licence-check"
        @click="load"
        >Check again</AppButton
      >
    </div>
    <p v-if="error" class="ml-error" role="alert">{{ error }}</p>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { VIcon } from "vuetify/components";
import { getModelLicences } from "../../api/trainingComputers";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";
import { useTrainingStore } from "../../stores/useTrainingStore";
import { errorMessage } from "../../utils/apiError";
import AppButton from "../widgets/AppButton.vue";
import FieldLabel from "../widgets/FieldLabel.vue";

const props = defineProps({
  preset: { type: String, default: "" },
});

const computer = useTrainingComputerStore();
const training = useTrainingStore();
const models = ref([]);
const loading = ref(false);
const error = ref("");
let seq = 0;

const noToken = computed(() => models.value.some((m) => m.access === "no_token"));
const allAccepted = computed(() => models.value.every((m) => m.access === "accepted"));

async function load() {
  const mine = ++seq;
  error.value = "";
  // The last recipe's licences are not this one's; Start waits meanwhile.
  models.value = [];
  if (!props.preset) {
    loading.value = false; // an older check's answer no longer resets it
    return;
  }
  loading.value = true;
  try {
    const answer = await getModelLicences(props.preset);
    if (mine === seq) models.value = answer.models || [];
  } catch (err) {
    if (mine === seq) {
      models.value = [];
      error.value = errorMessage(err, "HuggingFace could not be asked about the licence.");
    }
  } finally {
    if (mine === seq) loading.value = false;
  }
}

watch(() => props.preset, load, { immediate: true });

// Start waits until every licence is accepted (the Train dialog reads it).
watch(
  [models, noToken, allAccepted, loading],
  () => {
    if (loading.value) computer.licenceBlock = "Checking the model's licence…";
    else if (!models.value.length) computer.licenceBlock = "";
    else if (noToken.value)
      computer.licenceBlock = "Add your HuggingFace token in Settings › Training.";
    else if (!allAccepted.value)
      computer.licenceBlock = "Accept the model's licence on HuggingFace first.";
    else computer.licenceBlock = "";
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  computer.licenceBlock = "";
});

function openSettings() {
  // As the dialog's own "Set up AI-toolkit first": App.vue opens Settings on
  // the Training tab.
  training.closeDialog();
  training.requestTrainingSettings();
}
</script>

<style scoped>
.ml {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.ml-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.ml-row {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
}

.ml-repo {
  flex: 1;
  min-width: 0;
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ml-ok {
  color: rgb(var(--v-theme-surface-success));
}

.ml-todo {
  color: rgb(var(--v-theme-surface-warning));
}

.ml-state,
.ml-note {
  font-size: var(--text-sm);
  opacity: var(--opacity-text-secondary);
}

.ml-note {
  margin: 0;
}

.ml-again {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.ml-again .ml-note {
  flex: 1;
}

.ml-link {
  color: rgb(var(--v-theme-primary));
  font-size: var(--text-sm);
  background: none;
  border: 0;
  padding: 0;
  cursor: pointer;
}

.ml-error {
  margin: 0;
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-surface-error));
}
</style>
