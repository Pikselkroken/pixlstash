<template>
  <div
    v-if="chips.length"
    ref="rootEl"
    class="filter-strip"
    :class="{ 'filter-strip--inline': inline }"
    role="region"
    aria-label="Active filters"
  >
    <div class="filter-strip-chips">
      <span
        v-for="(chip, index) in chips"
        :key="chip.key"
        class="filter-chip"
      >
        <span class="filter-chip-text"
          ><span class="filter-chip-kind">{{ chip.kind }}</span>
          <span
            v-if="chip.swatch"
            class="colour-mark filter-chip-swatch"
            :style="{ '--swatch': chip.swatch.fill }"
            aria-hidden="true"
          ></span>
          {{ chip.value }}</span
        >
        <button
          class="filter-chip-x"
          type="button"
          :aria-label="`Remove filter: ${chip.kind} ${chip.value}`"
          @click="keepFocus(() => chip.remove(), index)"
        >
          <v-icon size="14">mdi-close</v-icon>
        </button>
      </span>
    </div>
    <span class="filter-strip-tail">
      <span class="filter-strip-count"
        ><template v-if="countUnknown"
          ><span aria-hidden="true">{{ UNKNOWN_FIGURE }}</span
          ><span class="visually-hidden">unknown</span></template
        >{{ ofLabel }}</span
      >
      <!-- Save these filters as a set that fills itself (#2148). -->
      <button
        v-if="onSaveSmartSet"
        class="filter-strip-clear"
        type="button"
        data-testid="save-smart-set"
        data-guide="filters-smart-sets.save-smart-set"
        @click="onSaveSmartSet()"
      >
        Save as smart set…
        <Tooltip
          text="A set that fills itself with every picture these filters match, now and as the library changes"
          activator="parent"
        />
      </button>
      <button
        class="filter-strip-clear"
        type="button"
        :aria-keyshortcuts="ownsEscape ? 'Escape' : undefined"
        @click="keepFocus(clearAll)"
      >
        Clear all
        <Tooltip
          v-if="ownsEscape"
          text="Clear all filters (Esc)"
          activator="parent"
        />
      </button>
    </span>
  </div>
</template>

<script setup>
/**
 * The row of active filters under the toolbar: one chip per filter, each with
 * its own ×, and Clear all at the end. It is only there while a filter is on.
 *
 * **Two screens, one strip.** Given no `chips` it draws the picture grid's, off
 * the filter store, positioned under that grid's selection bar. The Workflows
 * screen (F7) hands its own chips and `inline`, because its toolbar is in the
 * normal flow and a strip absolutely positioned against a selection bar it
 * does not have would sit on top of the first row of cards. Everything a chip
 * needs is in the chip - a `kind`, a `value` and its own `remove` - so nothing
 * here knows which screen it is on.
 */
import { computed, nextTick, ref } from "vue";
import { useFilterCounts } from "../../composables/useFilterCounts";
import { useFilterStore } from "../../stores/useFilterStore";
import { useGridStore } from "../../stores/useGridStore";
import { filterChips } from "../../utils/filterChips";
import { UNKNOWN_FIGURE } from "../../utils/keepCoverOnly";
import Tooltip from "../widgets/Tooltip.vue";

const props = defineProps({
  // The grid's view with no filters, pre-encoded (buildFilterCountBaseQuery).
  countBaseQuery: { type: String, default: null },
  allPicturesView: { type: Boolean, default: true },
  // `[{key, kind, value, remove}]`. Null means "the picture grid's own".
  chips: { type: Array, default: null },
  // What the tail says instead of the picture grid's "N of M".
  ofLabel: { type: String, default: null },
  // In the normal flow rather than pinned under the selection bar.
  inline: { type: Boolean, default: false },
  // One call that clears everything, for an owner that can do it in one.
  // Without it Clear all removes the chips one at a time, which is right for
  // the picture grid (each removal is a cheap store write) and wrong for the
  // Workflows screen, where two of the filters are the server's and each
  // removal costs a grid read.
  onClearAll: { type: Function, default: null },
  // Esc reaches Clear all: nothing selected and no search left to clear.
  ownsEscape: { type: Boolean, default: false },
  // Save the view as a smart set (#2148). Null draws no button: the
  // Workflows screen, a search, the Scrapheap, a share link.
  onSaveSmartSet: { type: Function, default: null },
});

const store = useFilterStore();
const gridStore = useGridStore();
const rootEl = ref(null);

const chips = computed(
  () =>
    props.chips ??
    filterChips(store, { allPicturesView: props.allPicturesView }),
);

// The view's size, the "of N", from the same cache the menu header reads.
const { count } = useFilterCounts(() => props.countBaseQuery);
const total = computed(() => (chips.value.length ? count("") : undefined));

// Screen readers skip a bare dash or read it as punctuation, so the template
// pairs the unknown count's dash with hidden text that says so.
const countUnknown = computed(
  () => props.ofLabel == null && gridStore.matchCount == null,
);

const ofLabel = computed(() => {
  if (props.ofLabel != null) return props.ofLabel;
  const n = countUnknown.value ? "" : gridStore.matchCount.toLocaleString();
  return total.value == null ? n : `${n} of ${total.value.toLocaleString()}`;
});

/**
 * Run a removal without dropping keyboard focus to the page.
 *
 * A removed chip takes its focused × with it, and the last one (or Clear all)
 * takes the whole strip. Focus goes to the chip now in the removed one's
 * place, else the one before it, else the screen's Filters button, as the
 * reviews inspector hands focus on after a delete.
 *
 * @param {() => void} remove
 * @param {number} [index=0] - the removed chip's place in the row.
 */
async function keepFocus(remove, index = 0) {
  const root = rootEl.value;
  const hadFocus = root?.contains(document.activeElement);
  // Read before the removal: once the strip unmounts it has no parent.
  const host = root?.parentElement;
  remove();
  if (!hadFocus) return;
  await nextTick();
  const active = document.activeElement;
  if (active && active !== document.body && active.isConnected) return;
  const xs = rootEl.value?.querySelectorAll(".filter-chip-x") ?? [];
  if (xs.length) {
    xs[Math.min(index, xs.length - 1)].focus();
    return;
  }
  for (let el = host; el; el = el.parentElement) {
    const button = el.querySelector("[data-filters-button]");
    if (button) {
      button.focus();
      return;
    }
  }
}

function clearAll() {
  if (props.onClearAll) {
    props.onClearAll();
    return;
  }
  for (const chip of chips.value) chip.remove();
}
</script>

<style scoped>
.filter-strip {
  position: absolute;
  left: 0;
  top: var(--selbar-height, 48px);
  width: 100%;
  height: var(--toolbar-height);
  box-sizing: border-box;
  z-index: calc(var(--z-sticky) - 1);
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: 0 var(--space-3);
  background: rgba(var(--v-theme-toolbar), 0.95);
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}
/* After `.filter-strip`, not before: same specificity, so source order is what
   makes the modifier win. */
.filter-strip--inline {
  position: static;
  width: auto;
  z-index: auto;
}
.filter-strip-chips {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  overflow-x: auto;
  /* Visible, so chips past the edge read as more to scroll to. */
  scrollbar-width: thin;
}
.filter-chip {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
  height: var(--control-h-sm);
  padding-left: var(--space-3);
  border-radius: var(--radius-sm);
  background: color-mix(
    in srgb,
    rgb(var(--v-theme-on-surface)) 10%,
    transparent
  );
  color: rgb(var(--v-theme-on-surface));
  font-size: var(--text-sm);
  white-space: nowrap;
}
.filter-chip-text {
  padding-right: var(--space-1);
}
.filter-chip-swatch {
  vertical-align: middle;
}
.filter-chip-kind {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
.filter-chip-x {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  margin-right: var(--space-1);
  border-radius: var(--radius-sm);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
.filter-chip-x:hover {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-surface-error));
}
.filter-strip-tail {
  margin-left: auto;
  display: flex;
  align-items: center;
  flex-shrink: 0;
  gap: var(--space-2);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
.filter-strip-count {
  font-variant-numeric: tabular-nums;
}
.filter-strip-clear {
  height: var(--control-h-sm);
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-on-surface));
}
.filter-strip-clear:hover {
  background: var(--hover-wash);
}
</style>
