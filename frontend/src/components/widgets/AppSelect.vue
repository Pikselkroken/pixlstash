<template>
  <div ref="rootEl" class="app-select">
    <FieldLabel v-if="label && !hideLabel">{{ label }}</FieldLabel>
    <div
      v-if="multiple"
      class="app-select__multiple"
      role="group"
      :aria-label="label || 'Options'"
    >
      <label
        v-for="opt in normalizedOptions"
        :key="String(opt.value)"
        class="app-select__multiple-option"
        :class="{ 'app-select__multiple-option--disabled': disabled || opt.disabled }"
      >
        <input
          type="checkbox"
          :value="opt.value"
          :checked="isSelected(opt.value)"
          :disabled="disabled || opt.disabled"
          @change="toggleValue(opt.value, $event.target.checked)"
        />
        <span>{{ opt.label }}</span>
      </label>
      <span v-if="normalizedOptions.length === 0" class="app-select__empty">
        No options available
      </span>
    </div>
    <!-- Two-line options (#1525): an option carrying `chips` needs a second
         line a native <select> cannot draw, so the field becomes the
         select-only combobox of the ARIA pattern. Focus stays on the field;
         the listbox follows it through aria-activedescendant. -->
    <div v-else-if="rich" ref="wrapEl" class="app-select__wrap" @focusout="onFocusOut">
      <div
        class="app-select__field app-select__combo"
        :class="{
          'app-select__field--compact': compact,
          'app-select__combo--disabled': disabled,
        }"
        role="combobox"
        :tabindex="disabled ? -1 : 0"
        :aria-label="label || undefined"
        aria-haspopup="listbox"
        :aria-expanded="String(open)"
        :aria-controls="listId"
        :aria-activedescendant="open ? optionId(activeIndex) : undefined"
        :aria-describedby="open && $slots.head ? `${listId}-head` : undefined"
        :aria-disabled="disabled || undefined"
        @click="toggle"
        @keydown="onComboKeydown"
      >
        <!-- The value is spoken whole, the name and every chip with commas
             between; the field draws only the first chip. -->
        <span class="visually-hidden">{{
          current ? optionSpoken(current) : placeholder
        }}</span>
        <!-- The picked row's group mark stays with it (`groupIcon`). -->
        <DownloadingMark
          v-if="current?.groupDownloading"
          class="app-select__mark"
        />
        <v-icon
          v-else-if="current?.groupIcon"
          size="16"
          class="app-select__mark"
          :class="toneClass(current.groupTone)"
          aria-hidden="true"
          >{{ `mdi-${current.groupIcon}` }}</v-icon
        >
        <span class="app-select__value" aria-hidden="true">{{
          current ? optionName(current) : placeholder
        }}</span>
        <ChipRow
          v-if="current?.chips?.length"
          class="app-select__value-chips"
          aria-hidden="true"
          :items="chipItems(current.chips.slice(0, 1), current.chipDetails)"
        />
      </div>
      <v-icon size="18" class="app-select__chevron">mdi-chevron-down</v-icon>
      <!-- mousedown is held back so a click on a row never takes focus off
           the field, which would close the list before the click lands. -->
      <div
        v-if="open"
        :id="listId"
        ref="menuEl"
        class="ctx-menu app-select__menu"
        role="listbox"
        :aria-label="label || undefined"
        @mousedown.prevent
      >
        <!-- Words over the rows that are not a row: what the list is for.
             Hidden from the listbox, which owns only options, and spoken as
             the field's description instead. -->
        <div
          v-if="$slots.head"
          :id="`${listId}-head`"
          class="app-select__head"
          aria-hidden="true"
        >
          <slot name="head" />
        </div>
        <!-- One group per heading, so a screen reader hears which rows are
             the stack and which the rest of the library. -->
        <template v-for="(section, s) in sections" :key="s">
          <div v-if="s > 0" class="ctx-sep" role="presentation" />
          <div
            :role="section.group ? 'group' : 'presentation'"
            :aria-labelledby="section.group ? `${listId}-g${s}` : undefined"
          >
            <div
              v-if="section.group"
              :id="`${listId}-g${s}`"
              class="ctx-label app-select__group"
            >
              <DownloadingMark v-if="section.downloading" />
              <v-icon
                v-else-if="section.icon"
                size="16"
                :class="toneClass(section.tone)"
                aria-hidden="true"
                >{{ `mdi-${section.icon}` }}</v-icon
              >
              <span class="section-label">{{ section.group }}</span>
              <!-- The comma is heard, not seen: the group's name is read off
                   these spans, which would otherwise run together. -->
              <span v-if="section.note" class="app-select__group-note"
                ><span class="visually-hidden">, </span>{{ section.note }}</span
              >
            </div>
            <div
              v-for="{ opt, i } in section.rows"
              :id="optionId(i)"
              :key="String(opt.value)"
              class="ctx-item app-select__option"
              :class="{
                'app-select__option--active': i === activeIndex,
                'app-select__option--quiet': opt.quiet,
                'ctx-item--disabled': opt.disabled,
              }"
              role="option"
              :aria-selected="String(isCurrent(opt))"
              :aria-disabled="opt.disabled || undefined"
              :aria-label="optionSpoken(opt)"
              @click="choose(i)"
              @mousemove="onRowMouseMove(i)"
            >
              <span class="app-select__check" aria-hidden="true">
                <v-icon v-if="isCurrent(opt)">mdi-check</v-icon>
              </span>
              <span class="app-select__text">
                <span class="app-select__name">{{ optionName(opt) }}</span>
                <ChipRow
                  v-if="opt.chips?.length"
                  :items="chipItems(opt.chips, opt.chipDetails)"
                />
              </span>
            </div>
          </div>
        </template>
      </div>
    </div>
    <div v-else class="app-select__wrap">
      <select
        class="app-select__field"
        :class="{ 'app-select__field--compact': compact }"
        :value="modelValue"
        :disabled="disabled"
        :aria-label="label || undefined"
        @change="emit('update:modelValue', $event.target.value)"
      >
        <!-- A run of options sharing a `group` sits under its heading. -->
        <template v-for="(section, s) in sections" :key="s">
          <optgroup v-if="section.group" :label="section.group">
            <option
              v-for="{ opt } in section.rows"
              :key="String(opt.value)"
              :value="opt.value"
              :disabled="opt.disabled"
            >
              {{ opt.label }}
            </option>
          </optgroup>
          <template v-else>
            <option
              v-for="{ opt } in section.rows"
              :key="String(opt.value)"
              :value="opt.value"
              :disabled="opt.disabled"
            >
              {{ opt.label }}
            </option>
          </template>
        </template>
      </select>
      <v-icon size="18" class="app-select__chevron">mdi-chevron-down</v-icon>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from "vue";
import { VIcon } from "vuetify/components";
import ChipRow from "./ChipRow.vue";
import DownloadingMark from "./DownloadingMark.vue";
import FieldLabel from "./FieldLabel.vue";

const props = defineProps({
  modelValue: { type: [String, Number, Array, null], default: "" },
  label: { type: String, default: "" },
  // Array of strings OR { label, value } objects. An object may also carry
  // `name` and `chips` (a second line of chips under the name) and `group`
  // (a heading over each run of options sharing it), plus `chipDetails`
  // ({chip: what it stands for}, hovered and spoken); any option with `chips`
  // turns the field into a listbox that can draw them. A group's first option
  // may give its heading a mark and a note (`groupIcon`, an mdi name without
  // the prefix; `groupTone`, success|warning|error|info; `groupNote`), and the
  // mark stays beside the value once picked. `groupDownloading` draws the
  // animated download mark in its place, for models still on their way. `quiet` draws a name in
  // secondary ink. `disabled` makes a row inert: shown, never picked.
  options: { type: Array, default: () => [] },
  // What a listbox field reads while its value is none of the options.
  placeholder: { type: String, default: "" },
  compact: { type: Boolean, default: false },
  // Keep `label` as the accessible name only, for a row whose text already
  // says what the select decides.
  hideLabel: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false },
  multiple: { type: Boolean, default: false },
});

const emit = defineEmits(["update:modelValue"]);

const normalizedOptions = computed(() =>
  props.options.map((o) =>
    typeof o === "object" && o !== null ? o : { label: o, value: o },
  ),
);

const rich = computed(
  () =>
    !props.multiple &&
    normalizedOptions.value.some((o) => o.chips?.length || o.groupIcon),
);
const current = computed(() =>
  normalizedOptions.value.find((o) => isCurrent(o)),
);

/** Consecutive options sharing a `group`, each run under one heading. */
const sections = computed(() => {
  const out = [];
  normalizedOptions.value.forEach((opt, i) => {
    const last = out[out.length - 1];
    if (last && last.group === opt.group) last.rows.push({ opt, i });
    else
      out.push({
        group: opt.group,
        icon: opt.groupIcon,
        tone: opt.groupTone,
        note: opt.groupNote,
        downloading: opt.groupDownloading,
        rows: [{ opt, i }],
      });
  });
  return out;
});

const listId = useId();
const rootEl = ref(null);
const wrapEl = ref(null);
const menuEl = ref(null);
const open = ref(false);
const activeIndex = ref(-1);

function isCurrent(opt) {
  return String(opt.value) === String(props.modelValue);
}

/** The status hue a group mark takes; the words beside it stay ink. */
function toneClass(tone) {
  return tone ? `app-select__tone--${tone}` : "";
}

function optionName(opt) {
  return opt ? (opt.name ?? opt.label) : "";
}

/** The row's name and chips as one phrase, since "+N" is not read out. */
function optionSpoken(opt) {
  return [
    optionName(opt),
    ...(opt.chips || []).map((chip) =>
      opt.chipDetails?.[chip] ? `${chip} (${opt.chipDetails[chip]})` : chip,
    ),
  ].join(", ");
}

function optionId(i) {
  return i >= 0 ? `${listId}-${i}` : undefined;
}

function chipItems(chips, details) {
  return chips.map((label, i) => ({
    key: `chip-${i}`,
    label,
    fact: true,
    title: details?.[label],
  }));
}

function openList(index) {
  if (props.disabled || !normalizedOptions.value.length) return;
  const selected = normalizedOptions.value.findIndex((o) => isCurrent(o));
  activeIndex.value = index ?? Math.max(selected, 0);
  open.value = true;
}

function toggle() {
  if (open.value) open.value = false;
  else openList();
}

function choose(i) {
  if (props.disabled) return;
  const opt = normalizedOptions.value[i];
  // A disabled row is read, never picked; the list stays open on it.
  if (opt?.disabled) return;
  open.value = false;
  if (opt && !isCurrent(opt)) emit("update:modelValue", opt.value);
}

function onFocusOut(e) {
  if (!wrapEl.value?.contains(e.relatedTarget)) open.value = false;
}

// Typing a name's first letters moves to it, as a native select does: the
// Run popup's list can hold the whole library.
let typed = "";
let typedTimer = null;
function resetTyped() {
  clearTimeout(typedTimer);
  typed = "";
}
// A name half-typed into one opening of the list is not carried into the
// next, where its leftover would read a Space as more of the name.
watch(open, (isOpen) => isOpen || resetTyped());
onBeforeUnmount(resetTyped);

function typeahead(char) {
  clearTimeout(typedTimer);
  typedTimer = setTimeout(() => (typed = ""), 500);
  typed += char.toLowerCase();
  const opts = normalizedOptions.value;
  // A fresh single letter starts after the current row, so repeating it
  // walks every option that starts with it.
  const start = open.value
    ? activeIndex.value
    : opts.findIndex((o) => isCurrent(o));
  const from = typed.length === 1 ? start + 1 : start;
  for (let step = 0; step < opts.length; step++) {
    const i = (Math.max(from, 0) + step) % opts.length;
    if (optionName(opts[i]).toLowerCase().startsWith(typed)) return i;
  }
  return -1;
}

function onComboKeydown(e) {
  if (props.disabled) return;
  // A space inside a name being typed is part of the name, not "pick".
  if (e.key === " " && typed) {
    e.preventDefault();
    const i = typeahead(" ");
    if (i >= 0) {
      if (open.value) activeIndex.value = i;
      else openList(i);
    }
    return;
  }
  const last = normalizedOptions.value.length - 1;
  const clamp = (i) => Math.min(Math.max(i, 0), last);
  if (!open.value) {
    if (["ArrowDown", "ArrowUp", "Enter", " "].includes(e.key)) {
      e.preventDefault();
      openList();
    } else if (e.key === "Home" || e.key === "End") {
      e.preventDefault();
      openList(e.key === "Home" ? 0 : last);
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const i = typeahead(e.key);
      if (i >= 0) openList(i);
    }
    return;
  }
  const to = {
    ArrowDown: activeIndex.value + 1,
    ArrowUp: activeIndex.value - 1,
    Home: 0,
    End: last,
    PageDown: activeIndex.value + 10,
    PageUp: activeIndex.value - 10,
  }[e.key];
  if (e.key === "ArrowUp" && e.altKey) {
    e.preventDefault();
    choose(activeIndex.value);
  } else if (to !== undefined) {
    e.preventDefault();
    activeIndex.value = clamp(to);
  } else if (e.key === "Enter" || e.key === " ") {
    // Also keeps AppDialog from reading this Enter as "accept".
    e.preventDefault();
    choose(activeIndex.value);
  } else if (e.key === "Escape") {
    // The list closes; the dialog around it stays.
    e.preventDefault();
    e.stopPropagation();
    open.value = false;
  } else if (e.key === "Tab") {
    // Tab takes the row it leaves on, as the ARIA pattern does. Shift+Tab is
    // backing out: it closes the list and keeps the value, since a new pick
    // reloads the whole form around the field.
    if (e.shiftKey) open.value = false;
    else choose(activeIndex.value);
  } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
    const i = typeahead(e.key);
    if (i >= 0) activeIndex.value = i;
  }
}

// The pointer moves the highlight but never the scroll: a wheel scroll fires
// mousemove on whichever row lands under a still pointer, and snapping that
// row into view would fight the scroll.
let pointerMoved = false;
function onRowMouseMove(i) {
  // A disabled row takes no hover (visual-language.md, inert rows).
  if (i === activeIndex.value || normalizedOptions.value[i]?.disabled) return;
  pointerMoved = true;
  activeIndex.value = i;
}

// Scrolled within the list only: scrollIntoView would scroll the dialog's
// body as well and jump the whole form.
watch([open, activeIndex], () =>
  nextTick(() => {
    const menu = menuEl.value;
    const byPointer = pointerMoved;
    pointerMoved = false;
    if (!menu || byPointer) return;
    // Looked up in the list, not kept in a ref array: function refs in a
    // keyed v-for null out rows still on screen when the options reorder.
    const row = menu.querySelector(`[id="${optionId(activeIndex.value)}"]`);
    if (!row) return;
    if (row.offsetTop < menu.scrollTop) menu.scrollTop = row.offsetTop;
    else if (row.offsetTop + row.offsetHeight > menu.scrollTop + menu.clientHeight)
      menu.scrollTop = row.offsetTop + row.offsetHeight - menu.clientHeight;
  }),
);

// The options can change under an open list (the library's cards arriving
// late in "Run a workflow on these…"): the highlight follows its row by
// value, so it never points past the end or at a different row.
watch(normalizedOptions, (next, prev) => {
  if (!next.length) {
    open.value = false;
    return;
  }
  const value = prev?.[activeIndex.value]?.value;
  const i = next.findIndex((o) => String(o.value) === String(value));
  activeIndex.value = i >= 0 ? i : Math.min(activeIndex.value, next.length - 1);
});

watch(
  () => props.disabled,
  (off) => {
    if (off) open.value = false;
  },
);

// The field changes element when the options gain or lose chips (a stack
// picked in "Run a workflow on these…"). Whoever was on the old one is put
// on the new one, rather than dropped to <body>.
watch(
  rich,
  () => {
    if (!rootEl.value?.contains(document.activeElement)) return;
    nextTick(() =>
      rootEl.value?.querySelector("select, [role='combobox']")?.focus(),
    );
  },
  { flush: "pre" },
);

function isSelected(value) {
  return (
    Array.isArray(props.modelValue) &&
    props.modelValue.some((selected) => String(selected) === String(value))
  );
}

function toggleValue(value, checked) {
  const selected = Array.isArray(props.modelValue)
    ? props.modelValue.filter((item) => String(item) !== String(value))
    : [];
  if (checked) selected.push(value);
  emit("update:modelValue", selected);
}
</script>

<style scoped>
.app-select {
  display: block;
}

.app-select__wrap {
  position: relative;
}

.app-select__multiple {
  display: flex;
  flex-direction: column;
  max-height: 132px;
  overflow-y: auto;
  padding: var(--space-2);
  background: rgb(var(--v-theme-input-background));
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-sm);
}

.app-select__multiple-option {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: var(--control-h);
  padding: 0 var(--space-2);
  color: rgb(var(--v-theme-on-surface));
  font-family: var(--font-ui);
  font-size: var(--text-base);
  font-weight: var(--weight-medium);
  cursor: pointer;
}

.app-select__multiple-option:hover {
  background: var(--hover-wash);
}

.app-select__multiple-option--disabled {
  cursor: default;
  opacity: 0.55;
}

.app-select__multiple-option input {
  accent-color: rgb(var(--v-theme-primary));
}

.app-select__empty {
  padding: var(--space-2);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  font-size: var(--text-sm);
}

.app-select__field {
  appearance: none;
  -webkit-appearance: none;
  width: 100%;
  height: var(--control-h);
  background: rgb(var(--v-theme-input-background));
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-sm);
  color: rgb(var(--v-theme-on-surface));
  font-family: var(--font-ui);
  font-size: var(--text-base);
  font-weight: var(--weight-medium);
  padding: 0 38px 0 var(--space-4);
  cursor: pointer;
}

.app-select__field--compact {
  height: var(--control-h-sm);
  font-size: var(--text-xs);
  padding: 0 var(--space-6) 0 var(--space-3);
}

/* ── The two-line listbox: the design system's Menu surface and row ─────── */
.app-select__combo {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
}
.app-select__combo:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
}
/* The chips stop short of the chevron, which a compact field's padding
   does not clear. */
.app-select__combo.app-select__field--compact {
  padding-right: 38px;
}
.app-select__combo--disabled {
  cursor: default;
  opacity: var(--opacity-disabled);
}
.app-select__value {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.app-select__value-chips {
  flex: 1 1 0;
}

/* The shared menu (`.ctx-menu` / `.ctx-item`), anchored under the field. */
.app-select__menu {
  position: absolute;
  top: calc(100% + var(--space-2));
  left: 0;
  right: 0;
  z-index: var(--z-dropdown);
  /* A ten-member stack is ~460px; past this the list scrolls. */
  max-height: 360px;
  overflow-y: auto;
  font-family: var(--font-ui);
}

/* A two-line row: the menu row's padding in the block axis too, so a name
   and its chips never touch the next row. No fill on the chosen row: a
   medium name and an olive check say it. The ink wash is only what the
   pointer or the arrow keys are on. */
.app-select__option {
  padding-block: var(--space-2);
  white-space: normal;
}
.app-select__option--active {
  background: var(--hover-wash);
}
/* One wash at a time: the arrowed-to row, which the pointer also moves. */
.ctx-item.app-select__option:hover:not(.app-select__option--active) {
  background: transparent;
}
.app-select__option[aria-selected="true"] .app-select__name {
  font-weight: var(--weight-medium);
}
/* Leading, as the design draws it: the OptionRows mark, in the same slot. */
.app-select__check {
  display: inline-flex;
  flex-shrink: 0;
  width: var(--gutter-glyph);
  font-size: var(--gutter-glyph);
  color: var(--selected-ink);
}
.app-select__text {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}
.app-select__option--quiet .app-select__name {
  opacity: var(--opacity-text-secondary);
}
/* The heading the design draws: mark, label in ink, a note in secondary. */
.app-select__group {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}
.app-select__group .section-label {
  color: rgb(var(--v-theme-on-surface));
}
.app-select__group-note {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}
.app-select__head {
  padding: var(--space-2) var(--space-4) var(--space-3);
  margin-bottom: var(--space-2);
  border-bottom: 1px solid rgb(var(--v-theme-divider));
  font-size: var(--text-xs);
  line-height: var(--leading-body);
}
.app-select__mark {
  flex-shrink: 0;
}
.app-select__tone--success {
  color: rgb(var(--v-theme-surface-success));
}
.app-select__tone--warning {
  color: rgb(var(--v-theme-surface-warning));
}
.app-select__tone--error {
  color: rgb(var(--v-theme-surface-error));
}
.app-select__tone--info {
  color: rgb(var(--v-theme-surface-info));
}
.app-select__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.app-select__chevron {
  position: absolute;
  right: var(--space-4);
  top: 50%;
  transform: translateY(-50%);
  color: rgba(var(--v-theme-on-surface), 0.5);
  pointer-events: none;
}
</style>
