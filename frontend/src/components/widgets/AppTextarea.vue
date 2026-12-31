<template>
  <label class="app-textarea">
    <FieldLabel v-if="label" :class="{ 'visually-hidden': hideLabel }">{{
      label
    }}</FieldLabel>
    <span class="app-textarea__box" :class="{ 'app-textarea__box--marked': marking }">
      <!-- A textarea cannot style its own text, so the marks are drawn on a
           copy of it underneath: same box, same font, same wrapping. -->
      <span
        v-if="marking"
        ref="backdrop"
        class="app-textarea__field app-textarea__backdrop"
        aria-hidden="true"
        ><template v-for="(part, index) in parts" :key="index"
          ><mark v-if="part.hit" class="app-textarea__mark">{{ part.text }}</mark
          ><template v-else>{{ part.text }}</template></template
        >{{ "\n" }}</span
      >
      <textarea
        ref="field"
        class="app-textarea__field"
        :value="modelValue"
        :placeholder="placeholder"
        :rows="rows"
        :maxlength="maxlength"
        :disabled="disabled"
        @input="emit('update:modelValue', $event.target.value)"
        @scroll="syncScroll"
        @blur="rememberCaret"
      />
    </span>
  </label>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import { markWords } from "../../utils/triggerWords";
import FieldLabel from "./FieldLabel.vue";

const props = defineProps({
  modelValue: { type: String, default: "" },
  label: { type: String, default: "" },
  /** Keep the label as the field's name without drawing it, as AppSelect does. */
  hideLabel: { type: Boolean, default: false },
  placeholder: { type: String, default: "" },
  rows: { type: [Number, String], default: 3 },
  /** The most characters it takes; no limit when left out. */
  maxlength: { type: Number, default: undefined },
  disabled: { type: Boolean, default: false },
  /** Words to mark where the text names them (whole words, any case). */
  highlight: { type: Array, default: () => [] },
});

const emit = defineEmits(["update:modelValue"]);

const field = ref(null);
const backdrop = ref(null);

const parts = computed(() => markWords(props.modelValue, props.highlight));
/**
 * On whenever there are words to look for, not only once one is found: the
 * copy reserves a scrollbar gutter, and taking that the moment the word is
 * typed would rewrap the text under the caret.
 */
const marking = computed(() => props.highlight.some((word) => String(word).trim()));

function syncScroll() {
  if (backdrop.value && field.value) {
    backdrop.value.scrollTop = field.value.scrollTop;
  }
}

// The copy starts unscrolled and a text change can move the field without a
// scroll event reaching it, so it is put level after every draw.
watch([marking, parts], syncScroll, { flush: "post" });

/**
 * Where the caret was when the field last lost focus, with the text it was in:
 * a button pressed beside the box takes focus first, and still has to know.
 */
const caret = ref(null);

function rememberCaret() {
  const el = field.value;
  if (el) caret.value = { start: el.selectionStart, end: el.selectionEnd, text: el.value };
}

/**
 * The caret `{start, end}`: the live one while the field has focus, else the
 * last one remembered, or null when none was or the text has moved on.
 */
function selection() {
  const el = field.value;
  if (el && el === document.activeElement) {
    return { start: el.selectionStart, end: el.selectionEnd };
  }
  const last = caret.value;
  return last && last.text === props.modelValue ? { start: last.start, end: last.end } : null;
}

/** Focus the field, with the caret at *at* when given. */
function focus(at) {
  const el = field.value;
  el?.focus();
  if (el && at != null) el.setSelectionRange(at, at);
}

defineExpose({ focus, selection });
</script>

<style scoped>
.app-textarea {
  display: block;
}

.app-textarea__box {
  display: block;
}

.app-textarea__field {
  width: 100%;
  resize: vertical;
  background: rgb(var(--v-theme-input-background));
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-sm);
  color: rgb(var(--v-theme-on-surface));
  font-family: var(--font-ui);
  font-size: var(--text-base);
  line-height: var(--leading-snug);
  padding: var(--space-2) var(--space-3);
}

.app-textarea__field::placeholder {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* Marking: the copy takes the field's ground and the field goes clear over it.
   A grid so the two share one box exactly, and a gutter held on both so a
   scrollbar arriving does not rewrap one and not the other. */
.app-textarea__box--marked {
  position: relative;
  display: grid;
}

.app-textarea__box--marked .app-textarea__field {
  scrollbar-gutter: stable;
}

.app-textarea__box--marked textarea {
  position: relative;
  background: transparent;
}

.app-textarea__backdrop {
  position: absolute;
  inset: 0;
  overflow: hidden;
  resize: none;
  white-space: pre-wrap;
  overflow-wrap: break-word;
  border-color: transparent;
  color: transparent;
  pointer-events: none;
}

/* Olive, as every chosen thing is: the word belongs to the picked person. */
.app-textarea__mark {
  background: var(--active-wash);
  border-radius: var(--radius-sm);
  color: transparent;
}
</style>
