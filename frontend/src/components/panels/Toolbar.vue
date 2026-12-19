<template>
  <div
    class="selection-bar-overlay"
    :class="{ 'selection-bar-overlay--searching': gbSearchOpen }"
  >
    <div class="selection-bar-content">
      <div class="selection-bar-left">
        <AppBarButton
          v-if="sidebarStore.sidebarForcedHidden"
          class="tb-mobile-nav"
          icon="menu"
          :aria-expanded="sidebarStore.sidebarVisible"
          tooltip="Open library navigation"
          @click="sidebarStore.revealSidebar()"
        />
        <div
          v-if="sidebarStore.sidebarForcedHidden"
          class="bar-separator tb-mobile-nav-separator"
        ></div>
        <!-- ── Sort split-button ──────────────────────────────────── -->
        <v-menu
          v-model="gbSortMenuOpen"
          :close-on-content-click="false"
          location="bottom start"
          origin="top start"
          :offset="8"
          transition="scale-transition"
        >
          <template #activator="{ props: menuProps }">
            <div
              class="bar-split-button"
              data-guide="filters-smart-sets.sort"
              :class="{ 'bar-split-button--open': gbSortMenuOpen }"
            >
              <AppBarButton
                class="bar-split-toggle"
                :icon="gbSortButtonIcon"
                :tooltip="gbSortDirectionLabel"
                :disabled="
                  gbSortModel === LIKENESS_GROUPS_SORT_KEY_GB ||
                  (gbIsRandomSort && gbSearchActive)
                "
                data-testid="sort-direction"
                @click.stop="gbToggleSortDirection"
              />
              <AppBarButton
                v-bind="menuProps"
                class="bar-split-menu"
                chevron
                :tooltip="gbSortButtonLabel"
              >
                <span class="bar-btn-sort-type">{{ gbSortTypeName }}</span>
                <span
                  v-if="gbSortSecondaryLabel"
                  class="bar-btn-sort-secondary"
                  >{{ gbSortSecondaryLabel }}</span
                >
              </AppBarButton>
            </div>
          </template>
          <div class="tbm gb-sort-panel">
            <span class="tbm-caret tbm-caret--start"></span>
            <div class="tbm-header">
              <v-icon size="18" class="tbm-header-icon">{{
                gbSortTypeIcon
              }}</v-icon>
              <span class="tbm-title">Sort order</span>
              <span class="tbm-spacer"></span>
              <button
                class="tbm-ghost"
                type="button"
                :disabled="
                  gbSearchActive || gbSortModel === LIKENESS_GROUPS_SORT_KEY_GB
                "
                @click="gbToggleSortDirection"
              >
                <v-icon size="16">{{ gbSortButtonIcon }}</v-icon>
                <span>{{ gbSortDirectionLabel }}</span>
              </button>
            </div>

            <div v-if="gbSearchActive" class="tbm-section gb-sort-search-note">
              Search relevance (fixed)
            </div>

            <!-- Shown once, in the slot the removed sort order used to occupy.
                 A user who reached for "Likeness Groups" here needs one line
                 telling them where the capability went, not a changelog. -->
            <div
              v-if="dedupMigrationNotice.visible.value"
              class="tbm-section gb-sort-migration-note"
              data-testid="sort-migration-notice"
            >
              <v-icon size="16">mdi-content-duplicate</v-icon>
              <span class="gb-sort-migration-text">
                Looking for Likeness Groups? Duplicates now has its own place in
                the sidebar, with a count and a one-key review queue.
              </span>
              <AppButton
                size="sm"
                class="gb-sort-migration-open"
                @click="openDuplicatesFromNotice"
              >
                Open Duplicates
              </AppButton>
              <AppBarButton
                icon="close"
                aria-label="Hide this notice"
                @click="dedupMigrationNotice.dismiss()"
              />
            </div>

            <div class="tbm-section">
              <OptionRows
                :options="sortRowOptions"
                :model-value="gbSortMenuModel"
                :columns="2"
                :disabled="gbSearchActive"
                aria-label="Sort order"
                @update:model-value="gbHandleSortModelUpdate($event, false)"
                @pick="gbCloseSortMenuOnPick"
              >
                <template #meta="{ option }">
                  <span
                    v-if="option.id === STACK_UPDATED_AT_SORT_KEY"
                    class="gb-sort-filter-badge"
                    aria-label="Only available when viewing stacks"
                    role="img"
                  >
                    <Tooltip
                      text="Only available when viewing stacks"
                      activator="parent"
                      :describe="false"
                    />
                    <v-icon size="14">mdi-filter-outline</v-icon>
                  </span>
                </template>
              </OptionRows>
            </div>

            <div
              v-if="gbSortMenuModel === SIMILARITY_SORT_KEY_GB"
              class="tbm-section"
            >
              <span class="tbm-label">Similarity to …</span>
              <div
                class="gb-sim-grid"
                :class="{
                  'tbm-toggle--pending': gbIsPendingSimilarityParameter,
                }"
              >
                <button
                  v-for="opt in sortStore.similarityCharacterOptions ?? []"
                  :key="opt.value"
                  class="gb-sim-btn"
                  :class="{
                    'gb-sim-btn--on': gbSimilarityCharacterModel === opt.value,
                  }"
                  type="button"
                  :disabled="!gbHasSimilarityOptions"
                  :title="opt.text"
                  @click="gbHandleSimilarityOptionClick(opt.value)"
                >
                  <img
                    v-if="opt.thumbnail"
                    :src="opt.thumbnail"
                    class="gb-sim-avatar"
                    alt=""
                  />
                  <span
                    v-else
                    class="gb-sim-avatar gb-sim-avatar--placeholder"
                  ></span>
                  <span class="gb-sim-name">{{ opt.text }}</span>
                </button>
              </div>
            </div>

            <div
              v-if="gbSortMenuModel === LIKENESS_GROUPS_SORT_KEY_GB"
              class="tbm-section"
            >
              <span class="tbm-label">Group strictness</span>
              <div
                class="tbm-grid-2"
                :class="{ 'tbm-toggle--pending': gbIsPendingStackParameter }"
              >
                <button
                  v-for="opt in gbStackThresholdOptions"
                  :key="opt.value"
                  class="tbm-toggle"
                  :class="{
                    'tbm-toggle--on': gbStackThresholdModel === opt.value,
                  }"
                  type="button"
                  @click="
                    gbStackThresholdModel = opt.value;
                    gbHandleStackThresholdOptionClick(opt.value);
                  "
                >
                  <span class="tbm-toggle-label">{{ opt.label }}</span>
                </button>
              </div>
            </div>
          </div>
        </v-menu>
        <!-- ── Filter button ──────────────────────────────────────── -->
        <!-- The count is the filters the strip and the search field's tokens
             show (one state, three views). The menu stays open through every choice
             (close-on-content-click off); Esc, a click outside or the funnel
             close it. -->
        <v-menu
          v-model="gbFilterMenuOpen"
          :close-on-content-click="false"
          location="bottom start"
          origin="top start"
          :offset="8"
          transition="scale-transition"
        >
          <template #activator="{ props: menuProps }">
            <AppBarButton
              v-bind="menuProps"
              icon="filter-outline"
              :active="filterChipCount > 0 && !gbFilterMenuOpen"
              :open="gbFilterMenuOpen"
              :badge="filterChipCount || null"
              tooltip="Filters"
              aria-label="Filters"
              data-guide="filters-smart-sets.filter-grid"
              ><span class="tb-label">Filter</span></AppBarButton
            >
          </template>
          <FilterMenu
            :count-base-query="props.filterCountBaseQuery"
            :all-pictures-view="isAllPicturesView"
            :open="gbFilterMenuOpen"
          />
        </v-menu>
        <!-- ── View button ────────────────────────────────────────── -->
        <v-menu
          v-model="gbViewMenuOpen"
          :close-on-content-click="false"
          location="bottom end"
          origin="top end"
          :offset="8"
          transition="scale-transition"
        >
          <template #activator="{ props: menuProps }">
            <AppBarButton
              v-bind="menuProps"
              class="tb-view"
              icon="view-grid"
              :open="gbViewMenuOpen"
              tooltip="View options"
              aria-label="View options"
              data-guide="browse-inspect.grid-layouts"
              ><span class="tb-label">View</span></AppBarButton
            >
          </template>
          <div class="tbm gb-view-panel">
            <span class="tbm-caret tbm-caret--end"></span>
            <div class="tbm-header">
              <v-icon size="18" class="tbm-header-icon">mdi-view-grid</v-icon>
              <span class="tbm-title">Grid view</span>
              <span class="tbm-spacer"></span>
              <button
                class="tbm-btn tbm-btn--compact"
                :class="{ 'tbm-btn--on': gbCompactModeModel }"
                type="button"
                @click="gbCompactModeModel = !gbCompactModeModel"
              >
                <v-icon size="16">mdi-view-compact-outline</v-icon>
                <span>Compact</span>
              </button>
            </div>

            <div class="tbm-section gb-size-section">
              <div class="gb-size-controls">
                <Tooltip
                  text="Smallest that fits this window"
                  activator="parent"
                  :disabled="!gbSizeAtFloor"
                />
                <span class="gb-columns-label">Size</span>
                <v-slider
                  class="gb-columns-slider"
                  v-model="gbSliderSize"
                  :min="0"
                  :max="gbMaxSizeLevel"
                  :step="1"
                  density="compact"
                  hide-details
                  color="primary"
                  thumb-color="primary"
                  @end="gbCommitSize"
                />
              </div>
              <span class="gb-size-value">{{ gbSizeLabel }}</span>
            </div>

            <div class="tbm-section">
              <span class="tbm-label">Stacks</span>
              <div class="gb-stacks-actions">
                <AppButton
                  icon-left="arrow-expand-vertical"
                  block
                  :disabled="gbExpandAllStacksDisabled"
                  @click="emit('expand-all-stacks')"
                >
                  Expand all
                </AppButton>
                <AppButton
                  icon-left="arrow-collapse-vertical"
                  block
                  :disabled="gbCollapseAllStacksDisabled"
                  @click="emit('collapse-all-stacks')"
                >
                  Collapse all
                </AppButton>
              </div>
            </div>

            <div class="tbm-section">
              <span class="tbm-label">Overlays</span>
              <div class="tbm-grid-2">
                <button
                  v-for="ovl in gbOverlayOptions"
                  :key="ovl.key"
                  class="tbm-toggle tbm-toggle--vertical"
                  :class="{ 'tbm-toggle--on': ovl.model.value }"
                  :title="ovl.label"
                  type="button"
                  @click="ovl.model.value = !ovl.model.value"
                >
                  <v-icon size="18" class="tbm-toggle-icon">{{
                    ovl.icon
                  }}</v-icon>
                  <span class="tbm-toggle-label">{{ ovl.label }}</span>
                </button>
              </div>
            </div>
          </div>
        </v-menu>
        <!-- ── Inbox period (the Inbox only) ─────────────────────────────
             A view setting like Sort, so the same dim-prefix bar button; the
             menu is the shared one (`.ctx-menu`), a radio row per period with
             how many pictures it would hold. Leaving the Inbox drops the
             button; the store keeps the period for next time. -->
        <template v-if="isInboxView">
          <div class="bar-separator"></div>
          <v-menu
            v-model="inboxMenuOpen"
            location="bottom start"
            origin="top start"
            :offset="8"
          >
            <template #activator="{ props: menuProps }">
              <AppBarButton
                v-bind="menuProps"
                chevron
                :open="inboxMenuOpen"
                :aria-label="`Added: ${inboxStore.periodInfo.label}`"
                data-testid="inbox-period"
                ><span class="bar-btn-prefix tb-label">Added:</span
                >{{ inboxStore.periodInfo.label }}</AppBarButton
              >
            </template>
            <div
              ref="inboxMenuEl"
              class="ctx-menu"
              role="menu"
              tabindex="-1"
              aria-label="Added in"
              @keydown="onMenuKeydown"
            >
              <div class="ctx-label section-label">Added in</div>
              <template v-for="option in INBOX_PERIODS" :key="option.id">
                <div v-if="option.id === 'all'" class="ctx-sep"></div>
                <button
                  class="ctx-item"
                  type="button"
                  role="menuitemradio"
                  :aria-checked="option.id === inboxStore.period"
                  :data-autofocus="
                    option.id === inboxStore.period ? '' : undefined
                  "
                  :data-testid="`inbox-period-${option.id}`"
                  @click="pickInboxPeriod(option.id)"
                >
                  <span class="ctx-icon" aria-hidden="true"></span>
                  <span class="ctx-label-text">{{ option.label }}</span>
                  <span class="ctx-meta">{{ inboxCountText(option.id) }}</span>
                  <v-icon
                    v-if="option.id === inboxStore.period"
                    class="ctx-check"
                    >mdi-check</v-icon
                  >
                  <span v-else class="ctx-check" aria-hidden="true"></span>
                </button>
              </template>
            </div>
          </v-menu>
        </template>
        <!-- No ⋯ overflow here: View was its only member, and a burger
             holding one control is that control's glyph behind an extra
             click. View keeps its glyph at every width instead. The toolbar
             is browse-only (#2160); Generate left it too, so a run starts
             from a selection, a picture, a person or set, or the Workflows
             screen. -->
      </div>
      <!-- No separator between the groups: the elastic gap IS the left|right
           boundary (two-boundary rule, docs/design/toolbar-responsive-
           decisions.md amendment). A leading rule here once boxed the button
           after it, and its narrow-width gap-guard twin drew a double rule. -->
      <div class="selection-bar-right">
        <!-- ── Toolbar: Search. The field itself: focused, it widens in place
             and drops its list; View (and, in a bar of 700px or less, Sort's
             value) steps aside meanwhile. -->
        <SearchTokenField
          data-guide="search.search-field"
          ref="searchInputRef"
          :all-pictures-view="isAllPicturesView"
          :count-base-query="props.filterCountBaseQuery"
          @update:open="gbSearchOpen = $event"
        />
        <!-- ── The app-wide tail: undo/redo + History and the rail toggle
             (shared with every destination, which is why it lives in its own
             component). Never folds (amendment #2). -->
        <TbGlobalActions />
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, ref, watch } from "vue";
import { useFilterStore } from "../../stores/useFilterStore";
import { useSortStore } from "../../stores/useSortStore";
import { useGridStore } from "../../stores/useGridStore";
import { useSearchStore } from "../../stores/useSearchStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { INBOX_PERIODS, useInboxStore } from "../../stores/useInboxStore";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import {
  MAX_THUMBNAIL_SIZE_LEVEL,
  DEFAULT_THUMBNAIL_SIZE_LEVEL,
  sizeLabelForLevel,
} from "../../utils/thumbnailSizes";
import FilterMenu from "./FilterMenu.vue";
import SearchTokenField from "./SearchTokenField.vue";
import { filterChips } from "../../utils/filterChips";
import TbGlobalActions from "./TbGlobalActions.vue";
import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import OptionRows from "../widgets/OptionRows.vue";
import { useOneTimeNotice } from "../../composables/useOneTimeNotice";
const props = defineProps({
  selectedCharacter: String,
  selectedSort: { type: String, default: "" },
  allPicturesId: { type: String, required: true },
  comfyuiConfigured: { type: Boolean, default: false },
  // The grid's view with no filters, for the filter menu's counts.
  filterCountBaseQuery: { type: String, default: null },
});

const emit = defineEmits([
  "expand-all-stacks",
  "collapse-all-stacks",
  "open-duplicates",
]);

// ── Inbox period ──────────────────────────────────────────────────────────
const selectionStore = useSelectionStore();
const inboxStore = useInboxStore();
const isInboxView = computed(() =>
  Boolean(selectionStore.selectedFolderFilter?.inbox),
);
const inboxMenuOpen = ref(false);
const inboxMenuEl = ref(null);

// Every row's count is read as the menu opens, so each period says what it
// would hold before it is picked. The current period is focused, as a menu of
// choices opens on its value; `v-menu` mounts its content on open.
watch(inboxMenuOpen, async (isOpen) => {
  if (!isOpen) return;
  void inboxStore.refreshAllCounts();
  await nextTick();
  requestAnimationFrame(() =>
    inboxMenuEl.value?.querySelector("[data-autofocus]")?.focus(),
  );
});

function pickInboxPeriod(id) {
  inboxMenuOpen.value = false;
  inboxStore.setPeriod(id);
}

/** A row's count, or nothing until it has been read. */
function inboxCountText(id) {
  const n = inboxStore.counts[id];
  return n == null ? "" : n.toLocaleString();
}

// Shown once per browser and then never again. A migration nudge that came back
// after a reload would be an ad, so the flag is persisted rather than held in
// the transient notice store.
const dedupMigrationNotice = useOneTimeNotice("dedup-sort-migration");

/** Dismiss the notice and take the user to where the capability moved. */
function openDuplicatesFromNotice() {
  dedupMigrationNotice.dismiss();
  gbSortMenuOpen.value = false;
  emit("open-duplicates");
}

const LIKENESS_GROUPS_SORT_KEY = "LIKENESS_GROUPS";
const STACK_UPDATED_AT_SORT_KEY = "STACK_UPDATED_AT";
const RANDOM_SORT_KEY = "RANDOM";

// The Likeness Groups sort order is gone from the menu in 1.9. It was a lens,
// not a task: it never told you how many duplicates you had, offered no verdict,
// had no bulk action, and forgot everything the moment you changed sort. It also
// implied a whole-library comparison every time it was used. The signal survives
// in the Duplicates destination, which builds groups you can act on instead of
// shuffling the grid.
//
// The backend still serves the mechanism, so a deep link or a saved preference
// that names it keeps working; it simply has no menu row any more, and the
// migration notice below points at where it went.
// ═══════════════════════════════════════════════════════════════════════════════
// Pinia stores (replaces gridBarState and toolbarState provide/inject)
// ═══════════════════════════════════════════════════════════════════════════════
const filterStore = useFilterStore();
const sortStore = useSortStore();
const gridStore = useGridStore();
const searchStore = useSearchStore();
const sidebarStore = useSidebarStore();

// Stack time belongs to the stack-deck lens, not to loose pictures. Keep it
// visibly special while that lens is active and absent everywhere else. A
// persisted/deep-linked stack-time sort also falls back safely when the user
// leaves the stacked view, so a hidden menu choice can never remain active.
const filteredSortOptions = computed(() =>
  (sortStore.sortOptions ?? []).filter((opt) => {
    if (opt.value === LIKENESS_GROUPS_SORT_KEY) return false;
    if (opt.value === STACK_UPDATED_AT_SORT_KEY) {
      return filterStore.stackStateFilter === "stacked";
    }
    return true;
  }),
);

watch(
  [() => filterStore.stackStateFilter, () => sortStore.selectedSort],
  ([stackState, selectedSort]) => {
    if (
      stackState !== "stacked" &&
      String(selectedSort || "").toUpperCase() === STACK_UPDATED_AT_SORT_KEY
    ) {
      sortStore.selectedSort = "DATE";
    }
  },
  { immediate: true },
);

// ── Grid Bar: Sort ─────────────────────────────────────────────────────────────
const SIMILARITY_SORT_KEY_GB = "CHARACTER_LIKENESS";
const LIKENESS_GROUPS_SORT_KEY_GB = "LIKENESS_GROUPS";
const gbSortMenuOpen = ref(false);
const gbPendingSortSelection = ref(null);

// True while a text search is active - sort is then locked to relevance.
const gbSearchActive = computed(() =>
  Boolean(searchStore.searchQuery && searchStore.searchQuery.trim()),
);

// ── Grid Bar: Search (the field widens in place while it has focus) ────────────
const searchInputRef = ref(null);
const gbSearchOpen = ref(false);

// The global "F" shortcut focuses the search field (App bumps this token rather
// than holding a ref down through ImageGrid → Toolbar).
watch(
  () => searchStore.searchFocusToken,
  () => searchInputRef.value?.focus(),
);

const gbSortModel = computed({
  get: () => sortStore.selectedSort ?? "",
  set: (value) => {
    sortStore.selectedSort = value != null ? String(value) : "";
  },
});

const gbDescendingModel = computed({
  get: () => sortStore.selectedDescending ?? true,
  set: (value) => {
    sortStore.selectedDescending = Boolean(value);
  },
});

const gbSortMenuModel = computed(
  () => gbPendingSortSelection.value ?? gbSortModel.value,
);

const gbPendingSortKey = computed(() =>
  String(gbSortMenuModel.value || "").toUpperCase(),
);
const gbCommittedSortKey = computed(() =>
  String(gbSortModel.value || "").toUpperCase(),
);

const gbIsPendingParameterSortCommit = computed(
  () =>
    gbSortRequiresParameter(gbPendingSortKey.value) &&
    gbPendingSortKey.value !== gbCommittedSortKey.value,
);
const gbIsPendingSimilarityParameter = computed(
  () =>
    gbIsPendingParameterSortCommit.value &&
    gbPendingSortKey.value === SIMILARITY_SORT_KEY_GB,
);
const gbIsPendingStackParameter = computed(
  () =>
    gbIsPendingParameterSortCommit.value &&
    gbPendingSortKey.value === LIKENESS_GROUPS_SORT_KEY_GB,
);

watch(gbSortMenuOpen, (isOpen) => {
  if (isOpen) gbPendingSortSelection.value = gbSortModel.value;
  else gbPendingSortSelection.value = null;
});

const gbHasSimilarityOptions = computed(
  () =>
    Array.isArray(sortStore.similarityCharacterOptions) &&
    sortStore.similarityCharacterOptions.length > 0,
);

const gbSimilarityCharacterModel = computed({
  get: () => sortStore.selectedSimilarityCharacter ?? null,
  set: (value) => {
    sortStore.selectedSimilarityCharacter = value ?? null;
  },
});

const gbStackThresholdOptions = [
  { label: "Very Loose", value: "0.92" },
  { label: "Loose", value: "0.95" },
  { label: "Medium", value: "0.97" },
  { label: "Strict", value: "0.99" },
  { label: "Very Strict", value: "0.995" },
];

const gbStackThresholdModel = computed({
  get: () => {
    const v = sortStore.stackThreshold;
    if (v == null || v === "") return "0.92";
    const parsed = parseFloat(String(v));
    if (!Number.isFinite(parsed) || parsed <= 0) return "0.92";
    return String(v);
  },
  set: (value) => {
    sortStore.stackThreshold = value;
  },
});

const GB_SORT_ICON_MAP = {
  DATE: "mdi-calendar",
  IMPORTED_AT: "mdi-calendar-import",
  SMART_SCORE: "mdi-brain",
  SCORE: "mdi-star",
  NAME: "mdi-sort-alphabetical",
  IMAGE_SIZE: "mdi-image-size-select-large",
  RANDOM: "mdi-shuffle",
  TEXT_CONTENT: "mdi-text-recognition",
  CHARACTER_LIKENESS: "mdi-account-search",
  LIKENESS_GROUPS: "mdi-layers",
  STACK_UPDATED_AT: "mdi-layers-edit",
};

function gbGetSortIcon(value) {
  if (!value) return "mdi-sort";
  return GB_SORT_ICON_MAP[String(value).toUpperCase()] || "mdi-sort";
}

const sortRowOptions = computed(() =>
  filteredSortOptions.value.map((opt) => ({
    id: opt.value,
    label: opt.label,
    // The Guide rings one order by it (catalogue.js).
    testid: `sort-${opt.value}`,
  })),
);

function gbSortRequiresParameter(sortValue) {
  const key = String(sortValue || "").toUpperCase();
  return key === SIMILARITY_SORT_KEY_GB || key === LIKENESS_GROUPS_SORT_KEY_GB;
}

function gbCommitSortSelection(sortValue) {
  gbSortModel.value = sortValue != null ? String(sortValue) : "";
}

function gbHandleSortModelUpdate(sortValue, closeMenu = true) {
  if (searchStore.searchQuery && searchStore.searchQuery.trim()) return;
  gbPendingSortSelection.value = sortValue != null ? String(sortValue) : "";
  if (!gbSortRequiresParameter(gbPendingSortSelection.value)) {
    gbCommitSortSelection(gbPendingSortSelection.value);
    if (closeMenu) gbSortMenuOpen.value = false;
  }
}

// A click closes the menu; an arrow applies the sort and leaves it open, so the
// list can be browsed from the keyboard. A click on Random always shuffles
// again (#3822), even when Random is already the sort and nothing else changes.
function gbCloseSortMenuOnPick(sortValue) {
  if (String(sortValue ?? "").toUpperCase() === RANDOM_SORT_KEY) {
    sortStore.reshuffleRandom();
  }
  if (!gbSortRequiresParameter(String(sortValue ?? ""))) {
    gbSortMenuOpen.value = false;
  }
}

function gbHandleSimilarityOptionClick(selectedValue) {
  if (
    String(gbSortMenuModel.value || "").toUpperCase() === SIMILARITY_SORT_KEY_GB
  ) {
    if (selectedValue != null) {
      sortStore.selectedSimilarityCharacter = selectedValue;
    }
    gbCommitSortSelection(SIMILARITY_SORT_KEY_GB);
    gbSortMenuOpen.value = false;
  }
}

function gbHandleStackThresholdOptionClick() {
  if (
    String(gbSortMenuModel.value || "").toUpperCase() ===
    LIKENESS_GROUPS_SORT_KEY_GB
  ) {
    gbCommitSortSelection(LIKENESS_GROUPS_SORT_KEY_GB);
    gbSortMenuOpen.value = false;
  }
}

// A shuffled order has no direction to reverse, so under Random the direction
// button shuffles instead (#3822).
const gbIsRandomSort = computed(
  () => gbCommittedSortKey.value === RANDOM_SORT_KEY,
);

function gbToggleSortDirection() {
  if (gbIsRandomSort.value) {
    sortStore.reshuffleRandom();
    return;
  }
  gbDescendingModel.value = !gbDescendingModel.value;
}

const gbSelectedSortOption = computed(() =>
  filteredSortOptions.value.find((opt) => opt.value === gbSortModel.value),
);
const gbSelectedSimilarityOption = computed(() =>
  (sortStore.similarityCharacterOptions ?? []).find(
    (opt) => opt.value === gbSimilarityCharacterModel.value,
  ),
);
const gbSelectedStackThresholdOption = computed(() =>
  gbStackThresholdOptions.find(
    (opt) => opt.value === gbStackThresholdModel.value,
  ),
);

const gbSortButtonLabel = computed(() => {
  if (searchStore.searchQuery && searchStore.searchQuery.trim())
    return "Search relevance";
  if (gbSortModel.value === SIMILARITY_SORT_KEY_GB)
    return gbSelectedSimilarityOption.value?.text
      ? `Similarity: ${gbSelectedSimilarityOption.value.text}`
      : "Similarity";
  if (gbSortModel.value === LIKENESS_GROUPS_SORT_KEY_GB)
    return gbSelectedStackThresholdOption.value?.label
      ? `Groups: ${gbSelectedStackThresholdOption.value.label}`
      : "Groups";
  return gbSelectedSortOption.value?.label || "Sort";
});

const gbSortTypeName = computed(() => {
  if (searchStore.searchQuery && searchStore.searchQuery.trim())
    return "Search relevance";
  if (gbSortModel.value === SIMILARITY_SORT_KEY_GB) return "Similarity";
  if (gbSortModel.value === LIKENESS_GROUPS_SORT_KEY_GB) return "Groups";
  return gbSelectedSortOption.value?.label || "Sort";
});

const gbSortSecondaryLabel = computed(() => {
  if (gbSortModel.value === SIMILARITY_SORT_KEY_GB)
    return gbSelectedSimilarityOption.value?.text || null;
  if (gbSortModel.value === LIKENESS_GROUPS_SORT_KEY_GB)
    return gbSelectedStackThresholdOption.value?.label || null;
  return null;
});

const gbSortButtonIcon = computed(() => {
  if (gbIsRandomSort.value) return "mdi-shuffle";
  return gbDescendingModel.value ? "mdi-sort-descending" : "mdi-sort-ascending";
});
const gbSortDirectionLabel = computed(() => {
  if (gbIsRandomSort.value) return "Shuffle";
  return gbDescendingModel.value ? "Descending" : "Ascending";
});

const gbSortTypeIcon = computed(() => {
  if (searchStore.searchQuery && searchStore.searchQuery.trim())
    return "mdi-magnify";
  return gbGetSortIcon(gbSortModel.value);
});

// ── Grid Bar: Filter ───────────────────────────────────────────────────────────
const gbFilterMenuOpen = ref(false);
// The funnel is lit exactly when the strip has a chip: the chips are the one
// answer to "which filters are on", so the two cannot disagree.
const isAllPicturesView = computed(
  () =>
    String(props.selectedCharacter ?? "") === String(props.allPicturesId ?? ""),
);
const filterChipCount = computed(
  () =>
    filterChips(filterStore, { allPicturesView: isAllPicturesView.value })
      .length,
);

// ── Grid Bar: View ─────────────────────────────────────────────────────────────
const gbViewMenuOpen = ref(false);
const gbMaxSizeLevel = MAX_THUMBNAIL_SIZE_LEVEL;
const gbPendingSize = ref(gridStore.sizeLevel ?? DEFAULT_THUMBNAIL_SIZE_LEVEL);
// The square grid clamps a level's columns to what fits the width, so in a
// narrow window the smallest levels all draw the same grid. The slider stops
// at the largest of them and the steps below it are off. Only what the slider
// shows is raised: the stored level stays, and a wider window brings it back.
// The grid only lowers a level's columns, so the steps run together at the
// small end alone. Justified rows take their height from every level.
const gbSizeFloor = computed(() => {
  if (gridStore.thumbnailMode !== "square") return 0;
  const densest = gridStore.columnsForLevel(0);
  let floor = 0;
  while (
    floor < gbMaxSizeLevel &&
    gridStore.columnsForLevel(floor + 1) === densest
  )
    floor++;
  return floor;
});
const gbSliderSize = computed({
  get: () => Math.max(gbPendingSize.value, gbSizeFloor.value),
  set: (v) => {
    gbPendingSize.value = Math.max(v, gbSizeFloor.value);
  },
});
const gbSizeAtFloor = computed(
  () => gbSizeFloor.value > 0 && gbSliderSize.value === gbSizeFloor.value,
);
const gbSizeLabel = computed(() => sizeLabelForLevel(gbSliderSize.value));

watch(
  () => gridStore.sizeLevel,
  (v) => {
    if (!gbViewMenuOpen.value)
      gbPendingSize.value = v ?? DEFAULT_THUMBNAIL_SIZE_LEVEL;
  },
);

watch(gbViewMenuOpen, (isOpen) => {
  if (isOpen)
    gbPendingSize.value = gridStore.sizeLevel ?? DEFAULT_THUMBNAIL_SIZE_LEVEL;
});

function gbCommitSize() {
  gridStore.sizeLevel = gbPendingSize.value;
}

const gbCompactModeModel = computed({
  get: () => gridStore.compactMode,
  set: (v) => {
    gridStore.compactMode = Boolean(v);
  },
});
const gbShowFaceBboxesModel = computed({
  get: () => gridStore.showFaceBboxes,
  set: (v) => {
    gridStore.showFaceBboxes = Boolean(v);
  },
});
const gbShowDetectionsModel = computed({
  get: () => gridStore.showDetections,
  set: (v) => {
    gridStore.showDetections = Boolean(v);
  },
});
const gbShowProblemIconModel = computed({
  get: () => gridStore.showProblemIcon,
  set: (v) => {
    gridStore.showProblemIcon = Boolean(v);
  },
});

const gbShowSetTabsModel = computed({
  get: () => gridStore.showSetTabs,
  set: (v) => {
    gridStore.showSetTabs = Boolean(v);
  },
});

const gbOverlayOptions = computed(() => [
  {
    key: "faces",
    label: "Face boxes",
    icon: "mdi-face-recognition",
    model: {
      get value() {
        return gbShowFaceBboxesModel.value;
      },
      set value(v) {
        gbShowFaceBboxesModel.value = v;
      },
    },
  },
  {
    key: "detections",
    label: "Object boxes",
    icon: "mdi-shape-outline",
    model: {
      get value() {
        return gbShowDetectionsModel.value;
      },
      set value(v) {
        gbShowDetectionsModel.value = v;
      },
    },
  },
  {
    key: "problem",
    label: "Problems",
    icon: "mdi-alert-outline",
    model: {
      get value() {
        return gbShowProblemIconModel.value;
      },
      set value(v) {
        gbShowProblemIconModel.value = v;
      },
    },
  },
  {
    key: "sets",
    label: "Sets",
    icon: "mdi-bookmark-outline",
    model: {
      get value() {
        return gbShowSetTabsModel.value;
      },
      set value(v) {
        gbShowSetTabsModel.value = v;
      },
    },
  },
]);

const gbExpandAllStacksDisabled = computed(() => {
  const total = Number(gridStore.totalStackCount || 0);
  const expanded = Number(gridStore.expandedStackCount || 0);
  return total <= 0 || expanded >= total;
});

const gbCollapseAllStacksDisabled = computed(
  () => Number(gridStore.expandedStackCount || 0) <= 0,
);
</script>

<style scoped>
.selection-bar-overlay {
  position: absolute !important;
  left: 0;
  top: 0;
  width: 100%;
  z-index: var(--z-sticky);
  /* Paint from the `toolbar` token (not `background`) so the toolbar strip can be
     tuned independently of the grid canvas. Set `toolbar` == `background` in the
     theme to keep them identical. */
  background: rgba(var(--v-theme-toolbar), 0.95);
  padding: 0 var(--space-3);
  margin: 0;
  height: var(--toolbar-height);
  /* 1px divider along the bottom. box-sizing:border-box keeps the bar at
     --toolbar-height (the border sits inside), so this doesn't grow the toolbar.
     POINT OF TRUTH for the shell band's box recipe: `.dq-toolbar`
     (DuplicateQueue.vue) copies `height`/`box-sizing`/zero vertical padding
     from here so the two bars never step (guardrail in Toolbar.test.js).
     A change to this recipe is a change to both bars. */
  border-bottom: 1px solid rgb(var(--v-theme-divider));
  box-sizing: border-box;
  display: flex;
  align-items: center;
  container-type: inline-size;
  /* Two names on one container: `selbar` for this bar's own ladder, and the
     shared `toolbar` name that UndoControl and the overflow write their
     scoped @container rules against - so the shared chrome degrades
     identically here and in the Duplicates bar (`dqbar toolbar`). */
  container-name: selbar toolbar;
}
.selection-bar-content {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  position: relative;
}
.selection-bar-left {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  /* Where this bar GIVES: in a narrow bar (a small window with the right rail
     open) the left group shrinks, so the app-wide tail on the right keeps its
     room. Sort's value is what gives, down to an ellipsis; the split button
     keeps room for its toggle and chevron. If the bar is narrower still, the
     group's end is clipped rather than painted under the search field. The
     clip margin keeps the focus glow of the last button. */
  flex-shrink: 1;
  min-width: 0;
  overflow: clip;
  overflow-clip-margin: var(--space-3);
}
/* The floor: the direction toggle plus the chevron (both glyph-wide). */
.selection-bar-left .bar-split-button {
  min-width: calc(2 * var(--control-h-bar));
}
.selection-bar-left .bar-split-menu {
  min-width: 0;
  overflow: hidden;
}
/* The right group takes the bar's spare room so the search field can grow
   into it (to its 560 px cap; past that the room sits before the field). The
   margin keeps the elastic left|right gap from closing to nothing. In a narrow
   bar the search field shrinks with the left group. The tail (TbGlobalActions)
   never shrinks: its buttons are fixed-width icons. */
.selection-bar-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-3);
  margin-left: var(--space-5);
  flex: 1 1 auto;
  min-width: 0;
}

/* ═══════════════════════════════════════════════════════════════════════════
   Grid Bar – Sort / Filter / View buttons and panels
   ═══════════════════════════════════════════════════════════════════════════ */

/* The `.bar-*` family itself now lives unscoped in App.css, next to the
   `.bar-btn--open` state that was already there. It is shared chrome: the model
   shelf's toolbar uses the same classes, and a scoped rule cannot cross a
   component boundary, so every `.bar-btn` outside this file rendered unstyled.
   Only the toolbar's own overrides stay here. */

/* ── Search: while the field has focus it widens over View, which steps
   aside, and the right group may give so it never overflows. Sort keeps its
   value, since the order the results come in is worth seeing while searching;
   only in a bar of 700px or less (the overflow ladder's first step) does it
   step aside too, so the open field is never squeezed below its rest width. The
   bar rises to the dropdown layer meanwhile, so the list it drops paints over
   the grid's floating chrome (the date pill, the selection pill). ──────── */
.selection-bar-overlay--searching {
  z-index: var(--z-dropdown);
}
.selection-bar-overlay--searching .tb-view {
  display: none;
}
/* While searching the left group keeps its width, as it did before the bar
   could give, so its split button needs no floor (its menu may be hidden). */
.selection-bar-overlay--searching .selection-bar-left {
  flex-shrink: 0;
}
.selection-bar-overlay--searching .selection-bar-left .bar-split-button {
  min-width: 0;
}
@container selbar (max-width: 700px) {
  .selection-bar-overlay--searching .bar-split-menu {
    display: none;
  }
}

/* ── Sort panel ───────────────────────────────────────────────────────────── */
.gb-sort-panel {
  /* Two tracks need enough room for the stack-only label plus its availability
     glyph without ellipsis. The viewport cap preserves the narrow layout. */
  width: 460px;
  max-width: 92vw;
}

/* The migration notice occupies the row the removed sort order used to hold, so
   it is a menu section rather than a floating card: the user is already looking
   here, which is the whole reason it works as a pointer. */
.gb-sort-migration-note {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-accent), 0.12);
  border: 1px solid rgba(var(--v-theme-accent), 0.35);
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: rgb(var(--v-theme-on-surface));
}

.gb-sort-migration-text {
  flex: 1;
  min-width: 0;
}

.gb-sort-search-note {
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-panel), 0.7);
}

/* Similarity character picker - a 2-up grid of avatar rows. */
.gb-sim-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-1) var(--space-4);
  max-height: 320px;
  overflow-y: auto;
  /* Never scroll sideways - long names ellipsize instead (see .gb-sim-name). */
  overflow-x: hidden;
}

.gb-sim-btn {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  /* Allow the grid item to shrink below its content so the name can ellipsize
     rather than forcing a horizontal scrollbar. */
  min-width: 0;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  color: rgb(var(--v-theme-on-panel));
  font-family: var(--font-ui);
  font-size: var(--text-sm);
  text-align: left;
  transition: background var(--dur-1) var(--ease-standard);
}

.gb-sim-btn:hover {
  background: var(--hover-wash);
}

/* A chosen option: the olive selection wash, words in the surface's ink. Hover
   layers the ink wash over it rather than replacing it. */
.gb-sim-btn--on {
  background: var(--active-wash);
  color: var(--active-text);
  font-weight: var(--weight-semibold);
}

.gb-sim-btn--on:hover {
  background:
    linear-gradient(var(--hover-wash), var(--hover-wash)), var(--active-wash);
}

.gb-sim-avatar {
  width: 24px;
  height: 24px;
  object-fit: cover;
  border-radius: 50%;
  flex-shrink: 0;
}

.gb-sim-avatar--placeholder {
  background: rgba(var(--v-theme-on-panel), 0.15);
}

.gb-sim-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ── View panel ───────────────────────────────────────────────────────────── */
.gb-view-panel {
  width: 264px;
  max-width: 92vw;
}

/* Stacked, not side by side: at --control-h a pair of AppButtons with icons
   needs ~270px of system font, wider than the panel's 238px section. */
.gb-stacks-actions {
  display: grid;
  gap: var(--space-3);
}

.gb-size-section {
  display: flex;
  flex-direction: column;
}

.gb-size-controls {
  display: flex;
  align-items: center;
  gap: var(--space-4);
}

.gb-columns-label {
  font-size: var(--text-sm);
  white-space: nowrap;
  flex-shrink: 0;
}

.gb-columns-slider {
  flex: 1;
  min-width: 0;
  margin-bottom: 0;
}

/* Current size name, right-aligned under the slider. */
.gb-size-value {
  align-self: flex-end;
  font-size: var(--text-sm);
  opacity: var(--opacity-text-secondary);
  white-space: nowrap;
}

@media (hover: none) and (pointer: coarse) {
  .selection-bar-overlay {
    height: 56px;
    padding: 0 var(--space-2);
  }

  .bar-btn {
    min-height: 46px;
  }

  .bar-btn--icon {
    width: 46px;
    height: 46px;
  }

  .bar-split-toggle,
  .bar-separator,
  :deep(.bar-btn-chevron) {
    display: none;
  }

  .bar-split-menu {
    border-left: none;
    border-radius: var(--radius-sm);
  }

  /* No toggle and no chevron here, so the floor is one glyph's width. */
  .selection-bar-left .bar-split-button {
    min-width: var(--control-h-bar);
  }
}

/* Stack time is conditional on the stacked lens. The small filter glyph makes
   that narrower availability visible without turning the row into warning
   copy; the native title gives mouse users the precise rule, while aria-label
   gives the same explanation to assistive technology. */
.gb-sort-filter-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  color: inherit;
}

/* ── Responsive: progressive label dropping via container queries ─────────── */
/* The sort button carries no icon (#2160), so its value is what it says and it
   keeps it; Filter and View fall back to their glyphs, named by aria-label. */
@container selbar (max-width: 960px) {
  .tb-label,
  .bar-btn-sort-secondary {
    display: none;
  }
}

/* At 420px or less (the shared toolbar's redo step) the bar cannot hold every
   control even as glyphs. The sort direction toggle steps aside, as it does on
   touch screens: the sort panel's header carries the same Ascending/Descending
   button. While searching the menu is the part that steps aside (above), so
   the toggle stays. */
@container selbar (max-width: 420px) {
  .selection-bar-overlay:not(.selection-bar-overlay--searching)
    .bar-split-toggle {
    display: none;
  }

  .selection-bar-overlay:not(.selection-bar-overlay--searching)
    .selection-bar-left
    .bar-split-button {
    min-width: var(--control-h-bar);
  }

  .bar-split-menu {
    border-radius: var(--radius-sm);
  }
}

/* Once the command groups no longer fit side by side, recompose them as two
   deliberate shell bands instead of squeezing, clipping, or hiding core
   actions. Fine-pointer narrow windows keep the 48px desktop band; coarse
   pointers get 56px rows so every target clears the touch floor. */
@media (max-width: 640px) {
  .selection-bar-overlay {
    height: 96px;
    padding-right: max(var(--space-2), env(safe-area-inset-right));
    padding-left: max(var(--space-2), env(safe-area-inset-left));
  }

  .selection-bar-content {
    height: 100%;
    flex-direction: column;
    align-items: stretch;
    justify-content: flex-start;
  }

  .selection-bar-left,
  .selection-bar-right {
    width: 100%;
    height: 50%;
    min-width: 0;
    flex-shrink: 0;
    box-sizing: border-box;
  }

  .selection-bar-left {
    overflow: hidden;
  }

  .selection-bar-right {
    justify-content: flex-end;
    margin-left: 0;
    border-top: 1px solid rgb(var(--v-theme-divider));
  }
}

@media (max-width: 640px) and (hover: none) and (pointer: coarse) {
  .selection-bar-overlay {
    height: 112px;
  }
}
</style>
