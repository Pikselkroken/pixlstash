<template>
  <div
    v-if="sets.length || slotSet"
    ref="root"
    class="set-tabs"
    :class="{ 'set-tabs--lifted': open }"
    role="group"
    :aria-label="groupLabel"
    data-testid="set-tabs"
    @mouseenter="scheduleOpen"
    @mouseleave="onPointerLeave"
    @click.stop
    @dblclick.stop
    @contextmenu.stop
    @touchstart.stop
    @keydown.enter.stop
    @keydown.space.stop
  >
    <button
      v-for="set in restingSets"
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
      <v-icon size="10" class="set-tab__icon">{{ iconFor(set) }}</v-icon>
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
      v-if="hiddenCount > 0"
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
  <!-- The pulled-out shelf (#3664). It is drawn above the grid rather than
       inside the photo frame, which clips at its rounded edge, so a name
       longer than the card is wide still reads in full. -->
  <Teleport :to="shelfHost">
    <div
      v-if="open && sets.length"
      ref="shelf"
      class="set-shelf"
      :class="{ 'set-shelf--flip': flipped }"
      :style="shelfStyle"
      role="group"
      :aria-label="groupLabel"
      data-testid="set-shelf"
      @mouseleave="onPointerLeave"
      @click.stop
      @dblclick.stop
      @contextmenu.stop
      @touchstart.stop
      @keydown.enter.stop
      @keydown.space.stop
      @keydown.esc="closeFromKeyboard"
      @keydown.tab="leaveShelfByTab"
    >
      <button
        v-for="set in sets"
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
        <Tooltip
          :text="set.name"
          activator="parent"
          :disabled="!clipped.has(set.id)"
        />
        <v-icon size="12" class="set-tab__icon">{{ iconFor(set) }}</v-icon>
        <span class="set-tab__name">{{ set.name }}</span>
        <span class="set-tab__count">{{ set.picture_count ?? 0 }}</span>
        <v-icon size="12" class="set-tab__go">mdi-chevron-right</v-icon>
      </button>
    </div>
  </Teleport>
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
//
// The pulled-out shelf is drawn in a layer above the grid (#3664): the photo
// frame clips at its rounded edge, so a shelf inside it cut long names off. It
// starts where the tabs rested and slides out to the right, past the card's
// edge, and flips to the left where the grid has no room on the right. It
// follows the card while the grid scrolls, and closes once the card has
// scrolled out of the grid.

import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import Tooltip from "./Tooltip.vue";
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
  /** The card's place in the list: the shelf does not follow it to another. */
  cardIdx: { type: Number, default: null },
});

const emit = defineEmits(["open"]);

// The shelf waits a full second for the pointer to rest, so a pointer that
// came to click a tab can do so before the shelf pulls out under it, and
// sweeping across the grid does not set off a wave of shelves.
const OPEN_DELAY_MS = 1000;

// The grid's scroll area: the shelf flips when it would pass its right edge.
// Outside the grid (a component test) the window is the bound.
const BOUND_SELECTOR = ".grid-scroll-wrapper";

// The app shell is its own stacking context (visual-language.md §14): inside
// it the shelf's `--z-dropdown` sits over the grid and under the lightbox and
// dialogs. Outside the app (a component test) it goes to the page body.
// Looked up when the shelf opens: at setup the shell may not be in the page yet.
const shelfHost = ref("body");

const root = ref(null);
const shelf = ref(null);
const open = ref(false);
const pinned = ref(false);
const flipped = ref(false);
const shelfStyle = ref({});
// Sets whose name ends in an ellipsis on the shelf: they get a tooltip.
const clipped = ref(new Set());
let openTimer = null;
let stopPlaceWatch = null;

const groupLabel = computed(
  () => `In ${props.sets.length} ${props.sets.length === 1 ? "set" : "sets"}`,
);

const hiddenCount = computed(() =>
  props.sets.length > MAX_SET_TABS ? props.sets.length - (MAX_SET_TABS - 1) : 0,
);

const restingSets = computed(() =>
  hiddenCount.value ? props.sets.slice(0, MAX_SET_TABS - 1) : props.sets,
);

function iconFor(set) {
  return set.set_icon && set.set_icon !== ICON_CARDS
    ? set.set_icon
    : "mdi-bookmark";
}

// Puts the shelf over the resting tabs: its left edge on theirs, sliding out
// to the right, or its right edge on theirs when that would pass the grid.
function place() {
  const el = shelf.value;
  if (!root.value || !el) return;
  const tabs = root.value.getBoundingClientRect();
  const boundEl = root.value.closest(BOUND_SELECTOR);
  const bound = boundEl
    ? boundEl.getBoundingClientRect()
    : { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight };
  // Scrolled out of the grid: a shelf left at its edge would name the sets
  // of a picture nobody can see.
  if (tabs.bottom < bound.top || tabs.top > bound.bottom) {
    close();
    return;
  }
  const width = el.offsetWidth;
  flipped.value = tabs.left + width > bound.right;
  const left = flipped.value
    ? Math.max(bound.left, tabs.right - width)
    : tabs.left;
  const top = Math.max(
    bound.top,
    Math.min(tabs.top, bound.bottom - el.offsetHeight),
  );
  shelfStyle.value = { left: `${left}px`, top: `${top}px` };
  clipped.value = new Set(
    [...el.querySelectorAll(".set-tab__name")]
      .map((name, i) =>
        name.scrollWidth > name.clientWidth ? props.sets[i]?.id : null,
      )
      .filter((id) => id != null),
  );
}

// The shelf stands where the card was when the pointer came. Every card of the
// grid has these tabs, so only one that opens has the watcher.
function closeOnNewPlace() {
  stopPlaceWatch?.();
  stopPlaceWatch = watch(
    () => props.cardIdx,
    () => close(),
  );
}

async function openShelf() {
  clearTimeout(openTimer);
  closeOnNewPlace();
  // A resting tab with keyboard focus is about to be hidden; its twin on the
  // shelf takes the focus, so it does not fall to the page body.
  const resting = [
    ...(root.value?.querySelectorAll('[data-testid="set-tab"]') ?? []),
  ];
  const focusedAt = resting.indexOf(document.activeElement);
  shelfHost.value = document.querySelector(".app-viewport") ?? "body";
  open.value = true;
  window.addEventListener("scroll", place, true);
  window.addEventListener("resize", place);
  await nextTick();
  place();
  if (focusedAt >= 0) shelfTabs()[focusedAt]?.focus();
}

function shelfTabs() {
  return [...(shelf.value?.querySelectorAll('[data-testid="set-tab"]') ?? [])];
}

function scheduleOpen() {
  clearTimeout(openTimer);
  closeOnNewPlace();
  openTimer = setTimeout(openShelf, OPEN_DELAY_MS);
}

// A shelf that closes with focus in it hands focus back to the card's tabs,
// however it closed (Escape, Tab, the card scrolling away), so it does not
// fall to the page body. Not on a press elsewhere: that press takes focus.
function close({ restoreFocus = true } = {}) {
  clearTimeout(openTimer);
  stopPlaceWatch?.();
  const hadFocus =
    restoreFocus && Boolean(shelf.value?.contains(document.activeElement));
  open.value = false;
  pinned.value = false;
  document.removeEventListener("pointerdown", onOutsidePointer, true);
  window.removeEventListener("scroll", place, true);
  window.removeEventListener("resize", place);
  if (!hadFocus) return;
  // The resting tabs are still hidden in this tick. A card that scrolled away
  // stays where it is: focusing must not scroll the grid back to it.
  nextTick(() =>
    (
      root.value?.querySelector('[data-testid="set-tab-more"]') ??
      root.value?.querySelector('[data-testid="set-tab"]')
    )?.focus({ preventScroll: true }),
  );
}

function inside(target) {
  return Boolean(
    target && (root.value?.contains(target) || shelf.value?.contains(target)),
  );
}

// The shelf covers the resting tabs, so the pointer moving from one to the
// other is not leaving.
function onPointerLeave(event) {
  if (inside(event.relatedTarget)) return;
  if (pinned.value) {
    clearTimeout(openTimer);
    return;
  }
  close();
}

function onOutsidePointer(event) {
  if (!inside(event.target)) close({ restoreFocus: false });
}

// `+N` is hidden with the resting tabs while the shelf is open, so pinning
// moves focus off it. Focus goes to the first set it was hiding, and Escape
// gives it back to `+N`. Without this a keyboard user lands on the page body.
async function pinOpen() {
  await openShelf();
  pinned.value = true;
  document.addEventListener("pointerdown", onOutsidePointer, true);
  shelfTabs()[MAX_SET_TABS - 1]?.focus();
}

function closeFromKeyboard(event) {
  if (!open.value) return;
  event.stopPropagation();
  close();
}

// The shelf sits at the end of the page, outside the grid's tab order. Tabbing
// off either end of it closes it and hands focus back to the card's tabs, so
// the next Tab carries on through the grid.
function leaveShelfByTab(event) {
  const tabs = shelfTabs();
  const edge = event.shiftKey ? tabs[0] : tabs[tabs.length - 1];
  if (document.activeElement !== edge) return;
  event.preventDefault();
  closeFromKeyboard(event);
}

// The last set removed takes the resting tabs with it, and no pointer leaves
// a removed element: close here, or the shelf comes back open with them.
watch(
  () => props.sets.length,
  async (count) => {
    if (!count) close();
    else if (open.value) {
      await nextTick();
      place();
    }
  },
);

onBeforeUnmount(close);

defineExpose({ open, pinned, flipped });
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

/* The shelf has lifted the tabs out of the card: the strip it covers is
   hidden, so its buttons leave the tab order and the accessibility tree. */
.set-tabs--lifted {
  visibility: hidden;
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

.set-tabs .set-tab:first-child {
  border-top-left-radius: var(--radius-sm);
}

.set-tabs .set-tab:last-child {
  border-bottom-left-radius: var(--radius-sm);
}

.set-tab:hover,
.set-tab:focus-visible,
.set-shelf .set-tab {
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
.set-tabs .set-tab:hover {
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

/* The pulled-out shelf. It is still the card's own tabs, moved, so it keeps
   their set-colour fill and small radius rather than becoming a panel. Names
   show in full up to the tooltip width and end in an ellipsis past that. */
.set-shelf {
  position: fixed;
  z-index: var(--z-dropdown);
  display: flex;
  flex-direction: column;
  align-items: stretch;
  width: max-content;
  max-width: var(--tooltip-max-w);
  border-radius: var(--radius-sm);
  box-shadow: var(--elevation-3);
}

.set-shelf .set-tab {
  justify-content: flex-start;
  min-width: 0;
  height: var(--control-h-sm);
  gap: var(--space-2);
  padding: 0 var(--space-3) 0 var(--space-2);
  text-align: start;
  font-size: var(--text-xs);
  font-weight: var(--weight-medium);
  white-space: nowrap;
}

.set-shelf .set-tab:first-child {
  border-top-left-radius: var(--radius-sm);
  border-top-right-radius: var(--radius-sm);
}

.set-shelf .set-tab:last-child {
  border-bottom-left-radius: var(--radius-sm);
  border-bottom-right-radius: var(--radius-sm);
}

/* The tab under the pointer nudges further out, away from the card. */
.set-shelf .set-tab:hover,
.set-shelf .set-tab:focus-visible {
  transform: translateX(var(--space-2));
}

.set-shelf--flip .set-tab:hover,
.set-shelf--flip .set-tab:focus-visible {
  transform: translateX(calc(-1 * var(--space-2)));
}

.set-tab__icon {
  flex: none;
}

.set-tab__name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.set-tab__count {
  flex: none;
  margin-left: auto;
  padding-left: var(--space-3);
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  opacity: var(--opacity-text-secondary);
}

/* The chevron marks the tab a click opens. It keeps its room when hidden, so
   the shelf does not change width under the pointer. */
.set-tab__go {
  flex: none;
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
