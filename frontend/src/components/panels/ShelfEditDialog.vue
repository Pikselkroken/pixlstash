<template>
  <AppDialog
    :open="Boolean(verb)"
    :title="title"
    :subtitle="subtitle"
    @close="emit('close')"
  >
    <!-- Rename and Set base model are one field each; Set kind is a choice plus
         one conditional field. Three dialogs would be three copies of the same
         footer, the same Enter handling and the same in-flight guard. -->
    <label v-if="verb === 'rename'" class="sed-field">
      <span class="sed-label">Name</span>
      <input
        ref="firstFieldEl"
        v-model="name"
        class="sed-input"
        type="text"
        placeholder="Leave empty to use the filename"
        @keydown.enter.prevent="!isImeKey($event) && submit()"
      />
    </label>

    <label v-else-if="verb === 'base-model'" class="sed-field">
      <span class="sed-label">Base model</span>
      <!-- Completing, never constraining: the column is free text and anything
           typed here is stored verbatim whether the list knows it or not. -->
      <BaseModelInput
        ref="firstFieldEl"
        v-model="baseModel"
        class="sed-input"
        placeholder="e.g. FLUX.2, SDXL 1.0. Leave empty to clear it"
        @confirm="submit"
      />
    </label>

    <!-- A div, not a wrapping label like its neighbours: the hint sits inside
         the block, and a wrapping label would read it out as part of the
         field's name. -->
    <div v-else-if="verb === 'trigger-words'" class="sed-field">
      <label class="sed-label" for="sed-trigger-words">Trigger words</label>
      <!-- A textarea, because a file trained on tagged captions records its
           whole tag table and a one-line field would show the first few of
           several hundred. Enter still applies: these are words, not prose. -->
      <textarea
        ref="firstFieldEl"
        id="sed-trigger-words"
        v-model="triggerText"
        class="sed-input sed-textarea"
        rows="2"
        placeholder="e.g. ohwx"
        aria-describedby="sed-trigger-hint"
        @input="triggerTouched = true"
        @keydown.enter.exact="onTriggerEnter"
      ></textarea>
      <!-- The instruction lives here and not in the placeholder, which is gone
           the moment the field has a value - and it usually opens with one. -->
      <span id="sed-trigger-hint" class="sed-hint sed-hint--below">
        {{ triggerHint }}
      </span>
    </div>

    <template v-else-if="verb === 'kind'">
      <fieldset class="sed-field sed-fieldset">
        <legend class="sed-label">What these files are</legend>
        <label
          v-for="option in FILE_KINDS"
          :key="option.value"
          class="sed-radio"
        >
          <input v-model="fileKind" type="radio" :value="option.value" />
          <span>{{ option.label }}</span>
        </label>
      </fieldset>

      <!-- An adapter must name its algorithm: the hub carries
           `CHECK (file_kind <> 'adapter' OR kind IS NOT NULL)`, so a file with
           none would be refused by the server. Asking here is the difference
           between a form field and a rejected request. -->
      <label v-if="fileKind === 'adapter'" class="sed-field">
        <span class="sed-label">Algorithm</span>
        <input
          v-model="kind"
          class="sed-input"
          type="text"
          placeholder="lora, lokr, loha, dora, oft…"
          @keydown.enter.prevent="!isImeKey($event) && submit()"
        />
      </label>

      <!-- What it is FOR, which is a different question from what it IS: one
           repo can caption and detect. The Kind column has always shown these
           words on rows PixlStash classified, so leaving them out of the editor
           put a value on screen that the reader could not correct. Checkboxes
           rather than radios because the set is genuinely plural, and untouched
           they are not sent at all. -->
      <fieldset class="sed-field sed-fieldset">
        <legend class="sed-label">What these files are for</legend>
        <p class="sed-hint">Optional. Leave empty if they are not a tool.</p>
        <label
          v-for="option in CAPABILITIES"
          :key="option"
          class="sed-radio"
        >
          <Tooltip
            :text="`File these under ${capabilityLabel(option)} on the Feature axis.`"
            activator="parent"
          />
          <input
            type="checkbox"
            :checked="capabilities.includes(option)"
            @change="toggleCapability(option, $event.target.checked)"
          />
          <span>{{ capabilityLabel(option) }}</span>
        </label>
        <p v-if="capabilitiesDiffer" class="sed-hint">
          The selected models are not filed the same way. Ticking a box sets all
          of them.
        </p>
      </fieldset>
    </template>

    <!-- The first of the shelf's two confirmations, shown inline rather than as
         a second dialog: it is a property of the selection the reader is
         already looking at, and stacking a prompt on a form is how people learn
         to click through prompts. -->
    <p v-if="overwriteWarning" class="sed-warning" role="status">
      {{ overwriteWarning }}
    </p>

    <template #footer>
      <AppButton variant="ghost" key-hint="esc" @click="emit('close')">
        Cancel
      </AppButton>
      <AppButton
        variant="primary"
        key-hint="enter"
        :loading="working"
        :disabled="!canSubmit"
        @click="submit"
      >
        {{ confirmLabel }}
      </AppButton>
    </template>
  </AppDialog>
</template>

<script setup>
// Four of the shelf's verbs, one dialog (shelf plan F3).
//
// Rename, Set base model, Set kind and Set trigger words write one curated
// column each and differ only in which one, exactly as `PATCH /models` does on
// the other side. The
// dialog mirrors the route rather than inventing a shape of its own, so there
// is one place where "which fields does this verb send" is decided.
//
// It sends ONLY the field its verb owns. That is the whole reason the route
// distinguishes an absent field from a null one: Set base model across a
// selection must not blank the names in it.

import { computed, nextTick, ref, watch } from "vue";

import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import BaseModelInput from "../widgets/BaseModelInput.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { useModelShelfStore } from "../../stores/useModelShelfStore";
import {
  adapterKindKey,
  capabilityLabel,
  recordedTriggerWords,
} from "../../utils/modelShelf";
import { isImeKey } from "../../utils/keyboard";

const props = defineProps({
  /**
   * `rename` | `base-model` | `kind` | `trigger-words`, or `""` when the
   * dialog is closed.
   */
  verb: { type: String, default: "" },
});
const emit = defineEmits(["close"]);

const store = useModelShelfStore();

// The support kinds are correctable like the rest, and are the two most likely
// to need it: they are read off the folder the file sits in, so one kept outside
// the usual layout gets whatever that folder says.
const FILE_KINDS = [
  { value: "adapter", label: "Adapter (LoRA and friends)" },
  { value: "checkpoint", label: "Checkpoint (a base model)" },
  { value: "vae", label: "VAE" },
  { value: "text_encoder", label: "Text encoder" },
  { value: "controlnet", label: "ControlNet" },
  { value: "upscaler", label: "Upscaler" },
  { value: "unknown", label: "Unclassified" },
];

// The features a model may be filed under, in the shelf's own vocabulary. Two
// of the eight stored values are missing on purpose and the server refuses them
// too: `checkpoint` is what the file IS and the radios above already ask it,
// and `other` is the classifier's shrug, which an empty set says without
// printing a heading for it.
const CAPABILITIES = [
  "captioner",
  "tagger",
  "detector",
  "face",
  "search",
  "scorer",
];

/** Past this many words the field no longer shows them all, so it counts them. */
const TRIGGER_COUNT_FROM = 12;

const name = ref("");
// What the name field opened with on ONE row: the name it shows, which may only
// be derived, so submitting it untouched must write nothing. Null on several
// rows, where an empty field is a real answer (clear every name).
let nameSeed = null;
const baseModel = ref("");
const kind = ref("");
const fileKind = ref("adapter");
const capabilities = ref([]);
// Untouched, the set is not sent at all. A dialog that always posted it would
// flatten a mixed selection onto whatever the first row happened to say, on a
// verb the reader opened to change the file kind.
const capabilitiesTouched = ref(false);
const capabilitiesDiffer = ref(false);
const triggerText = ref("");
// The same two flags the capabilities carry, for the same reason. An empty
// field is a real answer here - "this LoRA needs no trigger word" - so an
// untouched one must not be sent: a selection that does not agree opens empty,
// and applying that would blank every row on a verb the reader only opened to
// look at. Untouched, the field writes nothing at all.
const triggerTouched = ref(false);
const triggerDiffer = ref(false);
const working = ref(false);
const firstFieldEl = ref(null);

function toggleCapability(capability, on) {
  capabilitiesTouched.value = true;
  const next = capabilities.value.filter((item) => item !== capability);
  // Appended, never re-sorted: the order is what the server stores and what the
  // Kind column reads primary-first, so the first box ticked is the word the
  // row shows.
  capabilities.value = on ? [...next, capability] : next;
}

const count = computed(() => store.selectedRows.length);

const title = computed(
  () =>
    ({
      rename: "Rename model",
      "base-model": "Set base model",
      kind: "Set kind",
      "trigger-words": "Set trigger words",
    })[props.verb] || "",
);

const subtitle = computed(() => {
  if (props.verb === "rename") return store.selectedRows[0]?.name?.text || "";
  return `${count.value.toLocaleString()} ${count.value === 1 ? "model" : "models"} selected`;
});

const confirmLabel = computed(() =>
  props.verb === "rename" ? "Rename" : `Apply to ${count.value}`,
);

/**
 * The bulk base-model overwrite prompt.
 *
 * Named as a count of what will be REPLACED rather than of what is selected:
 * "12 selected" is something the reader can already see, and the number that
 * decides whether this was a mistake is how many recorded values are about to
 * be gone. There is no undo, so this sentence is the whole safety net.
 *
 * A row whose base model is only GUESSED (`base_model` null, a canonical label
 * shown with a `guessed` tag) is not counted: replacing a guess loses nothing
 * the file or a person stated.
 */
const overwriteWarning = computed(() => {
  if (props.verb === "trigger-words") {
    // Per MODEL, a ticked stack expanded into its members: the write reaches
    // every file in a run, so one selected row can still be a bulk overwrite.
    if (store.selectedModels.length < 2) return "";
    // The person's name served as a default is not on record, so writing over
    // it loses nothing - the same exclusion a guessed base model gets.
    const next = typedTriggerWords.value.join("\n");
    const replacing = store.selectedModels.filter((row) => {
      const recorded = recordedTriggerWords(row);
      return recorded.length && recorded.join("\n") !== next;
    }).length;
    if (!replacing || !triggerTouched.value) return "";
    // "files", not "of them": a selected run is one row and several files.
    return `This replaces the trigger words recorded on ${replacing} ${replacing === 1 ? "file" : "files"}. There is no undo.`;
  }
  if (props.verb !== "base-model" || count.value < 2) return "";
  const replacing = store.selectedRows.filter(
    (row) => row.base_model && row.base_model !== baseModel.value,
  ).length;
  if (!replacing) return "";
  return `This replaces the base model recorded on ${replacing} of them. There is no undo.`;
});

/**
 * The field as the list the route takes: split on commas and line breaks,
 * because a phrase ("photo of ohwx") is one trigger and has spaces in it.
 */
const typedTriggerWords = computed(() =>
  triggerText.value
    .split(/[,\n]/)
    .map((word) => word.trim())
    .filter(Boolean),
);

/**
 * The line under the trigger field: how to write several, and what an empty
 * field means - NO trigger word, which is an answer in its own right (a style
 * LoRA has none) and not a way back to the person's name.
 */
const triggerHint = computed(() => {
  if (triggerDiffer.value && !triggerTouched.value) {
    return "The selected models do not share trigger words. Typing here sets all of them.";
  }
  const rows = store.selectedModels;
  const fallback = rows[0]?.trigger_words?.[0];
  const allDefault =
    rows.length > 0 &&
    rows.every(
      (row) =>
        row.trigger_words_source === "character" &&
        row.trigger_words?.[0] === fallback,
    );
  if (allDefault && !triggerTouched.value) {
    return `Nothing is set yet, so the name of the person ${rows.length === 1 ? "this is" : "these are"} assigned to is used. Leave empty for no trigger word.`;
  }
  const listed = typedTriggerWords.value.length;
  return `${listed > TRIGGER_COUNT_FROM ? `${listed.toLocaleString()} words. ` : ""}Separate several with commas. Leave empty for no trigger word.`;
});

const canSubmit = computed(() => {
  if (working.value || !count.value) return false;
  // An adapter without an algorithm is refused by the hub's own CHECK, so the
  // button is the honest place to say so rather than the error that follows.
  if (props.verb === "kind" && fileKind.value === "adapter") {
    return Boolean(kind.value.trim() || everySelectedRowAlreadyHasAKind.value);
  }
  return true;
});

// Folded, not `Boolean(row.kind)`: the hub CHECK makes an adapter's kind NOT
// NULL but not non-empty, so a whitespace-only one is truthy and would count as
// already set - leaving Save enabled on a verb with nothing to write.
const everySelectedRowAlreadyHasAKind = computed(() =>
  store.selectedRows.every((row) => Boolean(adapterKindKey(row.kind))),
);

// Seed from the selection on open, so the field shows what is there now rather
// than an empty box the reader has to interpret as "unset" or "unchanged".
watch(
  () => props.verb,
  async (verb) => {
    if (!verb) return;
    const rows = store.selectedRows;
    nameSeed =
      rows.length === 1
        ? rows[0].name?.text || rows[0].display_name || ""
        : null;
    name.value = nameSeed ?? "";
    const shared = rows.every((row) => row.base_model === rows[0]?.base_model);
    baseModel.value = shared ? rows[0]?.base_model || "" : "";
    fileKind.value = rows[0]?.file_kind || "adapter";
    // Compared FOLDED. The shelf now draws `lora` and `LoRA` under one group
    // header, in one checkbox, with both Kind cells reading `LoRA`, so a raw
    // comparison here opened this field blank on a selection the rest of the
    // screen presents as one algorithm - and blank means "they disagree".
    // Seeded with the first row's own spelling, so saving converges the two.
    const sharedKind = rows.every(
      (row) => adapterKindKey(row.kind) === adapterKindKey(rows[0]?.kind),
    );
    kind.value = sharedKind ? rows[0]?.kind || "" : "";
    // Seeded from the selection when it agrees, and left EMPTY when it does not
    // - with a line saying so, because an empty box that means "they differ"
    // and an empty box that means "none" are the same box otherwise.
    const sets = rows.map((row) =>
      (Array.isArray(row.capabilities) ? row.capabilities : []).join(","),
    );
    capabilitiesDiffer.value = sets.some((set) => set !== sets[0]);
    capabilities.value = capabilitiesDiffer.value
      ? []
      : (rows[0]?.capabilities || []).filter((c) => CAPABILITIES.includes(c));
    capabilitiesTouched.value = false;
    // What each row is showing, the person's name standing in as a default
    // included: the field has to read as the chip does, or emptying it - which
    // means "none" - could not be told from leaving the default alone. Seeding
    // a default is safe because an untouched field is never written.
    // Read off every MODEL the write will reach, not the rows on screen: a
    // collapsed run is one row carrying its cover's words, and seeding from
    // that alone would present six files as agreeing when one of them does.
    const triggers = store.selectedModels.map((row) =>
      (Array.isArray(row.trigger_words) ? row.trigger_words : []).join(", "),
    );
    triggerDiffer.value = triggers.some((text) => text !== triggers[0]);
    triggerText.value = triggerDiffer.value ? "" : triggers[0] || "";
    triggerTouched.value = false;
    working.value = false;
    await nextTick();
    firstFieldEl.value?.focus();
    // Selected, so typing replaces the seeded name rather than appending to it.
    if (verb === "rename") firstFieldEl.value?.select();
    // A seeded tag table is taller than the field, and focus leaves it scrolled
    // to the caret at its end - past the first word, which is the trigger.
    if (verb === "trigger-words" && firstFieldEl.value) {
      firstFieldEl.value.scrollTop = 0;
    }
  },
  { immediate: true },
);

/** The body for this verb, and nothing else. */
function changes() {
  if (props.verb === "rename")
    return { display_name: name.value.trim() || null };
  if (props.verb === "base-model") {
    return { base_model: baseModel.value.trim() || null };
  }
  if (props.verb === "trigger-words") {
    return { trigger_words: typedTriggerWords.value };
  }
  const patch = { file_kind: fileKind.value };
  if (fileKind.value === "adapter" && kind.value.trim()) {
    patch.kind = kind.value.trim();
  }
  if (capabilitiesTouched.value) patch.capabilities = capabilities.value;
  return patch;
}

/**
 * Enter applies, as it does in the fields beside this one. Not while an input
 * method is composing, where Enter picks a candidate; Shift+Enter is left to
 * the textarea, which makes a line break the parser reads as a comma.
 */
function onTriggerEnter(event) {
  if (isImeKey(event)) return;
  event.preventDefault();
  submit();
}

async function submit() {
  if (!canSubmit.value) return;
  // Nothing was changed, so there is nothing to write - and writing the seed
  // back would store a person's name that was only standing in.
  if (
    (props.verb === "trigger-words" && !triggerTouched.value) ||
    (props.verb === "rename" &&
      nameSeed !== null &&
      name.value.trim() === nameSeed.trim())
  ) {
    emit("close");
    return;
  }
  working.value = true;
  const ok = await store.editSelected(changes());
  working.value = false;
  if (ok) emit("close");
}
</script>

<style scoped>
.sed-field {
  display: block;
}

.sed-fieldset {
  border: 0;
  padding: 0;
  margin-inline: 0;
}

.sed-label {
  display: block;
  margin-bottom: var(--space-2);
  font-size: var(--text-sm);
  font-weight: var(--weight-medium);
  color: rgb(var(--v-theme-on-panel));
}

/* `:deep()` for the base-model field: `BaseModelInput` is not a root this
   file's scope reaches. */
.sed-input,
.sed-field :deep(.sed-input) {
  width: 100%;
  min-height: 36px;
  padding: 0 var(--space-3);
  font-family: var(--font-ui);
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-on-panel));
  background: rgba(var(--v-theme-on-panel), 0.06);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
}

/* Padding-sized, as a textarea is: two lines by default, and it grows with the
   reader's own drag rather than with the tag table it may be seeded with. */
.sed-textarea {
  display: block;
  padding-block: var(--space-2);
  line-height: var(--leading-body);
  resize: vertical;
}

.sed-radio {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-2) 0;
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-on-panel));
}

/* Not an alert: it appears as the reader types rather than in response to a
   failure, and a live alert would interrupt them mid-word. */
/* Sits under a legend and above its boxes, so it is quieter than the label and
   never mistaken for one of the options. */
.sed-hint {
  margin: 0 0 var(--space-2);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-panel), 0.7);
}

.sed-hint--below {
  display: block;
  margin: var(--space-2) 0 0;
}

.sed-warning {
  margin: 0;
  padding: var(--space-3) var(--space-4);
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-on-panel));
  background: rgba(var(--v-theme-warning), 0.14);
  border: 1px solid rgba(var(--v-theme-surface-warning), 0.4);
}
</style>
