<template>
  <!-- New set and Edit set (design D v2, sections 3 and 5). New set starts empty
       or as a copy of the set in view, and takes the next colour in the cycle:
       it offers no colour choice. Edit set renames and recolours; Delete sits at
       the left of its footer. -->
  <AppDialog
    :open="open"
    :title="mode === 'new' ? 'New set' : 'Edit set'"
    :subtitle="characterName"
    size="sm"
    @close="emit('close')"
  >
    <form class="skin-set-dialog" @submit.prevent="save">
      <AppInput
        v-model="name"
        label="Name"
        autofocus
        autoselect
        :error="nameError"
        data-testid="skin-set-name"
      />
      <fieldset v-if="mode === 'new'" class="skin-set-dialog__group">
        <legend class="section-label">Start from</legend>
        <label class="skin-set-dialog__radio">
          <input v-model="start" type="radio" value="empty" name="skin-set-start" />
          Empty
        </label>
        <label v-if="copySource" class="skin-set-dialog__radio">
          <input v-model="start" type="radio" value="copy" name="skin-set-start" />
          Copy of {{ copySource.name }}
        </label>
        <p v-if="start === 'copy'" class="skin-set-dialog__note">
          A copy uses the same layers at the same strengths and order. Its layers stay
          shared until you make one its own.
        </p>
      </fieldset>
      <fieldset v-if="mode === 'edit'" class="skin-set-dialog__group">
        <legend class="section-label">Colour</legend>
        <div class="skin-set-dialog__swatches" role="radiogroup" aria-label="Colour">
          <button
            v-for="(swatch, index) in swatches"
            :key="index"
            type="button"
            class="skin-set-dialog__swatch"
            role="radio"
            :aria-checked="colour === index ? 'true' : 'false'"
            :aria-label="swatch.label"
            :style="{ background: swatch.value }"
            @click="colour = index"
          ></button>
        </div>
      </fieldset>
    </form>
    <template #footer>
      <AppButton
        v-if="mode === 'edit'"
        variant="danger"
        data-testid="skin-set-delete"
        class="skin-set-dialog__delete"
        @click="emit('delete')"
        >Delete</AppButton
      >
      <AppButton variant="ghost" @click="emit('close')">Cancel</AppButton>
      <AppButton variant="primary" :disabled="!canSave" data-testid="skin-set-save" @click="save">{{
        mode === "new" ? "Create set" : "Save"
      }}</AppButton>
    </template>
  </AppDialog>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";
import { SET_COLORS } from "../../utils/setAppearance.js";
import { nextSetColourIndex } from "../../utils/skinDetail.js";

/**
 * @emits save({name, colour, copy_of?}) - New set (`copy_of` when copying) or
 *   Edit set's changed fields. The section does the request.
 * @emits delete - Edit set only; the section opens the delete confirm.
 */
const props = defineProps({
  open: { type: Boolean, default: false },
  mode: { type: String, default: "new", validator: (v) => ["new", "edit"].includes(v) },
  characterName: { type: String, default: "" },
  // Edit: the set being edited.
  set: { type: Object, default: null },
  // New: the set in view, the copy source. `copy` starts the set as a copy.
  copy: { type: Boolean, default: false },
  // New: every set of the person, for the next colour in the cycle (the set's colour, not chosen).
  sets: { type: Array, default: () => [] },
});

const emit = defineEmits(["close", "save", "delete"]);

const swatches = SET_COLORS;
const name = ref("");
const colour = ref(0);
const start = ref("empty");

const copySource = computed(() => (props.mode === "new" ? props.set : null));

const nameError = computed(() =>
  name.value.trim() ? false : "Give the set a name.",
);
const canSave = computed(() => !nameError.value);

watch(
  () => props.open,
  (isOpen) => {
    if (!isOpen) return;
    if (props.mode === "edit" && props.set) {
      name.value = props.set.name;
      colour.value = props.set.colour;
      start.value = "empty";
    } else {
      name.value = "";
      colour.value = nextSetColourIndex(props.sets);
      start.value = props.copy && props.set ? "copy" : "empty";
    }
  },
  { immediate: true },
);

function save() {
  if (!canSave.value) return;
  const body = { name: name.value.trim(), colour: colour.value };
  if (props.mode === "new" && start.value === "copy" && copySource.value) {
    body.copy_of = copySource.value.id;
  }
  emit("save", body);
}
</script>

<style scoped>
.skin-set-dialog {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.skin-set-dialog__group {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin: 0;
  padding: 0;
  border: 0;
  min-width: 0;
}

.skin-set-dialog__radio {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
}

.skin-set-dialog__note {
  margin: 0;
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.skin-set-dialog__swatches {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.skin-set-dialog__swatch {
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  border-radius: var(--radius-pill);
  border: 2px solid transparent;
  cursor: pointer;
}

.skin-set-dialog__swatch[aria-checked="true"] {
  border-color: rgb(var(--v-theme-on-surface));
}

/* High Contrast replaced every fill with Canvas and drew every border alike.
   A swatch keeps its colour, and the chosen one gets the Highlight edge. */
@media (forced-colors: active) {
  .skin-set-dialog__swatch {
    forced-color-adjust: none;
  }
  .skin-set-dialog__swatch[aria-checked="true"] {
    border-color: Highlight;
  }
}

.skin-set-dialog__swatch:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
}

.skin-set-dialog__delete {
  margin-right: auto;
}
</style>
