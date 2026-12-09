<template>
  <div
    v-if="sets.length || slotSet"
    ref="root"
    class="set-tabs"
    :class="{ 'set-tabs--open': open }"
    role="group"
    :aria-label="`In ${sets.length} ${sets.length === 1 ? 'set' : 'sets'}`"
    data-testid="set-tabs"
    @mouseenter="scheduleOpen"
    @mouseleave="closeUnlessPinned"
    @click.stop
    @dblclick.stop
    @contextmenu.stop
    @touchstart.stop
    @keydown.enter.stop
    @keydown.space.stop
    @keydown.esc="closeFromKeyboard"
  >
    <button
      v-for="set in shownSets"
      :key="set.id"
      type="button"
      class="set-tab"
      :class="`set-tab--ink-${setTabInk(set.set_color)}`"
      :style="{ '--set-tab-bg': set.set_color || undefined }"
      :aria-label="`Open set ${set.name}`"
      draggable="true"
      data-testid="set-tab"
      @click="emit('open', set)"
      @dragstart.stop="startSetDrag($event, set)"
      @dragend="endSetDrag"
    >
      <v-icon :size="open ? 12 : 10" class="set-tab__icon">{{
        iconFor(set)
      }}</v-icon>
      <template v-if="open">
        <span class="set-tab__name">{{ set.name }}</span>
        <span class="set-tab__count">{{ set.picture_count ?? 0 }}</span>
        <v-icon size="12" class="set-tab__go">mdi-chevron-right</v-icon>
      </template>
    </button>
    <!-- Where a set being dropped on this card will land. -->
    <span
      v-if="slotSet"
      class="set-tab set-tab--slot"
      :class="`set-tab--ink-${setTabInk(slotSet.color)}`"
      :style="{ '--set-tab-bg': slotSet.color || undefined }"
      aria-hidden="true"
    >
      <v-icon size="10" class="set-tab__icon">{{
        slotSet.icon && slotSet.icon !== ICON_CARDS
          ? slotSet.icon
          : "mdi-bookmark"
      }}</v-icon>
    </span>
    <button
      v-if="!open && hiddenCount > 0"
      type="button"
      class="set-tab set-tab--more"
      :aria-label="`Show all ${sets.length} sets`"
      :aria-expanded="String(open)"
      data-testid="set-tab-more"
      @click="pinOpen"
    >
      +{{ hiddenCount }}
    </button>
  </div>
</template>

<script setup>
// A picture's sets as index tabs on its grid card's right edge (#3320).
//
// At rest each set is a small tab in the set's colour, four deep, the fourth
// turning into `+N` past that. Resting the pointer on the column pulls the
// tabs out into labelled ones with the set's name and size. Every set tab opens
// its set, collapsed or pulled out; `+N` pins the pulled-out shelf instead, so
// a touch screen reaches the hidden sets. Dragging a tab drags the set, not the
// picture (utils/setDrag.js).

import { computed, nextTick, onBeforeUnmount, ref } from "vue";
import { ICON_CARDS } from "../../utils/setAppearance.js";
import {
  MAX_SET_TABS,
  endSetDrag,
  setTabInk,
  startSetDrag,
} from "../../utils/setDrag.js";

const props = defineProps({
  /** The set rows to draw, already filtered (see `cardSets`). */
  sets: { type: Array, default: () => [] },
  /** A set being dragged onto the card (`activeSetDrag`), drawn dashed. */
  slotSet: { type: Object, default: null },
});

const emit = defineEmits(["open"]);

// The shelf waits a full second for the pointer to rest, so a pointer that
// came to click a tab can do so before the shelf pulls out under it, and
// sweeping across the grid does not set off a wave of shelves.
const OPEN_DELAY_MS = 1000;

const root = ref(null);
const open = ref(false);
const pinned = ref(false);
let openTimer = null;

const hiddenCount = computed(() =>
  props.sets.length > MAX_SET_TABS ? props.sets.length - (MAX_SET_TABS - 1) : 0,
);

const shownSets = computed(() =>
  open.value || !hiddenCount.value
    ? props.sets
    : props.sets.slice(0, MAX_SET_TABS - 1),
);

function iconFor(set) {
  return set.set_icon && set.set_icon !== ICON_CARDS
    ? set.set_icon
    : "mdi-bookmark";
}

function scheduleOpen() {
  clearTimeout(openTimer);
  openTimer = setTimeout(() => {
    open.value = true;
  }, OPEN_DELAY_MS);
}

function close() {
  clearTimeout(openTimer);
  open.value = false;
  pinned.value = false;
  document.removeEventListener("pointerdown", onOutsidePointer, true);
}

function closeUnlessPinned() {
  if (pinned.value) {
    clearTimeout(openTimer);
    return;
  }
  close();
}

function onOutsidePointer(event) {
  if (root.value && !root.value.contains(event.target)) close();
}

// `+N` is not drawn while the shelf is open, so pinning removes the button that
// has focus. Focus goes to the first set it was hiding, which takes its place,
// and Escape gives it back to `+N`. Without this a keyboard user lands on the
// page body.
async function pinOpen() {
  clearTimeout(openTimer);
  open.value = true;
  pinned.value = true;
  document.addEventListener("pointerdown", onOutsidePointer, true);
  await nextTick();
  const tabs = root.value?.querySelectorAll('[data-testid="set-tab"]');
  tabs?.[MAX_SET_TABS - 1]?.focus();
}

async function closeFromKeyboard(event) {
  if (!open.value) return;
  event.stopPropagation();
  close();
  await nextTick();
  root.value?.querySelector('[data-testid="set-tab-more"]')?.focus();
}

onBeforeUnmount(close);

defineExpose({ open, pinned });
</script>

<style scoped>
/* Under the score strip, so the hover-only stars keep their corner, and well
   above the resolution badge. The tabs stack flush as one strip: only its top
   and bottom corners are rounded, and the strip carries the one shadow. */
.set-tabs {
  position: absolute;
  top: calc(var(--space-7) + var(--space-3));
  right: 0;
  display: flex;
  flex-direction: column;
  align-items: stretch;
  border-radius: var(--radius-sm) 0 0 var(--radius-sm);
  box-shadow: var(--elevation-2);
  z-index: var(--z-sticky);
}

.set-tabs--open {
  box-shadow: var(--elevation-3);
  z-index: var(--z-dropdown);
}

/* See-through at rest so the photo shows behind the strip; the tab under the
   pointer and the pulled-out shelf go solid so a name reads. */
.set-tab {
  --set-tab-fill: var(--set-tab-bg, rgb(var(--v-theme-dark-surface)));
  display: flex;
  align-items: center;
  justify-content: center;
  height: calc(var(--space-5) + var(--space-2));
  min-width: var(--space-5);
  padding: 0;
  border: 0;
  border-radius: 0;
  background: color-mix(in srgb, var(--set-tab-fill) 75%, transparent);
  cursor: pointer;
  transition:
    transform var(--dur-1) var(--ease-standard),
    background-color var(--dur-1) var(--ease-standard);
}

.set-tab:first-child {
  border-top-left-radius: var(--radius-sm);
}

.set-tab:last-child {
  border-bottom-left-radius: var(--radius-sm);
}

.set-tab:hover,
.set-tab:focus-visible,
.set-tabs--open .set-tab {
  background: var(--set-tab-fill);
}

.set-tab--ink-dark {
  color: rgb(var(--v-theme-dark-surface));
}

.set-tab--ink-light {
  color: rgb(var(--v-theme-on-dark-surface));
}

/* The stand-in opacity is its only fade: it keeps the solid fill. */
.set-tab--slot {
  background: var(--set-tab-fill);
  opacity: var(--opacity-stand-in);
  outline: var(--space-1) dashed rgb(var(--v-theme-on-dark-surface));
  outline-offset: calc(-1 * var(--space-1));
  cursor: default;
}

.set-tab--more {
  padding: 0 var(--space-1);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
}

/* The tab under the pointer nudges out with a ring: that is the one a click
   opens. */
.set-tabs:not(.set-tabs--open) .set-tab:hover {
  transform: translateX(calc(-1 * var(--space-1)));
  box-shadow: 0 0 0 var(--focus-width) rgb(var(--v-theme-on-dark-surface));
  position: relative;
}

/* Keyboard focus takes the app's one focus ring (visual-language.md §11). */
.set-tab:focus-visible {
  transform: translateX(calc(-1 * var(--space-1)));
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  position: relative;
}

.set-tabs--open .set-tab {
  justify-content: flex-start;
  height: var(--control-h-sm);
  gap: var(--space-2);
  padding: 0 var(--space-2);
  font-size: var(--text-xs);
  font-weight: var(--weight-medium);
  white-space: nowrap;
}

.set-tabs--open .set-tab:hover,
.set-tabs--open .set-tab:focus-visible {
  transform: translateX(calc(-1 * var(--space-2)));
}

.set-tab__count {
  margin-left: auto;
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  opacity: var(--opacity-text-secondary);
}

/* The chevron marks the tab a click opens. It keeps its room when hidden, so
   the shelf does not change width under the pointer. */
.set-tab__go {
  visibility: hidden;
}

.set-tab:hover .set-tab__go,
.set-tab:focus-visible .set-tab__go {
  visibility: visible;
}

@media (prefers-reduced-motion: reduce) {
  .set-tab {
    transition: none;
  }
}
</style>
