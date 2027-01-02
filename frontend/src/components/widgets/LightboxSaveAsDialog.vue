<template>
  <AppDialog
    :open="open"
    title="Save as"
    :subtitle="mediaNoun"
    size="sm"
    @close="emit('close')"
    @accept="confirm"
  >
    <form class="save-as-form" @submit.prevent="confirm">
      <label for="lightbox-save-as-name" class="save-as-label">Filename</label>
      <div class="save-as-name-field">
        <input
          id="lightbox-save-as-name"
          ref="inputRef"
          v-model="filenameStem"
          class="save-as-input"
          type="text"
          autocomplete="off"
          :aria-invalid="Boolean(error)"
          :aria-describedby="
            error
              ? 'lightbox-save-as-help lightbox-save-as-error'
              : 'lightbox-save-as-help'
          "
          @input="error = ''"
        />
        <span v-if="fixedExtension" class="save-as-extension">
          .{{ fixedExtension }}
        </span>
      </div>
      <p id="lightbox-save-as-help" class="save-as-help">
        Your browser controls the download folder. PixlStash will download the
        original file with this name<span v-if="fixedExtension"
          >; the .{{ fixedExtension }} extension is fixed to preserve its
          format</span
        >.
      </p>
      <p
        v-if="error"
        id="lightbox-save-as-error"
        class="save-as-error"
        role="alert"
      >
        {{ error }}
      </p>
    </form>
    <template #footer>
      <AppButton variant="secondary" @click="emit('close')">Cancel</AppButton>
      <AppButton variant="primary" icon-left="download" @click="confirm">
        Download
      </AppButton>
    </template>
  </AppDialog>
</template>

<script setup>
import { computed, nextTick, ref, watch } from "vue";
import {
  normalizeLightboxSaveAsFilename,
  lightboxSaveAsStem,
} from "../../utils/lightboxSaveAsFilename.js";
import AppButton from "./AppButton.vue";
import AppDialog from "./AppDialog.vue";

const props = defineProps({
  open: { type: Boolean, default: false },
  suggestedName: { type: String, default: "" },
  originalExtension: { type: String, default: "" },
  mediaNoun: { type: String, default: "picture" },
});
const emit = defineEmits(["close", "save"]);
const filenameStem = ref("");
const error = ref("");
const inputRef = ref(null);
const fixedExtension = computed(() =>
  String(props.originalExtension || "")
    .replace(/^\./, "")
    .toLowerCase(),
);

watch(
  [
    () => props.open,
    () => props.suggestedName,
    () => props.originalExtension,
  ],
  ([open]) => {
    if (!open) return;
    filenameStem.value = lightboxSaveAsStem(
      props.suggestedName,
      props.originalExtension,
    );
    error.value = "";
    nextTick(() => inputRef.value?.select());
  },
  { immediate: true },
);

function confirm() {
  const result = normalizeLightboxSaveAsFilename(
    filenameStem.value,
    props.originalExtension,
  );
  if (result.error) {
    error.value = result.error;
    inputRef.value?.focus();
    return;
  }
  emit("save", result.filename);
}
</script>

<style scoped>
.save-as-form {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.save-as-label {
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
}

.save-as-name-field {
  display: flex;
  align-items: center;
  width: 100%;
  height: var(--control-h-bar);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-input-background));
  color: rgb(var(--v-theme-on-surface));
}

/* The input inside is borderless and outline-less, so the field box carries
   the one focus ring. */
.save-as-name-field:focus-within {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  box-shadow: var(--focus-glow);
}

.save-as-input {
  min-width: 0;
  height: 100%;
  flex: 1;
  padding: 0 0 0 var(--space-3);
  border: 0;
  outline: none;
  background: transparent;
  color: inherit;
}

.save-as-extension {
  flex: none;
  padding: 0 var(--space-3) 0 var(--space-1);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  user-select: none;
}

.save-as-help,
.save-as-error {
  margin: 0;
  font-size: var(--text-xs);
}

.save-as-help {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.save-as-error {
  color: rgb(var(--v-theme-surface-error));
}
</style>
