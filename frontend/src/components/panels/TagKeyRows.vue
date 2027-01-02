<template>
  <!-- The tags of the lightbox's Q and R (#3898), in the tag panel: "Assign"
       beside the tag field for a key with no tag, and under the field a row
       for each key that has one, or the field that chooses it. The parent
       lays the parts out: "Assign" takes the second column of its grid. -->
  <div
    v-if="ready && !locked && !typing && unassigned.length"
    class="tag-keys__assign"
  >
    <span>Assign</span>
    <button
      v-for="i in unassigned"
      :key="KEYS[i]"
      class="tag-keys__assign-key"
      type="button"
      :aria-label="`Choose a tag for ${KEYS[i]}`"
      @click="choose(i)"
    >
      <Tooltip
        :text="`Choose a tag for ${KEYS[i]}`"
        activator="parent"
        :describe="false"
      />
      <kbd class="fm-kbd">{{ KEYS[i] }}</kbd>
    </button>
  </div>
  <div v-if="ready && rows.length" class="tag-keys">
    <template v-for="i in rows" :key="KEYS[i]">
      <div v-if="asking?.index === i" class="tag-keys__ask">
        <div class="tag-keys__ask-head">
          <span class="tag-keys__label">Tag for {{ KEYS[i] }}</span>
          <button
            v-if="tags[i].length"
            class="tag-keys__clear"
            type="button"
            @click="clear"
          >
            Clear
          </button>
        </div>
        <div class="tag-keys__field" @mousedown.self.prevent="focusInput">
          <v-icon size="16" aria-hidden="true">mdi-tag-outline</v-icon>
          <input
            :ref="setInput"
            v-model="draft"
            class="tag-keys__input"
            :aria-label="`Tag for ${KEYS[i]}`"
            placeholder="Type a tag"
            maxlength="200"
            autocomplete="off"
            spellcheck="false"
            @keydown="onKey"
          />
          <KeyCap k="Enter" class="fm-kbd" aria-hidden="true" />
        </div>
        <span v-if="isNew" class="tag-keys__label">New tag</span>
        <div v-for="group in choices" :key="group.label" class="tag-keys__choices">
          <span v-if="group.label" class="tag-keys__label">{{ group.label }}</span>
          <div class="tag-keys__chips">
            <!-- mousedown only keeps the field focused; the click picks. -->
            <button
              v-for="(item, at) in group.items"
              :key="item.tag"
              class="tag-keys__chip"
              :class="{ 'tag-keys__chip--on': query && !at }"
              type="button"
              tabindex="-1"
              @mousedown.prevent
              @click="keep(item.tag)"
            >
              <span
                ><mark>{{ item.tag.slice(0, query.length) }}</mark
                >{{ item.tag.slice(query.length) }}</span
              >
              <span v-if="item.count" class="tag-keys__count">{{
                item.count.toLocaleString()
              }}</span>
              <kbd v-if="query && !at" class="fm-kbd" aria-hidden="true">Tab</kbd>
            </button>
          </div>
        </div>
      </div>
      <div v-else class="tag-keys__row" :class="{ 'tag-keys__row--on': isOn(i) }">
        <button
          class="tag-keys__switch"
          type="button"
          role="checkbox"
          :aria-checked="isOn(i) ? 'true' : 'false'"
          :aria-keyshortcuts="KEYS[i]"
          :disabled="locked"
          @click="emit('toggle', { tag: tags[i], pictureId })"
        >
          <v-icon size="16" aria-hidden="true">{{
            isOn(i) ? "mdi-checkbox-marked" : "mdi-checkbox-blank-outline"
          }}</v-icon>
          <span>{{ tags[i].join(", ") }}</span>
        </button>
        <button
          class="tag-keys__edit"
          type="button"
          :aria-label="`Change the tag for ${KEYS[i]}`"
          @click="choose(i)"
        >
          <Tooltip
            :text="`Change the tag for ${KEYS[i]}`"
            activator="parent"
            :describe="false"
          />
          <v-icon size="14">mdi-pencil-outline</v-icon>
        </button>
        <kbd class="fm-kbd" aria-hidden="true">{{ KEYS[i] }}</kbd>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, nextTick, ref, watch } from "vue";
import { useConfirm } from "../../composables/useConfirm";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import { isImeKey } from "../../utils/keyboard";
import { normaliseTag } from "../../utils/tags";
import KeyCap from "../widgets/KeyCap.vue";
import Tooltip from "../widgets/Tooltip.vue";

const KEYS = ["Q", "R"];
const SUGGESTIONS = 6;

const props = defineProps({
  pictureId: { type: Number, required: true },
  /** Every tag on the picture, for the ticks. */
  applied: { type: Array, default: () => [] },
  /** Tags to offer before anything is typed: the picture's own... */
  own: { type: Array, default: () => [] },
  /** ...and the library's, `{ tag, count }`. Neither holds a hidden tag. */
  library: { type: Array, default: () => [] },
  /** A locked set freezes the picture: the ticks show, and do not switch. */
  locked: { type: Boolean, default: false },
  /** A tag is being typed into the field above: "Assign" steps aside. */
  typing: { type: Boolean, default: false },
});

/** `toggle`: `{ tag, pictureId, addOnly }`, a key's tag or tags (a list) to
 * switch on a picture. */
const emit = defineEmits(["toggle"]);

// The form the server stores a tag in: a key set to "long_hair" is ticked on
// the "long hair" the server made of it, and completes to it.
const fold = normaliseTag;

const prefs = useUserPrefsStore();
const ready = computed(() => prefs.tagShortcutsLoaded);
const tags = computed(() => prefs.tagShortcuts);

// The key whose tag is being chosen: `{ index, applyTo }`, or null. `applyTo`
// is the picture the key was pressed on, which then gets the tag too.
const asking = ref(null);
const draft = ref("");
const query = computed(() => fold(draft.value));
let inputEl = null;
const setInput = (el) => {
  inputEl = el;
};

const rows = computed(() =>
  [0, 1].filter((i) => tags.value[i].length || asking.value?.index === i),
);
const unassigned = computed(() => [0, 1].filter((i) => !rows.value.includes(i)));

const onPicture = computed(() => new Set(props.applied.map(fold)));
// A key with several tags is on when the picture has them all.
const isOn = (i) =>
  tags.value[i].length > 0 && tags.value[i].every((t) => onPicture.value.has(fold(t)));

const byCount = computed(() =>
  [...props.library].sort((a, b) => (b.count || 0) - (a.count || 0)),
);

/** What to pick from, in groups: completions, or before typing the picture's
 * own tags and the library's most used. */
const choices = computed(() => {
  if (query.value) {
    const items = byCount.value
      .filter(
        ({ tag }) => fold(tag).startsWith(query.value) && fold(tag) !== query.value,
      )
      .slice(0, SUGGESTIONS);
    return items.length ? [{ label: "", items }] : [];
  }
  return [
    {
      label: "On this picture",
      items: props.own.slice(0, 2 * SUGGESTIONS).map((tag) => ({ tag })),
    },
    {
      label: "Used most",
      items: byCount.value
        .filter(({ tag }) => !onPicture.value.has(fold(tag)))
        .slice(0, SUGGESTIONS),
    },
  ].filter((group) => group.items.length);
});

const isNew = computed(
  () =>
    query.value &&
    !choices.value.length &&
    !props.library.some(({ tag }) => fold(tag) === query.value),
);

function focusInput() {
  inputEl?.focus({ preventScroll: false });
}

/**
 * Open the field that chooses a key's tag.
 *
 * @param {0|1} index - Q or R.
 * @param {number} [applyTo] - the key was pressed on this picture, so the
 *   chosen tag goes on it as well.
 */
async function choose(index, applyTo = null) {
  asking.value = { index, applyTo };
  // The field chooses one tag, so a key with several starts it empty.
  draft.value = tags.value[index].length === 1 ? tags.value[index][0] : "";
  await nextTick();
  focusInput();
  inputEl?.select();
}

async function keep(tag) {
  const asked = asking.value;
  if (!asked || !tag.trim()) return;
  // The field holds one tag, so a key with several would lose the others: ask.
  // One tag is in the field already, so changing it is asking enough.
  const held = tags.value[asked.index];
  if (held.length > 1) {
    const key = KEYS[asked.index];
    const replace = await useConfirm().confirm({
      title: `Replace the tags for ${key}?`,
      message: `${key} switches ${held.map((t) => `“${t}”`).join(", ")} now. It will switch “${tag.trim()}” instead.`,
      confirmLabel: "Replace",
    });
    // Cancelled, or the question outlived the field: the field stays as it is.
    if (!replace || asking.value !== asked) return;
  }
  asking.value = null;
  const saved = await prefs.setTagShortcut(asked.index, [tag]);
  if (saved && asked.applyTo != null) {
    emit("toggle", { tag: tag.trim(), pictureId: asked.applyTo, addOnly: true });
  }
}

function clear() {
  void prefs.setTagShortcut(asking.value.index, []);
  asking.value = null;
}

function onKey(event) {
  if (isImeKey(event)) return;
  if (event.key === "Enter") {
    event.preventDefault();
    void keep(draft.value);
  } else if (event.key === "Tab" && !event.shiftKey && query.value) {
    // Tab completes, never saves; with nothing to complete, focus moves on.
    const first = choices.value[0]?.items[0];
    if (!first) return;
    event.preventDefault();
    draft.value = first.tag;
  } else if (event.key === "Escape") {
    // The field, not the lightbox behind it.
    event.preventDefault();
    event.stopPropagation();
    asking.value = null;
  }
}

// The question was about the picture that was open.
watch(
  () => props.pictureId,
  () => (asking.value = null),
);

defineExpose({ choose });
</script>

<style scoped>
.tag-keys__assign {
  grid-area: 1 / 2;
  display: flex;
  align-items: center;
  height: var(--control-h-bar);
  margin-left: var(--space-2);
  padding: 0 var(--space-1) 0 var(--space-3);
  border: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
  border-radius: var(--radius-sm);
  font-size: var(--text-xs);
  white-space: nowrap;
}

.tag-keys__assign-key {
  display: grid;
  place-items: center;
  height: var(--control-h-sm);
  padding: 0 var(--space-1);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  cursor: pointer;
}

.tag-keys__assign > span {
  margin-right: var(--space-1);
}

.tag-keys {
  grid-column: 1 / -1;
  margin-top: var(--space-3);
  border: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
  border-radius: var(--radius-sm);
}

.tag-keys > * + * {
  border-top: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
}

.tag-keys__row {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h-bar);
  padding: 0 var(--space-3);
}

.tag-keys__row .fm-kbd {
  margin-left: auto;
}

.tag-keys .fm-kbd,
.tag-keys__assign .fm-kbd {
  padding: var(--kbd-pad-tight);
  border-color: var(--rail-line, rgb(var(--v-theme-border)));
  background: var(--rail-field, rgb(var(--v-theme-input-background)));
}

.tag-keys__switch {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
  height: 100%;
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font-size: var(--text-sm);
  cursor: pointer;
}

.tag-keys__switch:disabled {
  cursor: default;
}

.tag-keys__switch > span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tag-keys__row--on .tag-keys__switch {
  font-weight: var(--weight-medium);
}

.tag-keys__row--on .tag-keys__switch .v-icon {
  color: var(--active-bar);
}

.tag-keys__edit {
  display: grid;
  flex: none;
  place-items: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  padding: 0;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  cursor: pointer;
}

.tag-keys__row:hover,
.tag-keys__edit:hover,
.tag-keys__clear:hover,
.tag-keys__assign-key:hover {
  background: var(--hover-wash);
}

.tag-keys__edit:hover {
  color: rgb(var(--v-theme-on-surface));
}

.tag-keys__ask {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-3);
  padding: var(--space-3);
}

.tag-keys__ask-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: var(--control-h-sm);
}

.tag-keys__label {
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  letter-spacing: var(--tracking-label);
  text-transform: uppercase;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.tag-keys__clear {
  height: var(--control-h-sm);
  padding: 0 var(--space-3);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font-size: var(--text-xs);
  cursor: pointer;
}

.tag-keys__field {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  height: var(--control-h-bar);
  padding: 0 var(--space-2) 0 var(--space-3);
  border: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
  border-radius: var(--radius-sm);
  background: var(--rail-field, rgb(var(--v-theme-input-background)));
  cursor: text;
}

.tag-keys__field:focus-within {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  box-shadow: var(--focus-glow);
}

.tag-keys__input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: none;
  /* The field around it wears the focus ring. */
  box-shadow: none;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-sm);
}

.tag-keys__input::placeholder {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.tag-keys__choices {
  display: grid;
  gap: var(--space-2);
}

.tag-keys__chips {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.tag-keys__chip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  max-width: 100%;
  min-height: var(--control-h-sm);
  padding: 0 var(--space-3);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-on-surface), 0.04);
  color: inherit;
  font-size: var(--text-xs);
  text-align: left;
  overflow-wrap: anywhere;
  cursor: pointer;
}

.tag-keys__chip:hover,
.tag-keys__chip--on {
  border-color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  background: var(--hover-wash);
}

.tag-keys__chip mark {
  background: none;
  color: inherit;
  font-weight: var(--weight-semibold);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.tag-keys__count {
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  opacity: var(--opacity-text-secondary);
}
</style>
