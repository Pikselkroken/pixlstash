<template>
  <div class="rs-board">
    <div class="rs-board-inner">
      <!-- The board's controls sit on the view's toolbar line, the app
           toolbar's order: freshness and scope on the left, then the filter,
           Anomalies and Sort on the right where search sits on the grid.
           Drawn in place when there is no toolbar (a component test). -->
      <Teleport :to="toolbarTarget" :disabled="!toolbarTarget" defer>
      <div class="rs-board-controls">
        <button
          class="rs-board-rebuild-persistent"
          :class="{
            'rs-board-rebuild-persistent--stale':
              store.healthStale && !store.healthBuilding,
          }"
          type="button"
          :disabled="store.healthBuilding"
          @click="store.rebuildHealth()"
        >
          <Tooltip :text="rebuildTitle" activator="parent" />
          <v-icon size="14" :class="{ 'mdi-spin': store.healthBuilding }">{{
            store.healthStale && !store.healthBuilding
              ? "mdi-clock-alert-outline"
              : "mdi-refresh"
          }}</v-icon>
          {{
            store.healthComputedAt
              ? `Updated ${relativeComputedAt}`
              : "Never built"
          }}
        </button>
        <span class="rs-board-controls-sep" aria-hidden="true"></span>
        <!-- Groups (the default) or Health, the app's boxed switch. Read-only sessions have no
             groups to show, so the board stays the health list for them. -->
        <div v-if="showViewSwitch" class="rs-board-view">
          <Segmented
            :options="BOARD_VIEWS"
            :model-value="boardView"
            aria-label="Tag board view"
            @update:model-value="tagGroups.setBoardView($event)"
          />
        </div>
        <span class="rs-board-controls-sep" aria-hidden="true"></span>
        <Tooltip v-if="!isGroups" text="Only count pictures in this project">
          <template #activator="{ props: tipProps }">
            <select
              class="rs-board-scope"
              :class="{ 'rs-board-scope--set': scope.projectId != null }"
              :value="scope.projectId ?? ''"
              v-bind="tipProps"
              @change="pickScope('projectId', $event)"
            >
              <option value="">Project: Any</option>
              <option v-for="p in store.projects" :key="p.id" :value="p.id">
                {{ p.name || `Project ${p.id}` }}
              </option>
            </select>
          </template>
        </Tooltip>
        <Tooltip v-if="!isGroups" text="Only count pictures in this set">
          <template #activator="{ props: tipProps }">
            <select
              class="rs-board-scope"
              :class="{ 'rs-board-scope--set': scope.setId != null }"
              :value="scope.setId ?? ''"
              v-bind="tipProps"
              @change="pickScope('setId', $event)"
            >
              <option value="">Set: Any</option>
              <!-- A native <option> can carry neither an icon nor a title, so the
                   lock state rides in the label text. Locked sets keep their natural
                   order - burying them makes them harder to find exactly when the
                   user is asking why one is unavailable. -->
              <option v-for="s in store.sets" :key="s.id" :value="s.id">
                {{ `${s.name || `Set ${s.id}`}${s.locked ? " (locked)" : ""}` }}
              </option>
            </select>
          </template>
        </Tooltip>
        <Tooltip v-if="!isGroups" text="Only count pictures of this character">
          <template #activator="{ props: tipProps }">
            <select
              class="rs-board-scope"
              :class="{ 'rs-board-scope--set': scope.characterId != null }"
              :value="scope.characterId ?? ''"
              v-bind="tipProps"
              @change="pickScope('characterId', $event)"
            >
              <option value="">Character: Any</option>
              <option value="UNASSIGNED">Unassigned</option>
              <option v-for="c in store.characters" :key="c.id" :value="c.id">
                {{ c.name || `Character ${c.id}` }}
              </option>
            </select>
          </template>
        </Tooltip>
        <Tooltip
          v-if="!isGroups && tagGroups.hasGroups"
          text="Only show tags in this group"
        >
          <template #activator="{ props: tipProps }">
            <select
              class="rs-board-scope"
              :class="{ 'rs-board-scope--set': groupScope != null }"
              :value="groupScope ?? ''"
              aria-label="Tag group"
              v-bind="tipProps"
              @change="pickGroup($event)"
            >
              <option value="">Group: Any</option>
              <option value="none">Ungrouped</option>
              <option v-for="g in tagGroups.groups" :key="g.id" :value="g.id">
                {{ g.name }}
              </option>
            </select>
          </template>
        </Tooltip>
        <span class="rs-board-controls-spacer"></span>
        <div class="rs-board-filter">
          <v-icon size="16" class="rs-board-filter-icon">mdi-magnify</v-icon>
          <input
            ref="filterRef"
            v-model="filter"
            class="rs-board-filter-input"
            type="text"
            placeholder="Filter tags… ( / )"
            @keydown.escape.stop.prevent="!isImeKey($event) && clearFilter()"
          />
        </div>
        <button
          v-if="!isGroups"
          class="rs-board-anomaly-toggle"
          :class="{ 'rs-board-anomaly-toggle--on': anomalyOnly }"
          type="button"
          :aria-pressed="anomalyOnly"
          @click="anomalyOnly = !anomalyOnly"
        >
          <Tooltip
            text="Only show smart-score penalised tags"
            activator="parent"
          />
          <v-icon size="16">mdi-alert-octagon-outline</v-icon>
          Anomalies
        </button>
        <Tooltip v-if="!isGroups" text="Sort the board">
          <template #activator="{ props: tipProps }">
            <select
              class="rs-board-sort"
              :value="sort.key"
              v-bind="tipProps"
              @change="pickSort($event.target.value, $event)"
            >
              <option v-for="o in SORT_OPTS" :key="o.key" :value="o.key">
                Sort: {{ o.label }}
              </option>
            </select>
          </template>
        </Tooltip>
      </div>
      </Teleport>

      <p v-if="!isGroups" class="rs-board-subtitle">{{ subtitle }}</p>

      <!-- Terminal state: the board is scoped to a LOCKED set. A locked set's
           pictures are read-only, so no tag on them can be reviewed - showing
           rows with a live "Start review" would be an offer we can't honour
           (the backend 423s it). Replace the whole body with the explanation
           instead; the controls above stay mounted so the user can scope back
           out. Follows ReviewSessionView.vue's `.rs-state` terminal-state
           pattern (centred column, display icon, headline, sub-line). Groups
           ignores the scope, so the explanation does not replace it. -->
      <div
        v-if="!isGroups && scopedSetLocked"
        ref="lockedRef"
        class="rs-board-locked"
        role="status"
        tabindex="-1"
      >
        <v-icon size="48" class="rs-board-locked-icon">mdi-lock-outline</v-icon>
        <h3 class="rs-board-locked-title">{{ LOCKED_SET_HEADLINE }}</h3>
        <p class="rs-board-locked-sub">{{ lockedSetTitle(scopedSetName) }}</p>
        <p class="rs-board-locked-hint">
          Pick another set - or “Set: Any” - to get the board back.
        </p>
      </div>

      <TagGroupsBoard
        v-else-if="isGroups"
        ref="groupsRef"
        :filter="filter"
        @start-review="emit('start-review', $event)"
      />

      <template v-else>
        <!-- Cache (re)build in progress, OR a board-scope refetch in flight: show
           the bar, keep any stale rows below (undimmed - this is a refresh, not
           an error state). Rebuild has real processed/total progress
           (determinate fill); a scope refetch does not, so it gets an
           indeterminate sliding fill instead (ProgressOverlay's technique). -->
        <div
          v-if="store.healthBuilding || store.healthLoading"
          class="rs-board-building"
        >
          <span class="rs-board-building-label">
            <v-icon size="16" class="mdi-spin">mdi-loading</v-icon>
            {{
              store.healthBuilding
                ? "Building tag health signals…"
                : "Updating for this scope…"
            }}
          </span>
          <span class="rs-board-building-bar">
            <span
              class="rs-board-building-fill"
              :class="{
                'rs-board-building-fill--indeterminate': !store.healthBuilding,
              }"
              :style="
                store.healthBuilding
                  ? { width: `${Math.round(store.healthProgress * 100)}%` }
                  : undefined
              "
            ></span>
          </span>
        </div>

        <div
          v-if="!store.healthBuilding && !sorted.length && !store.healthLoading"
          class="rs-board-empty"
        >
          <template v-if="store.healthRows.length">
            No tags match the current filters.
          </template>
          <template v-else-if="store.healthScoped">
            No tags on any picture in this scope.
          </template>
          <template v-else>
            No tag health data yet.
            <button
              class="rs-board-rebuild"
              type="button"
              @click="store.rebuildHealth()"
            >
              Build now
            </button>
          </template>
        </div>

        <div v-if="sorted.length" :id="TAIL_ID" class="rs-board-table">
          <div class="rs-board-row rs-board-row--head">
            <component
              :is="h.key ? 'button' : 'span'"
              v-for="h in headers"
              :key="h.label || h.icon"
              class="rs-board-hdr"
              :class="{
                'rs-board-hdr--center': h.center,
                'rs-board-hdr--active': h.key && sort.key === h.key,
              }"
              :type="h.key ? 'button' : undefined"
              :aria-label="h.icon ? h.tip : undefined"
              @click="h.key && toggleSort(h.key)"
            >
              <Tooltip
                :text="h.tip || ''"
                activator="parent"
                :describe="!h.icon"
              />
              <v-icon v-if="h.icon" size="16">{{ h.icon }}</v-icon>
              <template v-else>{{ h.label }}</template>
              <v-icon v-if="h.key" size="13" class="rs-board-hdr-arrow">
                {{
                  sort.key === h.key
                    ? sort.dir === "asc"
                      ? "mdi-arrow-up"
                      : "mdi-arrow-down"
                    : "mdi-unfold-more-horizontal"
                }}
              </v-icon>
            </component>
          </div>

          <div
            v-for="r in visibleRows"
            :key="r.tag"
            class="rs-board-row"
            :class="{ 'rs-board-row--nomodel': r.has_model === false }"
          >
            <span
              class="rs-board-tag"
              :class="{ 'rs-board-tag--anomaly': isAnomaly(r) }"
            >
              <span class="rs-board-tag-name" :title="r.tag">{{ r.tag }}</span>
              <Tooltip v-if="isAnomaly(r)" text="smart-score penalised">
                <template #activator="{ props: tipProps }">
                  <v-icon size="14" class="rs-board-tag-flag" v-bind="tipProps"
                    >mdi-alert-octagon-outline</v-icon
                  >
                </template>
              </Tooltip>
              <Tooltip
                v-if="r.has_model === false"
                text="This tag is not in the tagger's vocabulary; the board only sees neighbour-scan signals"
              >
                <template #activator="{ props: tipProps }">
                  <span class="rs-board-nomodel-chip" v-bind="tipProps"
                    >no model signal</span
                  >
                </template>
              </Tooltip>
            </span>
            <span class="rs-board-health">
              <span class="rs-board-health-track">
                <span
                  class="rs-board-health-fill"
                  :style="healthBarStyle(r)"
                ></span>
              </span>
              <span class="rs-board-health-num">{{ corrections(r) }}</span>
            </span>
            <Tooltip :text="estRawTitle(r.est_wrong, r.est_wrong_adj)">
              <template #activator="{ props: tipProps }">
                <span
                  class="rs-board-num"
                  :class="
                    numClass(estDisplay(r.est_wrong, r.est_wrong_adj), 'error')
                  "
                  v-bind="tipProps"
                  >{{ estDisplay(r.est_wrong, r.est_wrong_adj) }}</span
                >
              </template>
            </Tooltip>
            <Tooltip :text="estRawTitle(r.est_missing, r.est_missing_adj)">
              <template #activator="{ props: tipProps }">
                <span
                  class="rs-board-num"
                  :class="
                    numClass(
                      estDisplay(r.est_missing, r.est_missing_adj),
                      'primary',
                    )
                  "
                  v-bind="tipProps"
                  >{{ estDisplay(r.est_missing, r.est_missing_adj) }}</span
                >
              </template>
            </Tooltip>
            <span
              class="rs-board-num"
              :class="numClass(r.mismatch, 'tertiary')"
              >{{ r.mismatch ?? 0 }}</span
            >
            <!-- The share of predictions the tagger is unsure about. A link when
                 a review of those pictures can be started from here: the tag
                 has a model signal, something is unsure, and no review of the
                 tag is open (one open review per tag). -->
            <button
              v-if="canReviewUnsure(r)"
              class="rs-board-num rs-board-num--link"
              type="button"
              :aria-label="`${unsureLabel(r)} unsure, review those pictures for ${r.tag}`"
              @click="emit('start-review', r.tag, 'model')"
            >
              <Tooltip
                text="Review the pictures the tagger is least sure about"
                activator="parent"
                :describe="false"
              />
              {{ unsureLabel(r) }}
            </button>
            <span v-else class="rs-board-num rs-board-num--zero">{{
              unsureLabel(r)
            }}</span>
            <span class="rs-board-num rs-board-num--muted">{{
              lastLabel(r)
            }}</span>
            <span class="rs-board-why" :title="whyText(r)">{{
              whyText(r)
            }}</span>
            <!-- The blocked reason rides on this WRAPPER, not on the button:
                 a `disabled` button dispatches no pointer events in Chromium,
                 so a tip on it would never open. The wrapper is not disabled,
                 so hovering the control still explains it. -->
            <Tooltip :text="startBlockedReason(r) || ''">
              <template #activator="{ props: tipProps }">
                <span class="rs-board-action" v-bind="tipProps">
                  <button
                    v-if="openSessionFor(r.tag)"
                    class="rs-board-btn rs-board-btn--open"
                    type="button"
                    @click="store.openSession(openSessionFor(r.tag).id)"
                  >
                    Open <v-icon size="14">mdi-arrow-right</v-icon>
                  </button>
                  <!-- Disabled ONLY when this row's review is provably empty AND
                   the board scope is the review's scope - see
                   startBlockedReason(). The reason names the cause and the
                   remedy, so the tooltip is the whole explanation. -->
                  <button
                    v-else
                    class="rs-board-btn"
                    :class="{ 'rs-board-btn--blocked': startBlockedReason(r) }"
                    type="button"
                    :disabled="!!startBlockedReason(r)"
                    @click="emit('start-review', r.tag)"
                  >
                    Start review
                  </button>
                </span>
              </template>
            </Tooltip>
          </div>
        </div>

        <!-- Zero-Priority tail disclosure. The rows are never dropped, only
             collapsed; the count is the real number of hidden rows. -->
        <button
          v-if="hiddenCount > 0"
          class="rs-board-more"
          type="button"
          :aria-expanded="tailExpanded"
          :aria-controls="TAIL_ID"
          @click="tailExpanded = !tailExpanded"
        >
          <Tooltip :text="TAIL_TOGGLE_TITLE" activator="parent" />
          <v-icon size="14">{{
            tailExpanded ? "mdi-chevron-up" : "mdi-chevron-down"
          }}</v-icon>
          {{ tailToggleLabel }}
        </button>

        <p v-if="sorted.length" class="rs-board-legend">
          “Priority” = a fast ranking estimate (est. wrong + est. missing +
          mismatches) for sorting tags - not the number of cards a review
          session will contain, which comes from a separate, slower scan (bar
          colour:
          <span class="rs-legend-error">red</span> = worst tags,
          <span class="rs-legend-warning">amber</span> = notable,
          <span class="rs-legend-tertiary">teal</span> = minor) · “Est. wrong” =
          tagged pictures the model is ≤10% sure about · “Est. missing” =
          untagged pictures it is ≥90% sure about - both discounted by the tag’s
          measured reliability, so the estimate reflects likely genuine fixes,
          not raw model flags (hover for the raw count) · “Mismatch” =
          near-identical shots with different labels · “Last review” = when a
          review for the tag was last archived.
        </p>
      </template>
    </div>
  </div>
</template>

<script setup>
// The tag health board: the answer to "what should I review?". Design locked
// per the 2026-07-15 decisions: compact density, icon anomaly marker, heat
// health bar, "Why it ranks here" shown, wide table. Tags outside the tagger
// vocabulary keep an ENABLED "Start review" (kNN review still works) plus a
// "no model signal" chip.
import { computed, nextTick, onMounted, ref, watch } from "vue";
import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore";
import { useTagGroupsStore } from "../../stores/useTagGroupsStore";
import { isReadOnly } from "../../utils/apiClient";
// Same words as NewReviewDialog's locked set option/trigger tooltip - one
// source so the two surfaces can't drift apart.
import { LOCKED_SET_HEADLINE, lockedSetTitle } from "./lockedSetCopy";
import Segmented from "../widgets/Segmented.vue";
import Tooltip from "../widgets/Tooltip.vue";
import TagGroupsBoard from "./TagGroupsBoard.vue";
// relativeDate already solves the "naive ISO string = UTC" quirk backend
// timestamps carry (computed_at is the same shape as the snapshot timestamps
// this helper was written for) - reuse it rather than re-deriving the same
// fix here.
import { relativeDate } from "../../utils/snapshots";
// Pure ranking/explanation logic, split out for direct-import unit testing -
// see tagHealthBoardLogic.js's module doc for why.
import {
  corrections,
  whyText,
  rawCorrections,
  estDisplay,
  estRawTitle,
  zeroYieldReason,
  zeroTailStart,
} from "./tagHealthBoardLogic";
import { isImeKey } from "../../utils/keyboard";

defineProps({
  // Where the controls draw: the view's toolbar line. Null draws them in place.
  toolbarTarget: { type: String, default: null },
});
const emit = defineEmits(["start-review"]);
const store = useReviewSessionsStore();
const tagGroups = useTagGroupsStore();

const anomalyOnly = ref(false);
const filter = ref("");
const filterRef = ref(null);
const sort = ref({ key: "score", dir: "desc" });

// --- Health | Groups -------------------------------------------------------
// The switch is this machine's choice (tagGroups.boardView). A read-only
// session cannot read the groups, so it has no switch and stays on Health.
const BOARD_VIEWS = [
  { id: "groups", label: "Groups" },
  { id: "health", label: "Health" },
];
const showViewSwitch = computed(() => !isReadOnly.value);
const boardView = computed(() =>
  isReadOnly.value ? "health" : tagGroups.boardView,
);
const isGroups = computed(() => boardView.value === "groups");

// Health's "Group: Any" scope: null (any), "none" (Ungrouped) or a group id.
// It narrows the rows client-side, so it needs no server round trip.
const groupScope = ref(null);

function pickGroup(event) {
  const raw = event.target.value;
  groupScope.value = raw === "" ? null : raw === "none" ? "none" : Number(raw);
  event.target.blur();
}

// A chosen group that leaves the map (another library, a reload without it)
// would narrow the board to nothing with no word why: it falls back to Any.
// Ungrouped stays meaningful while any group exists, and goes with the last.
watch(
  () => tagGroups.groups,
  (groups) => {
    const scope = groupScope.value;
    if (scope == null) return;
    const gone =
      scope === "none" ? !groups.length : !groups.some((g) => g.id === scope);
    if (gone) groupScope.value = null;
  },
);

function inGroupScope(tag) {
  if (groupScope.value == null) return true;
  const group = tagGroups.groupFor(tag);
  return groupScope.value === "none" ? !group : group?.id === groupScope.value;
}

onMounted(() => {
  tagGroups.fetch();
});
// The map holds the groups of the tags on this board, so a rebuild that put new
// tags here is a new map.
watch(
  () => store.healthBuilding,
  (building, was) => {
    if (was && !building) void tagGroups.fetch({ force: true });
  },
);

const groupsRef = ref(null);

// The overlay's Escape: the Groups view clears its selection first. Returns
// whether it did, so the overlay knows the key was spent.
function handleEscape() {
  return groupsRef.value?.escape() ?? false;
}

// --- Persistent rebuild control (Spec B) ------------------------------------

const relativeComputedAt = computed(() => relativeDate(store.healthComputedAt));
const rebuildTitle = computed(() => {
  if (store.healthBuilding) return "Rebuilding…";
  if (store.healthStale)
    return "Tag health hasn't been recomputed since new activity - rebuild now, or it'll catch up automatically shortly.";
  return "Recompute tag health signals from the current data";
});

// The overlay routes the `/` shortcut here.
function focusFilter() {
  filterRef.value?.focus();
}
defineExpose({ focusFilter, handleEscape });

function clearFilter() {
  filter.value = "";
  filterRef.value?.blur();
}

const SORT_OPTS = [
  { label: "Suggested (health)", key: "score", dir: "desc" },
  { label: "Tag name (A–Z)", key: "tag", dir: "asc" },
  { label: "Most wrong", key: "wrong", dir: "desc" },
  { label: "Most missing", key: "missing", dir: "desc" },
  { label: "Most conflicts", key: "dups", dir: "desc" },
  { label: "Most unsure", key: "unsure", dir: "desc" },
  { label: "Recently reviewed", key: "last", dir: "asc" },
];

const SUBTITLE = {
  score:
    "Sorted by how worth reviewing each tag looks - a fast estimate, not a review-session size.",
  tag: "Sorted alphabetically by tag name.",
  wrong: "Sorted by how many pictures probably have this tag by mistake.",
  missing: "Sorted by how many pictures are probably missing this tag.",
  dups: "Sorted by how many near-identical shots disagree on this tag.",
  unsure: "Sorted by how much of the tagger’s output for each tag is a coin toss.",
  last: "Sorted by when each tag was last reviewed - longest ago first.",
};

const subtitle = computed(() => SUBTITLE[sort.value.key] || SUBTITLE.score);

const headers = [
  { label: "Tag", key: "tag" },
  {
    label: "Priority",
    key: "score",
    tip: "A fast ranking estimate (est. wrong + est. missing + mismatches), used to sort tags by how worth reviewing they look. Not a forecast of how many cards a review session will contain - Start review runs a separate, slower scan (nearest-neighbour comparison) that usually finds a smaller, different set of pictures.",
  },
  {
    label: "Est. wrong",
    key: "wrong",
    center: true,
    tip: "Images that carry this tag but the model thinks shouldn’t",
  },
  {
    label: "Est. missing",
    key: "missing",
    center: true,
    tip: "Images the model thinks should carry this tag but don’t",
  },
  {
    label: "Mismatch",
    key: "dups",
    center: true,
    tip: "Near-identical images (duplicates or burst shots) that disagree on this tag - one has it, the other doesn’t",
  },
  {
    label: "Unsure",
    key: "unsure",
    center: true,
    tip: "Share of this tag’s predictions where the tagger is between 35% and 65% confident. Click a figure to review the pictures closest to the tag’s threshold.",
  },
  {
    icon: "mdi-clock-outline",
    key: "last",
    center: true,
    tip: "Last reviewed",
  },
  { label: "Why it ranks here" },
  { label: "" },
];

function isAnomaly(r) {
  return store.isAnomalyTag(r.tag);
}

// `boundary_pct` is a 0-1 share. A non-zero share that rounds to 0 reads
// "<1%" so a link is never labelled "0%".
function unsureLabel(r) {
  const share = r.boundary_pct ?? 0;
  if (share <= 0) return "0%";
  const pct = Math.round(share * 100);
  return pct < 1 ? "<1%" : `${pct}%`;
}

function canReviewUnsure(r) {
  return (
    !isReadOnly.value &&
    r.has_model !== false &&
    (r.boundary_pct ?? 0) > 0 &&
    !openSessionFor(r.tag)
  );
}

// `last_reviewed_at` is not in the /tag_health contract yet - treat a missing
// value as "never" (sorts oldest).
function lastValue(r) {
  const t = r.last_reviewed_at ? new Date(r.last_reviewed_at).getTime() : NaN;
  return Number.isNaN(t) ? 0 : t;
}

function lastLabel(r) {
  if (!r.last_reviewed_at) return "never";
  const d = new Date(r.last_reviewed_at);
  if (Number.isNaN(d.getTime())) return "never";
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return "today";
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function keyval(r, key) {
  switch (key) {
    case "tag":
      return r.tag;
    case "score":
      return corrections(r);
    // Sort on the displayed (precision-adjusted) estimate so the "Most
    // wrong"/"Most missing" orderings match the numbers on screen.
    case "wrong":
      return estDisplay(r.est_wrong, r.est_wrong_adj);
    case "missing":
      return estDisplay(r.est_missing, r.est_missing_adj);
    case "dups":
      return r.mismatch ?? 0;
    case "unsure":
      return r.boundary_pct ?? 0;
    case "last":
      return lastValue(r);
    default:
      return 0;
  }
}

const filteredRows = computed(() => {
  const needle = filter.value.trim().toLowerCase();
  return store.healthRows
    .filter((r) => !anomalyOnly.value || isAnomaly(r))
    .filter((r) => inGroupScope(r.tag))
    .filter((r) => !needle || r.tag.toLowerCase().includes(needle));
});

const sorted = computed(() => {
  const dir = sort.value.dir === "asc" ? 1 : -1;
  const key = sort.value.key;
  const base = filteredRows.value;

  // The default "Suggested (health)" sort (key === "score") ranks by the
  // plain Priority score, with a raw-disagreement tie-break.
  //
  // Two tags routinely round to the same corrections() value in a
  // lightly-reviewed vault, so a tag-name fallback here would decide the
  // PRIMARY ranking, not just a rare genuine tie - that's the bug this
  // tie-break closes. rawCorrections() (the un-rounded, un-discounted
  // est_wrong + est_missing + mismatch) breaks the tie with the same
  // underlying signal at full precision before falling back to tag name for
  // a genuine, full tie.
  if (key === "score") {
    return base.slice().sort((a, b) => {
      const av = corrections(a);
      const bv = corrections(b);
      if (av !== bv) return (av - bv) * dir;
      const ar = rawCorrections(a);
      const br = rawCorrections(b);
      if (ar !== br) return (ar - br) * dir;
      return a.tag.localeCompare(b.tag);
    });
  }

  return base.slice().sort((a, b) => {
    const av = keyval(a, key);
    const bv = keyval(b, key);
    if (typeof av === "string")
      return av.localeCompare(bv) * dir || a.tag.localeCompare(b.tag);
    if (av === bv) return a.tag.localeCompare(b.tag);
    return (av - bv) * dir;
  });
});

function defaultDir(key) {
  return key === "tag" || key === "last" ? "asc" : "desc";
}

function toggleSort(key) {
  sort.value =
    sort.value.key === key
      ? { key, dir: sort.value.dir === "asc" ? "desc" : "asc" }
      : { key, dir: defaultDir(key) };
}

// The dropdown always applies the option's canonical direction; blur so the
// native <select> doesn't swallow later keystrokes (same fix as the old
// overlay's scope selects).
function pickSort(key, event) {
  const opt = SORT_OPTS.find((o) => o.key === key);
  if (opt) sort.value = { key: opt.key, dir: opt.dir };
  event?.target?.blur();
}

// Board scope (project/set/character): server-side - every signal column is
// recomputed for the chosen pictures, and out-of-scope-only tags drop off.
const scope = computed(() => store.healthScope);

// The set the board is currently scoped to (if any), and whether it is locked.
// `store.sets` carries `locked` straight from /picture_sets, the same source
// NewReviewDialog's listbox reads. An unknown id (sets not fetched yet) reads
// as "not locked" - the board then behaves exactly as it did before, and
// creation is still refused by the backend's 423.
const scopedSet = computed(() =>
  scope.value.setId == null
    ? null
    : (store.sets.find((s) => s.id === scope.value.setId) ?? null),
);
const scopedSetLocked = computed(() => !!scopedSet.value?.locked);
const scopedSetName = computed(
  () => scopedSet.value?.name || `Set ${scope.value.setId}`,
);

// The rows (and any focused "Start review"/sort button inside them) are removed
// the moment the scope becomes locked, which would otherwise strand focus on
// <body>. Move it to the explanation panel: it is the thing that replaced them,
// it is announced (role="status"), and Shift+Tab from it lands back on the Set
// filter the user just used.
const lockedRef = ref(null);
watch(scopedSetLocked, (locked) => {
  if (locked) nextTick(() => lockedRef.value?.focus());
});

function pickScope(dim, event) {
  const raw = event.target.value;
  let value = raw === "" ? null : raw;
  // Project/set ids are numeric; character stays a string ("UNASSIGNED" or id).
  if (value !== null && dim !== "characterId") value = Number(value);
  store.setHealthScope({ ...scope.value, [dim]: value });
  event.target.blur();
}

// Heat-coloured "Needs review" bar. The absolute count is printed beside the
// bar; the bar length is scaled absolutely (a fixed "50 corrections = full
// bar" scale), not normalised to the worst tag, so two vaults read alike.
const ABS_FULL_BAR = 50;

function healthBarStyle(r) {
  const score = corrections(r);
  const pct = Math.min(100, Math.round((score / ABS_FULL_BAR) * 100));
  const heat =
    pct > 55
      ? "rgb(var(--v-theme-dark-surface-error))"
      : pct > 25
        ? "rgb(var(--v-theme-warning))"
        : "rgb(var(--v-theme-tertiary))";
  return { width: `${pct}%`, background: heat };
}

function numClass(v, tone) {
  return (v ?? 0) > 0 ? `rs-board-num--${tone}` : "rs-board-num--zero";
}

// whyText() lives in tagHealthBoardLogic.js (imported above) so it's
// unit-testable by direct import.

function openSessionFor(tag) {
  return store.sessions.find((s) => s.tag === tag) ?? null;
}

// --- Provably-empty "Start review" gate --------------------------------------

// The gate is sound because the row's signals describe the review the button
// creates: ReviewSessionsOverlay.vue's `openNewReview(tag)` always prefills a
// row-started review with the board's scope (unscoped board → whole library),
// never the app selection. Unscoped rows come from the cached board, so a stale
// cache (tags confirmed since it was built) does not gate: its zeros may be old.
//
// Keyed by tag so the template resolves each row's reason with one lookup
// instead of recomputing it for :disabled, :title, and :class separately.
const blockedStarts = computed(() => {
  const blocked = new Map();
  if (store.healthStale) return blocked;
  for (const r of store.healthRows) {
    const reason = zeroYieldReason(r);
    if (reason) blocked.set(r.tag, reason);
  }
  return blocked;
});

function startBlockedReason(r) {
  // A row with an open session renders "Open", not "Start review" - that
  // session already exists and its cards are already there, so the
  // would-be-empty reason does not apply to it (and must not end up on the
  // wrapper's tooltip).
  if (openSessionFor(r.tag)) return null;
  return blockedStarts.value.get(r.tag) ?? null;
}

// --- Zero-Priority tail disclosure -------------------------------------------

// The board renders EVERY tag (no threshold, no filter - a Priority-0 tag
// routinely still has reviewable work, see zeroTailStart's note), which makes
// a mature vault a very long list. The Priority-0 rows collapse behind a
// disclosure instead, defaulting closed.
//
// Only the default Priority-descending ordering actually groups those rows into
// a contiguous tail. Under any other sort they are interleaved with scored
// rows, and hiding them would be a filter dressed up as a disclosure - so the
// control only appears when the ordering guarantees a genuine tail. Everything
// below derives from `sorted`, so re-sorting can never strand the disclosure in
// a state that disagrees with what is on screen.
const TAIL_ID = "rs-board-table";
const tailExpanded = ref(false);

const tailStart = computed(() => {
  if (sort.value.key !== "score" || sort.value.dir !== "desc")
    return sorted.value.length;
  const start = zeroTailStart(sorted.value, corrections);
  // Every row is Priority 0 (a fresh or fully-reviewed vault): collapsing them
  // all would leave a header row over an empty table, which reads as "no tags"
  // - strictly worse than the density it would save. Keep them visible.
  return start === 0 ? sorted.value.length : start;
});

const hiddenCount = computed(() => sorted.value.length - tailStart.value);

const visibleRows = computed(() =>
  tailExpanded.value ? sorted.value : sorted.value.slice(0, tailStart.value),
);

const tailToggleLabel = computed(() => {
  const n = hiddenCount.value;
  const tags = `${n} tag${n === 1 ? "" : "s"}`;
  return tailExpanded.value
    ? `Hide ${tags} with nothing flagged`
    : `Show ${tags} with nothing flagged`;
});

const TAIL_TOGGLE_TITLE =
  "These tags scored 0 on the fast Priority estimate - nothing flagged. A review can still find work on them: it runs a separate nearest-neighbour scan that looks at different evidence.";
</script>

<style scoped>
.rs-board {
  flex: 1;
  min-width: 0;
  overflow-y: auto;
  padding: 20px var(--space-6);
}
.rs-board-inner {
  /* Fills the frame (sidebar excluded - that's `.rs-board`'s sibling), with
     the surrounding margin coming from `.rs-board`'s own padding. */
  width: 100%;
}
.rs-board-subtitle {
  margin: 0 0 var(--space-4);
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), 0.6);
}
/* Always rendered (row count 0, 1, or many) - the escape hatch stays visible
   even after the board has been built once, unlike the empty-state's
   one-time-only .rs-board-rebuild button below. Quieter, ambient copy since
   it's on screen at all times. */
.rs-board-rebuild-persistent {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h-sm);
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  border: 1px solid transparent;
  background: transparent;
  color: rgba(var(--v-theme-on-dark-surface), 0.6);
  font-size: var(--text-2xs);
  white-space: nowrap;
}
.rs-board-rebuild-persistent:hover:not(:disabled) {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}
.rs-board-rebuild-persistent:disabled {
  cursor: default;
  opacity: 0.7;
}
/* stale = new activity landed since the cache's computed_at - same icon as
   the review-session staleness chip (mdi-clock-alert-outline) for visual
   consistency across the two features. */
.rs-board-rebuild-persistent--stale {
  border-color: color-mix(
    in srgb,
    rgb(var(--v-theme-dark-surface-warning)) 55%,
    transparent
  );
  background: color-mix(in srgb, rgb(var(--v-theme-warning)) 12%, transparent);
  color: rgb(var(--v-theme-dark-surface-warning));
}

.rs-board-controls {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: var(--space-2);
}
.rs-board-controls-sep {
  flex-shrink: 0;
  width: 1px;
  height: 20px;
  margin: 0 var(--space-2);
  background: rgba(var(--v-theme-on-dark-surface), 0.14);
}
.rs-board-controls-spacer {
  flex: 1;
}
/* The Health | Groups switch sits on the dark toolbar: the theme's ink is
   remapped onto the dark surface's, as PaintOptionsBar does, so the Segmented
   track and its labels read here. */
.rs-board-view {
  --v-theme-on-surface: var(--v-theme-on-dark-surface);
  --hover-wash: rgba(var(--v-theme-on-dark-surface), 0.16);
  --track-trough: rgba(var(--v-theme-scrim), 0.34);
  --track-ring: rgba(var(--v-theme-on-dark-surface), 0.4);
  display: inline-flex;
  flex-shrink: 0;
}
.rs-board-filter {
  position: relative;
  display: inline-flex;
  align-items: center;
  /* The one control on the toolbar line that gives way on a narrow window. */
  flex: 0 1 130px;
  min-width: 80px;
}
.rs-board-filter-icon {
  position: absolute;
  left: 8px;
  color: rgba(var(--v-theme-on-dark-surface), 0.55);
  pointer-events: none;
}
.rs-board-filter-input {
  height: var(--control-h);
  width: 100%;
  padding: 0 var(--space-2) 0 28px;
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-2xs);
}
.rs-board-filter-input::placeholder {
  color: rgba(var(--v-theme-on-dark-surface), 0.45);
}
.rs-board-anomaly-toggle {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
  padding: 0 11px;
  border-radius: var(--radius-sm);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
}
.rs-board-anomaly-toggle--on {
  border-color: rgb(var(--v-theme-dark-surface-error));
  background: color-mix(in srgb, rgb(var(--v-theme-dark-surface-error)) 15%, transparent);
  color: rgb(var(--v-theme-dark-surface-error));
}
.rs-board-sort,
.rs-board-scope {
  height: var(--control-h);
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  cursor: pointer;
  color-scheme: dark;
}
.rs-board-sort option,
.rs-board-scope option {
  background-color: rgb(var(--v-theme-dark-surface));
  color: rgb(var(--v-theme-on-dark-surface));
}
/* A scope dimension that is actively narrowing the board reads as "on": the
   olive marks it on the edge, the chosen value stays ink. */
.rs-board-scope--set {
  border-color: rgb(var(--v-theme-dark-surface-primary));
}
.rs-board-sort {
  max-width: 130px;
  text-overflow: ellipsis;
}
.rs-board-scope {
  max-width: 110px;
  text-overflow: ellipsis;
  font-weight: var(--weight-regular);
}

.rs-board-building {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-3);
  margin-bottom: var(--space-3);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.14);
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-on-dark-surface), 0.05);
}
.rs-board-building-label {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  white-space: nowrap;
}
.rs-board-building-bar {
  flex: 1;
  height: 6px;
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-dark-surface), 0.18);
  overflow: hidden;
}
.rs-board-building-fill {
  display: block;
  height: 100%;
  background: rgb(var(--v-theme-accent));
  transition: width 0.4s;
}
/* A board-scope refetch has no processed/total to report, so it gets an
   indeterminate sliding fill instead of the rebuild bar's determinate width -
   same technique as ProgressOverlay.vue's `.progress-overlay__fill--indeterminate`. */
.rs-board-building-fill--indeterminate {
  width: 38% !important;
  animation: rs-board-building-indeterminate 1.2s ease-in-out infinite;
  transition: none;
}
@keyframes rs-board-building-indeterminate {
  0% {
    transform: translateX(-120%);
  }
  50% {
    transform: translateX(90%);
  }
  100% {
    transform: translateX(220%);
  }
}

/* Locked-scope terminal state. Mirrors ReviewSessionView.vue's `.rs-state`
   (centred column, display-size icon, headline, sub-line) - this board sits on
   the overlay's `.rs-shell`, which is dark-surface/on-dark-surface, so it uses
   the same token pair as the rest of this file. */
.rs-board-locked {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: var(--space-4);
  padding: var(--space-9) var(--space-5);
  color: rgba(var(--v-theme-on-dark-surface), 0.85);
}
.rs-board-locked:focus {
  /* Focused programmatically, purely to carry focus across the rows' removal.
     It is not a control, so it takes no focus ring. */
  outline: none;
}
/* The disabled/unavailable treatment, identical to
   `.rs-listbox-option--locked` in NewReviewDialog - this is a blocked scope,
   not an informational note. */
.rs-board-locked-icon {
  color: rgba(var(--v-theme-on-dark-surface), 0.38);
}
.rs-board-locked-title {
  font-size: var(--text-lg);
  font-weight: var(--weight-semibold);
}
.rs-board-locked-sub {
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-dark-surface), 0.65);
  max-width: 420px;
}
.rs-board-locked-hint {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), 0.5);
}

.rs-board-empty {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-4);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
}
.rs-board-rebuild {
  height: 28px;
  padding: 0 11px;
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
}

.rs-board-table {
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.14);
  border-radius: var(--radius-md);
  /* Scrolls sideways rather than squeezing Why to nothing when the Reviews
     inspector takes its 288px beside a narrow window. */
  overflow-x: auto;
  overflow-y: hidden;
  background: rgba(var(--v-theme-on-dark-surface), 0.03);
}
.rs-board-row {
  min-width: min-content;
  display: grid;
  /* Compact density (locked): tag · needs-review · wrong · missing · mismatch ·
     unsure · last · why · action (Verified column cut - see Spec E) */
  grid-template-columns:
    172px 116px 98px 106px 84px 72px 56px minmax(160px, 1fr)
    116px;
  gap: 10px;
  padding: 7px 14px;
  border-bottom: 1px solid rgba(var(--v-theme-on-dark-surface), 0.08);
  align-items: center;
}
.rs-board-row--head {
  padding: 9px 14px;
  border-bottom: 1px solid rgba(var(--v-theme-on-dark-surface), 0.14);
  background: rgba(var(--v-theme-on-dark-surface), 0.06);
}
/* Tags outside the tagger vocabulary: mute the SIGNAL cells but keep the
   action fully interactive (a kNN review still works for them). */
.rs-board-row--nomodel .rs-board-tag,
.rs-board-row--nomodel .rs-board-health,
.rs-board-row--nomodel .rs-board-num,
.rs-board-row--nomodel .rs-board-why {
  opacity: 0.55;
}

.rs-board-hdr {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  padding: 0;
  border: none;
  background: none;
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: rgba(var(--v-theme-on-dark-surface), 0.6);
  white-space: nowrap;
  text-align: left;
}
button.rs-board-hdr {
  cursor: pointer;
}
.rs-board-hdr--center {
  justify-content: center;
}
/* The sorted column: olive on the arrow (the mark), the words in ink. */
.rs-board-hdr--active {
  color: rgb(var(--v-theme-on-dark-surface));
}
.rs-board-hdr-arrow {
  opacity: 0.45;
}
.rs-board-hdr--active .rs-board-hdr-arrow {
  opacity: 1;
  color: rgb(var(--v-theme-dark-surface-primary));
}

.rs-board-tag {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
  min-width: 0;
}
.rs-board-tag--anomaly {
  color: rgb(var(--v-theme-dark-surface-error));
}
.rs-board-tag-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  /* Flex items default to min-width: auto (their content's natural width),
     which blocks shrinking and defeats the ellipsis above - without this,
     a long tag name pushes past the column and crowds out sibling badges
     like the "no model signal" chip instead of truncating. */
  min-width: 0;
}
.rs-board-tag-flag {
  flex-shrink: 0;
}
.rs-board-nomodel-chip {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: var(--radius-pill);
  font-size: 10px;
  line-height: 1.4;
  white-space: nowrap;
  font-weight: var(--weight-semibold);
  letter-spacing: 0.03em;
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.25);
}

.rs-board-health {
  display: flex;
  align-items: center;
  gap: 7px;
}
.rs-board-health-track {
  display: inline-block;
  width: 56px;
  height: 6px;
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-dark-surface), 0.18);
  overflow: hidden;
}
.rs-board-health-fill {
  display: block;
  height: 100%;
}
.rs-board-health-num {
  font-size: var(--text-xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-dark-surface), 0.75);
}

.rs-board-num {
  font-size: var(--text-sm);
  text-align: center;
  font-variant-numeric: tabular-nums;
  font-weight: var(--weight-semibold);
}
.rs-board-num--zero,
.rs-board-num--muted {
  color: rgba(var(--v-theme-on-dark-surface), 0.55);
  font-weight: var(--weight-regular);
}
/* A figure that opens something: the number, underlined, on the row's own
   hover wash. */
.rs-board-num--link {
  justify-self: center;
  padding: 0 var(--space-2);
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgb(var(--v-theme-on-dark-surface));
  min-height: var(--control-h-sm);
  text-decoration: underline;
  cursor: pointer;
}
.rs-board-num--link:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}
.rs-board-num--error {
  color: rgb(var(--v-theme-dark-surface-error));
}
.rs-board-num--primary {
  color: rgb(var(--v-theme-primary));
}
.rs-board-num--tertiary {
  color: rgb(var(--v-theme-tertiary));
}

.rs-board-why {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), 0.6);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rs-board-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 11px;
  border-radius: var(--radius-sm);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  white-space: nowrap;
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
}
.rs-board-btn:hover:not(:disabled) {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}
/* Blocked "Start review": the SAME treatment as `.rs-listbox-option--locked` in
   NewReviewDialog (38% on-dark-surface + not-allowed) - this board sits on the
   overlay's `.rs-shell`, which is the dark-surface/on-dark-surface pair, so the
   idiom transfers verbatim. It is a blocked action, not an informational note,
   and 38% is the system's disabled step (visual-language.md §11). */
.rs-board-btn--blocked {
  color: rgba(var(--v-theme-on-dark-surface), 0.38);
  cursor: not-allowed;
}
.rs-board-btn--open {
  border-color: color-mix(in srgb, rgb(var(--v-theme-accent)) 60%, transparent);
  background: color-mix(in srgb, rgb(var(--v-theme-accent)) 16%, transparent);
  color: rgb(var(--v-theme-accent));
}

/* Zero-Priority tail disclosure. Quiet, full-width and directly under the
   table so it reads as the continuation of the list rather than a new
   control - it is an extension of the rows above, not an action on them. */
.rs-board-more {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  width: 100%;
  height: 28px;
  margin-top: var(--space-3);
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.14);
  background: rgba(var(--v-theme-on-dark-surface), 0.05);
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  cursor: pointer;
}
.rs-board-more:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
  color: rgb(var(--v-theme-on-dark-surface));
}

.rs-board-legend {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), 0.55);
  margin-top: 10px;
  line-height: 1.5;
}
.rs-legend-error {
  color: rgb(var(--v-theme-dark-surface-error));
}
.rs-legend-warning {
  color: rgb(var(--v-theme-dark-surface-warning));
}
.rs-legend-tertiary {
  color: rgb(var(--v-theme-tertiary));
}
</style>
