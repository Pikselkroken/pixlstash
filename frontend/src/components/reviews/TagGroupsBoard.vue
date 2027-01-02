<template>
  <div class="tgb" data-testid="tag-groups-board">
    <p class="tgb-caption">
      Drag a group to reorder; that order is the rail’s.
      <span class="tgb-scope-note"
        >Groups covers the whole library: the Project and Character scope does
        not apply here.</span
      >
    </p>

    <div class="tgb-body">
      <!-- Left: All, Ungrouped (the backlog), then the groups in rail order. -->
      <div class="tgb-groups" role="group" aria-label="Tag groups">
        <button
          type="button"
          class="tgb-row"
          :class="{ 'tgb-row--on': current === ALL }"
          :aria-pressed="current === ALL"
          @click="choose(ALL)"
        >
          <span class="tgb-row-name">All tags</span>
          <span class="tgb-row-count">{{ fmt(tagGroups.allCount) }}</span>
        </button>

        <button
          type="button"
          class="tgb-row"
          :class="{
            'tgb-row--on': current === NONE,
            'tgb-row--drop': canDrop && dropKey === NONE,
          }"
          :aria-pressed="current === NONE"
          @click="choose(NONE)"
          @dragover="onTagsDragOver(NONE, $event)"
          @dragleave="onDragLeave(NONE, $event)"
          @drop="onTagsDrop(NONE, $event)"
        >
          <span class="tgb-row-name">Ungrouped</span>
          <span class="tgb-row-count">{{ fmt(tagGroups.ungroupedCount) }}</span>
          <span
            v-if="canDrop && dropKey === NONE"
            class="tgb-droplabel"
            role="status"
            >{{ dropLabel }}</span
          >
        </button>

        <div class="tgb-section-head">
          <span class="tgb-label">Groups</span>
          <span class="tgb-section-actions">
            <button
              ref="importBtnRef"
              type="button"
              class="tgb-text-btn"
              :disabled="importing"
              :aria-busy="importing ? 'true' : undefined"
              data-testid="tgb-import"
              @click="pickFile"
            >
              <Tooltip :text="IMPORT_HINT" activator="parent" />
              <v-icon
                size="14"
                aria-hidden="true"
                :class="{ 'mdi-spin': importing }"
                >{{
                  importing ? "mdi-loading" : "mdi-file-excel-outline"
                }}</v-icon
              >
              {{ importing ? "Importing…" : "Import…" }}
            </button>
            <input
              ref="fileRef"
              type="file"
              :accept="IMPORT_ACCEPT"
              hidden
              tabindex="-1"
              aria-hidden="true"
              data-testid="tgb-file"
              @change="onFilePicked"
            />
            <button
              type="button"
              class="tgb-icon-btn"
              aria-label="New group"
              @click="startNew"
            >
              <Tooltip text="New group" activator="parent" :describe="false" />
              <v-icon size="14">mdi-plus</v-icon>
            </button>
          </span>
        </div>

        <div v-if="creating" class="tgb-new">
          <input
            ref="newRef"
            v-model="newName"
            class="tgb-input"
            type="text"
            placeholder="Group name"
            aria-label="New group name"
            @keydown.enter.prevent="!isImeKey($event) && commitNew()"
            @keydown.escape.stop.prevent="!isImeKey($event) && cancelNew()"
            @blur="cancelNew"
          />
        </div>

        <button
          v-for="g in tagGroups.groups"
          :key="g.id"
          type="button"
          class="tgb-row tgb-row--group"
          :class="{
            'tgb-row--on': current === g.id,
            'tgb-row--drop':
              (canDrop && dropKey === g.id) ||
              (dragKind === 'group' && groupTarget === g.id),
            'tgb-row--dragging': dragKind === 'group' && dragGroupId === g.id,
          }"
          :data-group-id="g.id"
          draggable="true"
          :aria-pressed="current === g.id"
          aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
          @click="choose(g.id)"
          @keydown="onGroupKey(g, $event)"
          @dragstart="onGroupDragStart(g, $event)"
          @dragend="onDragEnd"
          @dragover="onGroupDragOver(g, $event)"
          @dragleave="onDragLeave(g.id, $event)"
          @drop="onGroupDrop(g, $event)"
        >
          <span class="tgb-row-name">{{ g.name }}</span>
          <span v-if="g.hidden_from_stats" class="tgb-row-hidden">
            <Tooltip
              text="Hidden from statistics"
              activator="parent"
              :describe="false"
            />
            <v-icon size="14" aria-hidden="true">mdi-eye-off-outline</v-icon>
            <span class="visually-hidden">Hidden from statistics</span>
          </span>
          <span class="tgb-row-count">{{ fmt(g.tag_count || 0) }}</span>
          <span
            v-if="canDrop && dropKey === g.id"
            class="tgb-droplabel"
            role="status"
            >{{ dropLabel }}</span
          >
        </button>
      </div>

      <!-- Right: the chosen group's tags, with their picture counts. -->
      <section class="tgb-tags" aria-labelledby="tgb-tags-title">
        <div class="tgb-tags-head">
          <h3 id="tgb-tags-title" class="tgb-title">
            {{ currentName }}
            <span class="tgb-title-count">{{ fmt(currentTotal) }}</span>
          </h3>
          <!-- Keyed by the group: a save that fails puts back its own box, not
               the box of a group chosen meanwhile. -->
          <label v-if="currentGroup" :key="currentGroup.id" class="tgb-hide">
            <Tooltip :text="HIDE_HINT" activator="parent" />
            <input
              type="checkbox"
              :checked="currentGroup.hidden_from_stats"
              @change="onHideChange(currentGroup, $event)"
            />
            Hide from statistics
          </label>
          <select
            class="tgb-sort"
            :value="sortKey"
            aria-label="Sort the tags"
            @change="pickSort($event)"
          >
            <option value="pictures">Sort: Pictures</option>
            <option value="name">Sort: Name</option>
          </select>
        </div>

        <p v-if="current === NONE" class="tgb-hint">
          <template v-if="currentTotal">
            Tags no group claims yet. Select several and drag them onto a
            group, or use Move to group.
          </template>
          <template v-else>Every tag is in a group.</template>
        </p>

        <div v-if="loadError" class="tgb-empty" role="alert">
          {{ loadError }}
        </div>
        <div
          v-if="!visibleTags.length && loading"
          class="tgb-empty"
          role="status"
        >
          Loading tags…
        </div>
        <div v-else-if="!visibleTags.length && !loadError" class="tgb-empty">
          {{ q ? "No tags match the filter." : "No tags here." }}
        </div>
        <div
          v-if="visibleTags.length"
          class="tgb-tag-list"
          role="group"
          aria-label="Tags"
        >
          <button
            v-for="t in visibleTags"
            :key="t.tag"
            type="button"
            class="tgb-tag"
            :class="{
              'tgb-tag--on': selected.has(t.tag),
              'tgb-tag--dragging': dragging.includes(t.tag),
            }"
            :aria-pressed="selected.has(t.tag)"
            draggable="true"
            @click="onTagClick(t.tag, $event)"
            @dragstart="onTagDragStart(t.tag, $event)"
            @dragend="onDragEnd"
          >
            <span class="tgb-tag-name" :title="t.tag">{{ t.tag }}</span>
            <span class="tgb-tag-count">{{ fmt(t.count) }}</span>
          </button>
        </div>

        <div v-if="hasMore" class="tgb-more">
          <AppButton
            variant="secondary"
            size="sm"
            :loading="loading"
            @click="loadMore"
            >Show more</AppButton
          >
        </div>
      </section>
    </div>

    <!-- The selection pill: the app's selection bar, copied from its look. -->
    <div
      v-if="selected.size"
      class="tgb-pill selbar"
      role="toolbar"
      aria-label="Selected tags"
    >
      <span class="tgb-pill-count">{{ selectedLabel }}</span>
      <span class="selbar-sep" aria-hidden="true"></span>

      <span ref="moveWrapRef" class="tgb-move" @focusout="onMoveFocusOut">
        <button
          ref="moveBtnRef"
          type="button"
          class="tgb-pill-verb"
          aria-haspopup="menu"
          :aria-expanded="moveOpen ? 'true' : 'false'"
          @click="toggleMove"
          @keydown.down.prevent="openMove(true)"
        >
          Move to group
          <v-icon size="14">mdi-menu-down</v-icon>
        </button>
        <div
          v-if="moveOpen"
          ref="moveMenuRef"
          class="ctx-menu tgb-move-menu"
          role="menu"
          tabindex="-1"
          aria-label="Move to group"
          @keydown="onMoveMenuKey"
        >
          <button
            v-for="g in tagGroups.groups"
            :key="g.id"
            type="button"
            class="ctx-item"
            role="menuitem"
            @click="moveSelectionTo(g.id)"
          >
            {{ g.name }}
          </button>
          <button
            type="button"
            class="ctx-item"
            role="menuitem"
            @click="moveSelectionTo(null)"
          >
            Ungrouped
          </button>
        </div>
      </span>

      <!-- A disabled button takes no pointer events, so the reason rides on
           this wrapper (as TagHealthBoard's Start review does). -->
      <Tooltip :text="reviewTitle">
        <template #activator="{ props: tipProps }">
          <span class="tgb-review-wrap" v-bind="tipProps">
            <button
              type="button"
              class="tgb-pill-verb tgb-pill-verb--key"
              :disabled="!reviewable"
              @click="startReview"
            >
              Review
            </button>
          </span>
        </template>
      </Tooltip>
    </div>

    <!-- Mounted only while it asks: a closed dialog has nothing to draw. -->
    <TagImportDialog
      v-if="conflict"
      :count="conflict.plan.user_conflicts ?? 0"
      :sample="conflict.plan.user_conflict_sample ?? []"
      @keep="answerConflict(false)"
      @move="answerConflict(true)"
      @close="answerConflict(null)"
    />
  </div>
</template>

<script setup>
// The Groups view of Tags to review (design: "Organising many tags"). Groups
// down the left in rail order, the chosen group's tags with their picture
// counts on the right, and a selection that can be dragged onto a group, moved
// from the pill, or reviewed (one tag at a time - a review covers one tag).
//
// The chosen group's tags come from the server a page at a time (listGroupTags)
// and the counts on the left from the map, both over the whole known vocabulary:
// a Danbooru import files far more tags than the library holds. The board's
// Project and Character scope does not narrow this view; the filter field does.
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from "vue";
import { listGroupTags } from "../../api/tagGroups";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useTagGroupsStore } from "../../stores/useTagGroupsStore";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import { debounce } from "../../utils/utils";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import TagImportDialog from "./TagImportDialog.vue";
import { isImeKey } from "../../utils/keyboard";

// What Import reads. The MIME types matter as much as the extensions: a Linux
// desktop file chooser (the portal Electron and Chromium use) builds its
// filter from MIME types and shows every file when given extensions alone.
const IMPORT_ACCEPT = [
  ".xlsx",
  ".csv",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "text/csv",
].join(",");
const IMPORT_HINT =
  "Import tag groups from a Danbooru tag database: an .xlsx or .csv file with english, category and subcategory columns, such as the ComfyUI Danbooru Tag Toolkit's danbooru_tags.xlsx. Tags are filed by their category.";

const HIDE_HINT =
  "Leaves this group's tags out of Top tags and Co-occurrences in the statistics panel. The tags stay on your pictures.";

const props = defineProps({
  // The board's filter field: narrows the tag list here too.
  filter: { type: String, default: "" },
});
const emit = defineEmits(["start-review"]);

const tagGroups = useTagGroupsStore();

// The chooser's keys: the two fixed rows, or a group id.
const ALL = "all";
const NONE = "none";

const choice = ref(ALL);
const sortKey = ref("pictures");

// A chosen group that was removed from under us falls back to All.
const current = computed(() =>
  typeof choice.value === "number" && !tagGroups.byId.has(choice.value)
    ? ALL
    : choice.value,
);

function choose(key) {
  choice.value = key;
}

async function onHideChange(group, event) {
  const box = event.target;
  const saved = await tagGroups.setHiddenFromStats(group.id, box.checked);
  // A refused save changes nothing the template draws from, so the box keeps
  // the click until it is put back here.
  if (!saved) box.checked = !!tagGroups.byId.get(group.id)?.hidden_from_stats;
}

function fmt(n) {
  return Number(n || 0).toLocaleString();
}

// --- Counts: the map's, never a count of rows loaded ------------------------

const currentName = computed(() => {
  if (current.value === ALL) return "All tags";
  if (current.value === NONE) return "Ungrouped";
  return tagGroups.byId.get(current.value)?.name || "Group";
});
// The chosen group, or null on All and Ungrouped, which cannot be hidden.
const currentGroup = computed(() => tagGroups.byId.get(current.value) ?? null);
const currentTotal = computed(() => {
  if (current.value === ALL) return tagGroups.allCount;
  if (current.value === NONE) return tagGroups.ungroupedCount;
  return tagGroups.byId.get(current.value)?.tag_count || 0;
});

// --- The list: one page at a time -------------------------------------------

const PAGE = 200;
// The filter text the server sees: the board's field, debounced.
// Starts from the filter the board is opened with (text typed on Health
// carries over), so the first page is already filtered; typing is debounced.
const q = ref(String(props.filter ?? "").trim());
const applyQ = debounce((text) => {
  q.value = String(text ?? "").trim();
}, 250);

const visibleTags = ref([]); // [{ tag, count, group_id }], the pages so far
const total = ref(0); // the choice's count under the filter and sort
const loading = ref(false);
const loadError = ref("");
// Each request takes the next number; an answer for an older one is dropped,
// so a slow page for a previous choice cannot overwrite the current list.
let reqSeq = 0;
// Picture counts of every tag a page has shown: the drop label reads them.
// Plain, not reactive: it only changes as the pages do.
const knownCounts = new Map();

const hasMore = computed(() => visibleTags.value.length < total.value);

async function readPage(offset) {
  const seq = ++reqSeq;
  if (!offset) visibleTags.value = [];
  loading.value = true;
  try {
    const page = await listGroupTags({
      group: String(current.value),
      q: q.value || undefined,
      sort: sortKey.value,
      offset,
      limit: PAGE,
    });
    if (seq !== reqSeq) return;
    const rows = Array.isArray(page?.tags) ? page.tags : [];
    for (const t of rows) knownCounts.set(t.tag, t.count);
    visibleTags.value = offset ? [...visibleTags.value, ...rows] : rows;
    total.value = Number(page?.total) || 0;
    loadError.value = "";
  } catch (e) {
    if (seq !== reqSeq) return;
    console.error("Couldn't read the tags for the Groups view", e);
    loadError.value = "Couldn't read the tags.";
  } finally {
    if (seq === reqSeq) loading.value = false;
  }
}

function loadMore() {
  if (!loading.value && hasMore.value) readPage(visibleTags.value.length);
}

function pickSort(event) {
  sortKey.value = event.target.value === "name" ? "name" : "pictures";
  event.target.blur();
}

watch(
  () => props.filter,
  (text) => applyQ(text),
);
// A new choice, filter or sort starts again from the first page; so does a
// move, an import or an undo, which bump the store's revision.
watch([current, q, sortKey, () => tagGroups.revision], () => readPage(0));

onMounted(() => {
  void tagGroups.fetch();
  void readPage(0);
});
onBeforeUnmount(() => applyQ.cancel());

// --- Selection --------------------------------------------------------------

// Tag names selected, in no particular order; `anchor` is the Shift-click base.
const selected = ref(new Set());
const anchor = ref(null);

function setSelection(names, nextAnchor = anchor.value) {
  selected.value = new Set(names);
  anchor.value = nextAnchor;
}

function clearSelection() {
  if (!selected.value.size) return false;
  setSelection([], null);
  return true;
}

function onTagClick(name, event) {
  const names = visibleTags.value.map((t) => t.tag);
  if (event.shiftKey && anchor.value != null && names.includes(anchor.value)) {
    const a = names.indexOf(anchor.value);
    const b = names.indexOf(name);
    const [lo, hi] = a < b ? [a, b] : [b, a];
    setSelection(names.slice(lo, hi + 1), anchor.value);
    return;
  }
  if (event.ctrlKey || event.metaKey) {
    const next = new Set(selected.value);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    selected.value = next;
    anchor.value = name;
    return;
  }
  setSelection([name], name);
}

const selectedLabel = computed(() => {
  const n = selected.value.size;
  return `${n} tag${n === 1 ? "" : "s"}`;
});

// --- Review -----------------------------------------------------------------

const reviewable = computed(() => selected.value.size === 1);
const reviewTitle = computed(() =>
  reviewable.value
    ? "Start a review of this tag"
    : "A review covers one tag at a time - select a single tag to review it",
);

function startReview() {
  if (!reviewable.value) return;
  emit("start-review", [...selected.value][0]);
}

// --- Move to group ----------------------------------------------------------

const moveOpen = ref(false);
const moveWrapRef = ref(null);
const moveBtnRef = ref(null);
const moveMenuRef = ref(null);

function openMove(focusFirst) {
  moveOpen.value = true;
  nextTick(() => {
    const first = moveMenuRef.value?.querySelector(".ctx-item");
    if (focusFirst && first) first.focus();
    else moveMenuRef.value?.focus();
  });
}

function toggleMove() {
  if (moveOpen.value) closeMove(true);
  else openMove(false);
}

// An inline menu, not a v-menu: it has no activator to hand focus back, so the
// opener takes it back itself.
function closeMove(restoreFocus) {
  moveOpen.value = false;
  if (restoreFocus) nextTick(() => moveBtnRef.value?.focus());
}

function onMoveFocusOut(event) {
  if (!moveOpen.value) return;
  if (moveWrapRef.value?.contains(event.relatedTarget)) return;
  closeMove(false);
}

function onMoveMenuKey(event) {
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    closeMove(true);
    return;
  }
  onMenuKeydown(event);
}

async function moveSelectionTo(groupId) {
  const names = [...selected.value];
  closeMove(true);
  if (!names.length) return;
  const moved = await tagGroups.moveTags(names, groupId);
  if (moved) clearSelection();
}

// --- Drag: tags onto a group ------------------------------------------------

const dragKind = ref(null); // "tags" | "group" | null
const dragging = ref([]); // tag names in flight
const dropKey = ref(null); // a group id, or NONE
const dragGroupId = ref(null);
const groupTarget = ref(null); // a group row a dragged group would land on

const canDrop = computed(() => dragKind.value === "tags");

function onTagDragStart(name, event) {
  // Dragging an unselected tag drags just that tag, as a file manager does.
  if (!selected.value.has(name)) setSelection([name], name);
  dragging.value = [...selected.value];
  dragKind.value = "tags";
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = "move";
    // Firefox starts no drag without data.
    event.dataTransfer.setData("text/plain", dragging.value.join(", "));
  }
}

function onDragEnd() {
  dragKind.value = null;
  dragging.value = [];
  dropKey.value = null;
  dragGroupId.value = null;
  groupTarget.value = null;
}

function onDragLeave(key, event) {
  if (event.currentTarget?.contains?.(event.relatedTarget)) return;
  if (dropKey.value === key) dropKey.value = null;
  if (groupTarget.value === key) groupTarget.value = null;
}

// Every dragged tag is filed under `key` already: nothing would move, so
// no wash, no label and no drop (the rail's group drop does the same).
function alreadyThere(key) {
  const target = key === NONE ? null : key;
  return dragging.value.every((n) => (tagGroups.groupFor(n)?.id ?? null) === target);
}

function onTagsDragOver(key, event) {
  if (!canDrop.value || alreadyThere(key)) return;
  event.preventDefault();
  dropKey.value = key;
}

async function onTagsDrop(key, event) {
  if (!canDrop.value || alreadyThere(key)) return;
  event.preventDefault();
  const names = [...dragging.value];
  onDragEnd();
  const moved = await tagGroups.moveTags(names, key === NONE ? null : key);
  if (moved) clearSelection();
}

// The drop label: what the drop will do, on the tooltip surface.
const dropLabel = computed(() => {
  const names = dragging.value;
  if (!names.length) return "";
  const target = dropKey.value === NONE ? null : dropKey.value;
  const where = tagGroups.nameOf(target);
  const pictures = names.reduce((sum, n) => sum + (knownCounts.get(n) || 0), 0);
  if (names.length === 1) {
    return `${names[0]} → ${where} · on ${fmt(pictures)} pictures`;
  }
  return `${names.length} tags → ${where} · up to ${fmt(pictures)} pictures`;
});

// --- Drag and keys: groups reorder ------------------------------------------

const groupIds = computed(() => tagGroups.groups.map((g) => g.id));

function onGroupDragStart(group, event) {
  dragKind.value = "group";
  dragGroupId.value = group.id;
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", group.name);
  }
}

function onGroupDragOver(group, event) {
  if (dragKind.value === "group") {
    if (group.id === dragGroupId.value) return;
    event.preventDefault();
    groupTarget.value = group.id;
    return;
  }
  if (canDrop.value && !alreadyThere(group.id)) {
    event.preventDefault();
    dropKey.value = group.id;
  }
}

function onGroupDrop(group, event) {
  if (dragKind.value === "group") {
    event.preventDefault();
    const from = dragGroupId.value;
    onDragEnd();
    if (from != null && from !== group.id) moveGroupTo(from, group.id);
    return;
  }
  onTagsDrop(group.id, event);
}

// Land `fromId` where `toId` sits: the dragged group takes the target's place.
function moveGroupTo(fromId, toId) {
  const ids = [...groupIds.value];
  const from = ids.indexOf(fromId);
  const to = ids.indexOf(toId);
  if (from < 0 || to < 0) return;
  ids.splice(from, 1);
  ids.splice(to, 0, fromId);
  tagGroups.reorder(ids);
}

// Keyboard path for reordering: Alt+Up / Alt+Down moves the focused group one
// place. Focus follows the group, so a second press keeps moving it.
function onGroupKey(group, event) {
  if (!event.altKey) return;
  if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
  event.preventDefault();
  const ids = groupIds.value;
  const at = ids.indexOf(group.id);
  const to = event.key === "ArrowUp" ? at - 1 : at + 1;
  if (at < 0 || to < 0 || to >= ids.length) return;
  moveGroupTo(group.id, ids[to]);
  nextTick(() => {
    const row = document.querySelector(
      `.tgb-row--group[data-group-id="${group.id}"]`,
    );
    row?.focus();
  });
}

// --- New group, named in place ----------------------------------------------

const creating = ref(false);
const newName = ref("");
const newRef = ref(null);

function startNew() {
  creating.value = true;
  newName.value = "";
  nextTick(() => newRef.value?.focus());
}

function cancelNew() {
  if (!creating.value) return;
  creating.value = false;
  newName.value = "";
}

// The field closes only once the group exists: a refused name (a duplicate)
// stays typed, with the caret in it, beside the store's notice saying why.
async function commitNew() {
  const name = newName.value.trim();
  if (!name) return cancelNew();
  const group = await tagGroups.createGroup(name);
  if (!group) return void newRef.value?.focus();
  creating.value = false;
  newName.value = "";
  choose(group.id);
}

// --- Import a Danbooru tag file --------------------------------------------

// Preview first (a dry run answers the plan), then commit. Only a file with
// tags the user filed by hand in other groups asks: the dialog decides
// whether those move too.
const importing = ref(false);
const importBtnRef = ref(null);
const fileRef = ref(null);
// { file, plan } while the question is open.
const conflict = ref(null);

function pickFile() {
  if (!importing.value) fileRef.value?.click();
}

function focusImport() {
  nextTick(() => importBtnRef.value?.focus());
}

async function onFilePicked(event) {
  const file = event.target.files?.[0];
  // Cleared so picking the same file again still fires a change.
  event.target.value = "";
  if (!file) return;
  importing.value = true;
  try {
    const plan = await tagGroups.previewImport(file);
    if (!plan) return;
    if (plan.user_conflicts > 0) {
      conflict.value = { file, plan };
      return;
    }
    await applyImport(file, false);
  } finally {
    importing.value = false;
    if (!conflict.value) focusImport();
  }
}

async function applyImport(file, overwriteUser) {
  importing.value = true;
  try {
    const plan = await tagGroups.commitImport(file, overwriteUser);
    if (plan) useNoticeStore().success(importSummary(plan, file.name));
  } finally {
    importing.value = false;
  }
}

// `null` is a dismissal: nothing is filed, the question just closes.
async function answerConflict(overwriteUser) {
  const pending = conflict.value;
  conflict.value = null;
  if (overwriteUser !== null && pending) {
    await applyImport(pending.file, overwriteUser);
  }
  focusImport();
}

// The notice's sentence: the filing, then only the parts that are non-zero.
function importSummary(plan, name) {
  const parts = [`Filed ${fmt(plan.filed)} tags from ${name}`];
  const made = plan.groups_created?.length || 0;
  if (made) parts.push(`${fmt(made)} new group${made === 1 ? "" : "s"}`);
  if (plan.user_overwritten) {
    parts.push(`${fmt(plan.user_overwritten)} of your own filings moved`);
  }
  return parts.join(" · ");
}

// Esc, as the overlay routes it: an open Move menu closes first, then the
// selection clears. Returns whether a layer was spent.
function escape() {
  if (moveOpen.value) {
    closeMove(true);
    return true;
  }
  return clearSelection();
}

defineExpose({ clearSelection, escape, selected });
</script>

<style scoped>
/* Dark surface, as the rest of the board: the on-dark-surface ink and the
   same wash tokens TagHealthBoard uses. Olive marks selection and the drop
   target; amber is kept for actions. */
.tgb {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  min-width: 0;
}
.tgb-caption {
  margin: 0;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}
.tgb-scope-note {
  display: block;
  margin-top: var(--space-1);
}
.tgb-body {
  display: grid;
  grid-template-columns: 220px minmax(0, 1fr);
  gap: var(--space-6);
  align-items: start;
}
.tgb-groups {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}
.tgb-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: var(--space-4);
  padding: 0 var(--space-3);
}
.tgb-label {
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  letter-spacing: var(--tracking-label);
  text-transform: uppercase;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}
.tgb-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  border-radius: var(--radius-sm);
  border: 1px solid transparent;
  background: transparent;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
  cursor: pointer;
}
.tgb-icon-btn:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}
.tgb-section-actions {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
}
.tgb-text-btn {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  height: var(--control-h-sm);
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  border: 1px solid transparent;
  background: transparent;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  white-space: nowrap;
  cursor: pointer;
}
.tgb-text-btn:hover:not(:disabled) {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}
.tgb-text-btn:disabled {
  opacity: var(--opacity-disabled);
  cursor: progress;
}
.tgb-new {
  padding: 0 var(--space-2);
}
.tgb-input {
  width: 100%;
  height: var(--control-h-sm);
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-sm);
}
.tgb-row {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  width: 100%;
  min-height: var(--control-h-bar);
  padding: 0 var(--space-3);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-sm);
  text-align: left;
  cursor: pointer;
}
.tgb-row:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
}
.tgb-row--on {
  background: var(--active-wash);
  border-color: var(--active-bar);
  font-weight: var(--weight-medium);
}
.tgb-row--drop {
  background: var(--active-wash);
  box-shadow: inset 0 0 0 1px var(--active-bar);
}
.tgb-row--dragging {
  opacity: 0.5;
}
.tgb-row-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tgb-row-count {
  flex-shrink: 0;
  font-size: var(--text-xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}
.tgb-droplabel {
  position: absolute;
  left: 100%;
  top: 50%;
  transform: translateY(-50%);
  margin-left: var(--space-3);
  z-index: var(--z-floating);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  border: 1px solid rgb(var(--v-theme-border));
  box-shadow: var(--elevation-3);
  font-size: var(--text-xs);
  white-space: nowrap;
  pointer-events: none;
}
.tgb-tags {
  min-width: 0;
}
.tgb-tags-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  margin-bottom: var(--space-3);
}
.tgb-title {
  font-size: var(--text-md);
  font-weight: var(--weight-semibold);
  color: rgb(var(--v-theme-on-dark-surface));
}
.tgb-title-count {
  margin-left: var(--space-2);
  font-size: var(--text-sm);
  font-weight: var(--weight-regular);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}
.tgb-sort {
  height: var(--control-h);
  max-width: 150px;
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  color-scheme: dark;
}
.tgb-sort option {
  background-color: rgb(var(--v-theme-dark-surface));
  color: rgb(var(--v-theme-on-dark-surface));
}
.tgb-hint,
.tgb-empty {
  margin: 0 0 var(--space-3);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}
.tgb-tag-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: var(--space-1);
}
.tgb-tag {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  min-height: var(--control-h-bar);
  padding: 0 var(--space-3);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-sm);
  text-align: left;
  cursor: pointer;
}
.tgb-tag:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
}
.tgb-tag--on {
  background: var(--active-wash);
  border-color: var(--active-bar);
}
.tgb-tag--dragging {
  opacity: 0.5;
}
.tgb-tag-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tgb-more {
  margin-top: var(--space-3);
}
.tgb-tag-count {
  flex-shrink: 0;
  font-size: var(--text-xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}

/* The selection pill: the shared .selbar surface, floated at the foot of the
   board. The board scrolls, so it sits in the flow at the end, sticky. */
.tgb-pill {
  position: sticky;
  bottom: var(--space-5);
  align-self: center;
  z-index: var(--z-floating);
  width: max-content;
  margin-top: var(--space-4);
  gap: var(--space-3);
  padding: var(--space-2) var(--space-3);
}
.tgb-pill-count {
  padding: 0 var(--space-2);
  font-size: var(--text-sm);
  font-weight: var(--weight-medium);
  font-variant-numeric: tabular-nums;
}
.tgb-pill-verb {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h-bar);
  padding: 0 var(--space-3);
  border-radius: var(--radius-pill);
  border: 1px solid transparent;
  background: transparent;
  color: inherit;
  font-size: var(--text-sm);
  white-space: nowrap;
  cursor: pointer;
}
.tgb-pill-verb:hover:not(:disabled) {
  background: var(--hover-wash);
}
.tgb-pill-verb:disabled {
  opacity: var(--opacity-disabled);
  cursor: not-allowed;
}
.tgb-pill-verb--key {
  background: rgb(var(--v-theme-accent));
  color: rgb(var(--v-theme-on-accent));
  font-weight: var(--weight-medium);
}
.tgb-pill-verb--key:hover:not(:disabled) {
  background: rgb(var(--v-theme-accent));
  filter: brightness(1.05);
}
.tgb-move {
  position: relative;
  display: inline-flex;
}
.tgb-move-menu {
  position: absolute;
  bottom: calc(100% + var(--space-2));
  left: 0;
  min-width: 200px;
  z-index: var(--z-floating);
}
.tgb-review-wrap {
  display: inline-flex;
}
.tgb-row-hidden {
  display: inline-flex;
  flex: none;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}
.tgb-hide {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  margin-left: auto;
  font-size: var(--text-sm);
  white-space: nowrap;
  cursor: pointer;
}
.tgb-hide input {
  margin: 0;
  accent-color: rgb(var(--v-theme-primary));
  cursor: pointer;
}
</style>
