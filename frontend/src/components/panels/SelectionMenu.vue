<template>
  <div
    ref="selectionMenuPanelRef"
    class="selection-menu-panel ctx-menu"
    role="menu"
    aria-label="Selection"
    :class="{ 'ctx-flip-sub': selectionPanelFlipped }"
    @keydown="onSelectionMenuKeydown"
  >
    <!-- ── Read-only indicator ──────────────────────────── -->
    <div v-if="isReadOnly" class="ctx-readonly-header">
      <span class="ctx-readonly-pill">
        <v-icon size="10">mdi-lock-outline</v-icon>
        Read only
      </span>
    </div>
    <!-- ── Set / Character / Project + Stack ─────────────── -->
    <template v-if="!isScrapheapView">
      <Tooltip
        v-if="entityLists.canSeeProjects"
        :text="groupingLockReason || ''"
      >
        <template #activator="{ props: tipProps }">
          <AddToEntityControl
            v-bind="
              withRef(tipProps, (el) => (ateProjectRef = el))
            "
            type="project"
            placement="right"
            :subject-ids="selectedImageIds"
            :disabled="selectedCount === 0 || !!groupingLockReason"
            :readonly="isReadOnly"
            @selected="$emit('set-project', $event)"
          />
        </template>
      </Tooltip>
      <Tooltip :text="groupingLockReason || ''">
        <template #activator="{ props: tipProps }">
          <AddToEntityControl
            v-bind="
              withRef(tipProps, (el) => (ateCharacterRef = el))
            "
            type="character"
            placement="right"
            :subject-ids="selectedImageIds"
            :disabled="selectedCount === 0 || !!groupingLockReason"
            :readonly="isReadOnly"
            @added="$emit('add-to-character', $event)"
            @removed="$emit('remove-from-character', $event)"
          />
        </template>
      </Tooltip>
      <Tooltip :text="groupingLockReason || ''">
        <template #activator="{ props: tipProps }">
          <AddToEntityControl
            v-bind="
              withRef(tipProps, (el) => (ateSetRef = el))
            "
            type="set"
            placement="right"
            :subject-ids="selectedImageIds"
            :disabled="selectedCount === 0 || !!groupingLockReason"
            :readonly="isReadOnly"
            :locked-set-ids="lockedSetsStore.lockedSetIds"
            @added="$emit('added-to-set', $event)"
          />
        </template>
      </Tooltip>

      <!-- Stack (mirrors ImageGridContextMenu.vue) -->
      <button
        v-if="showCreateStackButton"
        role="menuitem"
        class="ctx-item"
        :disabled="isReadOnly"
        @click="
          $emit('create-stack');
          $emit('close');
        "
      >
        <Tooltip
          text="Create a stack from the selected images"
          activator="parent"
        />
        <v-icon class="ctx-icon">mdi-layers</v-icon>
        Stack
      </button>
      <button
        v-if="showGroupStackButton"
        role="menuitem"
        class="ctx-item"
        :disabled="isReadOnly"
        @click="
          $emit('create-stacks-from-groups');
          $emit('close');
        "
      >
        <Tooltip
          text="Create stacks from selected likeness groups"
          activator="parent"
        />
        <v-icon class="ctx-icon">mdi-layers-plus</v-icon>
        Stack groups
      </button>
      <EditStackMenu
        :target="stackEdit"
        :read-only="isReadOnly"
        :keep-cover-only-stack-count="keepCoverOnlyStackCount"
        :keep-cover-only-lock-reason="keepCoverOnlyLockReason"
        :selected-count="selectedCount"
        data-group="edit-stack"
        :open="openGroup === 'edit-stack'"
        @update:open="openGroup = $event ? 'edit-stack' : null"
        @stack-move="forward('stack-move', $event)"
        @open-stack="forward('open-stack')"
        @remove-from-stack="forward('remove-from-stack')"
        @dissolve-stacks="forward('dissolve-stacks')"
        @keep-cover-only="forward('keep-cover-only')"
      />
      <div class="ctx-sep" role="separator" />
    </template>

    <!-- ── Tag + the four tool groups (mirrors ImageGridContextMenu.vue) ── -->
    <template v-if="!isScrapheapView">
      <button
        role="menuitem"
        class="ctx-item"
        :disabled="selectedCount === 0 || isReadOnly"
        aria-keyshortcuts="T"
        @click="
          $emit('open-tag-input');
          $emit('close');
        "
      >
        <Tooltip text="Tag selected (T)" activator="parent" />
        <v-icon class="ctx-icon">mdi-tag-plus</v-icon>
        Tag…
        <span class="ctx-shortcut" aria-hidden="true">T</span>
      </button>

      <!-- Analyse ▸: always has Segment and Detect faces again. -->
      <div
        class="ctx-submenu-wrap"
        data-group="analyse"
        @mouseenter="openGroup = 'analyse'"
        @mouseleave="openGroup = null"
      >
        <button
          role="menuitem"
          class="ctx-item"
          aria-haspopup="menu"
          :aria-expanded="openGroup === 'analyse'"
          @click="openGroup = 'analyse'"
        >
          <v-icon class="ctx-icon">mdi-magnify-scan</v-icon>
          Analyse
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'analyse'" v-submenu-fit class="ctx-submenu" role="menu">
          <template v-if="taggerPlugins.length">
            <div class="ctx-label section-label">Tag automatically</div>
            <button
              v-for="plugin in taggerPlugins"
              :key="plugin.name"
              role="menuitem"
              class="ctx-item"
              :disabled="selectedCount === 0 || isReadOnly"
              @click="
                $emit('auto-tag', { model: plugin.name });
                $emit('close');
              "
            >
              <v-icon class="ctx-icon">mdi-tag-outline</v-icon>
              {{ plugin.display_name || plugin.name }}
              <span v-if="plugin.default_enabled" class="ctx-default-pill"
                >default</span
              >
            </button>
          </template>
          <template v-if="captionerPlugins.length">
            <div class="ctx-label section-label">Generate description</div>
            <button
              v-for="plugin in captionerPlugins"
              :key="plugin.name"
              role="menuitem"
              class="ctx-item"
              :disabled="selectedCount === 0 || isReadOnly"
              @click="
                $emit('generate-description', { model: plugin.name });
                $emit('close');
              "
            >
              <v-icon class="ctx-icon">mdi-text-box-outline</v-icon>
              {{ plugin.display_name || plugin.name }}
              <span v-if="plugin.default_enabled" class="ctx-default-pill"
                >default</span
              >
            </button>
          </template>
          <div class="ctx-sep" role="separator" />
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly"
            @click="
              $emit('segment');
              $emit('close');
            "
          >
            <Tooltip
              text="Detect objects and store bounding boxes"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-shape-outline</v-icon>
            Segment
          </button>
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly"
            @click="
              $emit('detect-faces');
              $emit('close');
            "
          >
            <Tooltip
              text="Find the faces again; a face named as a person keeps its person"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-face-recognition</v-icon>
            Detect faces again
          </button>
        </div>
      </div>

      <!-- Generate ▸: the three run entries, mirrored word for word in
           ImageGridContextMenu.vue and asserted by menuRunEntryParity.test.js. -->
      <div
        v-if="comfyuiConfigured"
        class="ctx-submenu-wrap"
        data-group="generate"
        @mouseenter="openGroup = 'generate'"
        @mouseleave="openGroup = null"
      >
        <button
          role="menuitem"
          class="ctx-item"
          aria-haspopup="menu"
          :aria-expanded="openGroup === 'generate'"
          @click="openGroup = 'generate'"
        >
          <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
          Generate
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'generate'" v-submenu-fit class="ctx-submenu" role="menu">
          <button
            v-if="comfyuiConfigured"
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly"
            @click="
              $emit('make-more');
              $emit('close');
            "
          >
            <v-icon class="ctx-icon">mdi-content-copy</v-icon>
            Make more like these…
          </button>
          <button
            v-if="comfyuiConfigured"
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly"
            @click="
              $emit('run-workflow');
              $emit('close');
            "
          >
            <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
            Run a workflow on these…
          </button>
          <button
            v-if="comfyuiConfigured"
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly"
            @click="
              $emit('edit-pictures');
              $emit('close');
            "
          >
            <v-icon class="ctx-icon">mdi-auto-fix</v-icon>
            Edit…
          </button>
        </div>
      </div>

      <!-- Adjust ▸: what changes the file. -->
      <div
        class="ctx-submenu-wrap"
        data-group="adjust"
        @mouseenter="openGroup = 'adjust'"
        @mouseleave="openGroup = null"
      >
        <button
          role="menuitem"
          class="ctx-item"
          aria-haspopup="menu"
          :aria-expanded="openGroup === 'adjust'"
          @click="openGroup = 'adjust'"
        >
          <v-icon class="ctx-icon">mdi-tune-variant</v-icon>
          Adjust
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'adjust'" v-submenu-fit class="ctx-submenu" role="menu">
          <!-- Rotate in place: applied on click - no dialog, no direction
               picker, no confirmation, because two clicks give 180° and undo
               is the safety net. Greyed rather than hidden when nothing in the
               selection can carry a rotation, since the tooltip is what points
               at the copy route. -->
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly || !!rotateBlockReason"
            @click="
              $emit('rotate-left');
              $emit('close');
            "
          >
            <Tooltip :text="rotateLeftTitle" activator="parent" />
            <v-icon class="ctx-icon">mdi-rotate-left</v-icon>
            {{ rotateLeftLabel }}
          </button>
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly || !!rotateBlockReason"
            @click="
              $emit('rotate-right');
              $emit('close');
            "
          >
            <Tooltip :text="rotateRightTitle" activator="parent" />
            <v-icon class="ctx-icon">mdi-rotate-right</v-icon>
            {{ rotateRightLabel }}
          </button>
          <button
            v-if="hasPluginOptions"
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0 || isReadOnly"
            @click="
              $emit('open-plugin-panel');
              $emit('close');
            "
          >
            <v-icon class="ctx-icon">mdi-tune-variant</v-icon>
            Filters…
          </button>
        </div>
      </div>

      <!-- Restore from snapshot ▸: its own submenu, not part of Adjust. -->
      <div
        v-if="!isReadOnly && selectedCount >= 1"
        class="ctx-submenu-wrap"
        data-group="restore"
        @mouseenter="openGroup = 'restore'"
        @mouseleave="openGroup = null"
      >
        <button
          role="menuitem"
          class="ctx-item"
          aria-haspopup="menu"
          :aria-expanded="openGroup === 'restore'"
          @click="openGroup = 'restore'"
        >
          <v-icon class="ctx-icon">mdi-restore</v-icon>
          Restore from snapshot
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'restore'" v-submenu-fit class="ctx-submenu" role="menu">
          <button
            v-for="cp in recentSnapshots"
            :key="cp.id"
            role="menuitem"
            class="ctx-item"
            :disabled="identicalSnapshotIds.has(cp.id)"
            @click="handleRestoreFromSnapshot(cp.id)"
          >
            <Tooltip
              :text="
                identicalSnapshotIds.has(cp.id)
                  ? 'Selection is identical to this snapshot'
                  : ''
              "
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-camera-outline</v-icon>
            {{ cp.label || cp.kind }}
            <span class="ctx-default-pill">{{
              cp.created_at ? formatSnapshotDate(cp.created_at) : ""
            }}</span>
          </button>
          <button role="menuitem" class="ctx-item" @click="handleRestoreMore">
            <v-icon class="ctx-icon">mdi-dots-horizontal</v-icon>
            More…
          </button>
        </div>
      </div>

      <!-- Find & compare ▸. Similar faces is context-only (one right-clicked
           picture), so this menu has the other two. -->
      <div
        class="ctx-submenu-wrap"
        data-group="find"
        @mouseenter="openGroup = 'find'"
        @mouseleave="openGroup = null"
      >
        <button
          role="menuitem"
          class="ctx-item"
          aria-haspopup="menu"
          :aria-expanded="openGroup === 'find'"
          @click="openGroup = 'find'"
        >
          <v-icon class="ctx-icon">mdi-image-search-outline</v-icon>
          Find &amp; compare
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'find'" v-submenu-fit class="ctx-submenu" role="menu">
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0"
            @click="
              $emit('reverse-image-search');
              $emit('close');
            "
          >
            <Tooltip text="Find visually similar images" activator="parent" />
            <v-icon class="ctx-icon">mdi-image-search-outline</v-icon>
            Reverse image search
          </button>
          <!-- Any two pictures, ComfyUI or not. Greyed with its reason
               otherwise, mirrored in ImageGridContextMenu.vue. -->
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="!!compareBlockReason"
            @click="
              $emit('compare-pictures');
              $emit('close');
            "
          >
            <Tooltip
              :text="compareBlockReason || 'Lay one picture over the other, cut at a slider'"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-compare-horizontal</v-icon>
            Compare
            <span v-if="compareBlockReason" class="ctx-meta">{{
              COMPARE_NOTES[compareBlockReason]
            }}</span>
          </button>
          <!-- A face cluster seeded from the picks, in one person's view;
               greyed with its reason otherwise. Mirrored in
               ImageGridContextMenu.vue. -->
          <button
            role="menuitem"
            class="ctx-item"
            :disabled="!!seedClusterReason"
            data-testid="start-cluster"
            @click="
              $emit('start-cluster');
              $emit('close');
            "
          >
            <Tooltip
              :text="seedClusterReason || `Group ${seedPersonName}'s faces that look like these`"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-account-search-outline</v-icon>
            Start a cluster from these…
            <span v-if="seedClusterReason" class="ctx-meta">{{
              SEED_NOTES[seedClusterReason]
            }}</span>
          </button>
        </div>
      </div>
      <div class="ctx-sep" role="separator" />
    </template>

    <!-- ── Move to library (mirrors ImageGridContextMenu.vue) ────────── -->
    <template v-if="!isReadOnly && !isScrapheapView && otherLibraries.length">
      <div
        class="ctx-submenu-wrap"
        data-group="move"
        @mouseenter="selectedCount > 0 && (openGroup = 'move')"
        @mouseleave="openGroup = null"
      >
        <button
          role="menuitem"
          class="ctx-item"
          :disabled="selectedCount === 0"
          aria-haspopup="true"
          :aria-expanded="openGroup === 'move'"
          @click="openGroup = openGroup === 'move' ? null : 'move'"
        >
          <Tooltip
            text="Copies the selection into another library and moves it to this library's Scrapheap. Tags, score, heart and description go with it; people, sets, projects and stacks do not."
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-folder-move-outline</v-icon>
          Move to library
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'move'" v-submenu-fit class="ctx-submenu" role="menu">
          <button
            v-for="library in otherLibraries"
            :key="library.uuid"
            role="menuitem"
            class="ctx-item"
            :disabled="selectedCount === 0"
            @click="
              $emit('move-to-library', library);
              $emit('close');
            "
          >
            <v-icon class="ctx-icon">mdi-image-multiple-outline</v-icon>
            {{ library.name }}
          </button>
        </div>
      </div>
      <div class="ctx-sep" role="separator" />
    </template>

    <!-- ── Restore / Delete ────────────────────────
         Keep cover only lives under Edit stack ▸. There is deliberately NO
         top-level Keep cover only button on the pill itself: a floating pill
         over a photo grid is the wrong place for an error-filled control, and
         this is periodic cleanup rather than a high-frequency verb. Restore
         undoes a delete, so it is not drawn as one (mirrors the lightbox's
         Scrapheap menu in ImageGridContextMenu.vue). -->
    <button
      v-if="showRemoveButton"
      role="menuitem"
      class="ctx-item"
      :disabled="selectedCount === 0 || isReadOnly"
      @click="
        $emit('remove-from-group');
        $emit('close');
      "
    >
      <v-icon class="ctx-icon">mdi-backup-restore</v-icon>
      {{ removeButtonLabel }}
    </button>
    <button
      role="menuitem"
      class="ctx-item ctx-item--danger"
      :disabled="selectedCount === 0 || isReadOnly"
      aria-keyshortcuts="Delete"
      @click="
        $emit('delete-selected');
        $emit('close');
      "
    >
      <Tooltip text="Delete selected items (DEL)" activator="parent" />
      <v-icon class="ctx-icon">mdi-delete</v-icon>
      {{ deleteButtonLabel }}
      <span class="ctx-shortcut" aria-hidden="true">Del</span>
    </button>
  </div>
</template>

<script setup>
import { withRef } from "../../utils/withRef.js";
import { computed, nextTick, ref, watch } from "vue";
import { hashCompareSnapshot } from "../../api/snapshots";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";
import { useLockedSetsStore } from "../../stores/useLockedSetsStore";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { COMPARE_NOTES } from "../../utils/compare";
import { SEED_NOTES } from "../../utils/seedCluster";
import { ROTATE_CCW, ROTATE_CW, rotateMenuLabel } from "../../utils/rotate";
import { vSubmenuFit } from "../../utils/submenuFit";
import { entityMenuWidth } from "../../utils/dom.js";
import AddToEntityControl from "../widgets/AddToEntityControl.vue";
import EditStackMenu from "../widgets/EditStackMenu.vue";
import Tooltip from "../widgets/Tooltip.vue";

const LIKENESS_GROUPS_SORT_KEY = "LIKENESS_GROUPS";

const props = defineProps({
  open: Boolean,
  selectedCount: Number,
  selectedImageIds: { type: Array, default: () => [] },
  isReadOnly: Boolean,
  isScrapheapView: Boolean,
  groupingLockReason: { type: String, default: null },
  taggerPlugins: { type: Array, default: () => [] },
  captionerPlugins: { type: Array, default: () => [] },
  comfyuiConfigured: Boolean,
  hasPluginOptions: Boolean,
  selectedSort: { type: String, default: "" },
  selectedGroupName: String,
  // What the selection is as far as stacks go (see EditStackMenu's `target`).
  stackEdit: { type: Object, default: null },
  // How many collapsible stacks the selection names. The unit of Keep cover
  // only is the stack, so the item is offered only when the selection names at
  // least one, and its label counts stacks rather than echoing the tile count.
  keepCoverOnlyStackCount: { type: Number, default: 0 },
  // Reason string when EVERY stack the selection names is frozen by a locked
  // set. A mixed selection stays enabled and the dialog reports the skips,
  // which is the same rule the shipped Delete item follows.
  keepCoverOnlyLockReason: { type: String, default: null },
  // Reason string when NOTHING in the selection can be rotated in place (every
  // picture a WebP/TIFF/video, or a reference-folder original). Greys the pair
  // and doubles as their tooltip; null while at least one can be turned, since
  // a mixed selection rotates what it can and reports the skips.
  rotateBlockReason: { type: String, default: null },
  // Why Compare is greyed (`compareBlockReason`), or null for two pictures.
  compareBlockReason: { type: String, default: null },
  // Why "Start a cluster from these…" is greyed, or null in one person's view
  // with a selection; and that person's name.
  seedClusterReason: { type: String, default: null },
  seedPersonName: { type: String, default: null },
});

const emit = defineEmits([
  "set-project",
  "add-to-character",
  "remove-from-character",
  "added-to-set",
  "remove-from-stack",
  "create-stack",
  "dissolve-stacks",
  "stack-move",
  "open-stack",
  "create-stacks-from-groups",
  "open-tag-input",
  "auto-tag",
  "generate-description",
  "open-plugin-panel",
  "make-more",
  "run-workflow",
  "edit-pictures",
  "compare-pictures",
  "start-cluster",
  "reverse-image-search",
  "segment",
  "detect-faces",
  "rotate-left",
  "rotate-right",
  "remove-from-group",
  "keep-cover-only",
  "delete-selected",
  "move-to-library",
  "close",
]);

const snapshotsStore = useSnapshotsStore();
const lockedSetsStore = useLockedSetsStore();
// A token scoped to a character / picture / set was granted no project scope,
// so the Project row would open a flyout that lists nothing and POSTs a
// membership read the server 403s. Omit the row instead of offering a dead one.
const entityLists = useEntityListsStore();
// Where the selection can be moved to (mirrors ImageGridContextMenu.vue).
const librariesStore = useLibrariesStore();
const otherLibraries = computed(() =>
  // `canManage` is the server's own answer to "is this session on the tier the
  // library routes need", and the move is on that tier.
  librariesStore.canManage
    ? librariesStore.libraries.filter(
        (library) => !library.is_active && library.is_reachable,
      )
    : [],
);

const selectionMenuPanelRef = ref(null);
const selectionPanelFlipped = ref(false);
const ateProjectRef = ref(null);
const ateCharacterRef = ref(null);
const ateSetRef = ref(null);
// The open submenu, by its wrap's `data-group`, or null (mirrors
// ImageGridContextMenu.vue).
const openGroup = ref(null);
const identicalSnapshotIds = ref(new Set());

// A selection that is all one stack is edited, not stacked again.
const showCreateStackButton = computed(
  () =>
    props.selectedCount > 1 &&
    !(props.stackEdit && props.stackEdit.kind !== "stacks"),
);

const showGroupStackButton = computed(() => {
  if (props.isScrapheapView) return false;
  return (
    props.selectedCount > 0 && props.selectedSort === LIKENESS_GROUPS_SORT_KEY
  );
});

function forward(eventName, payload) {
  if (payload !== undefined) emit(eventName, payload);
  else emit(eventName);
  emit("close");
}

// Same copy as the context menu's pair, from the same helper, because the two
// menus are held to label-for-label parity (#403) and a second wording here
// would be a silent divergence rather than a visible one.
const rotateLeftLabel = computed(() =>
  rotateMenuLabel(ROTATE_CCW, props.selectedCount),
);
const rotateRightLabel = computed(() =>
  rotateMenuLabel(ROTATE_CW, props.selectedCount),
);
const rotateLeftTitle = computed(
  () => props.rotateBlockReason || rotateLeftLabel.value,
);
const rotateRightTitle = computed(
  () => props.rotateBlockReason || rotateRightLabel.value,
);

const showRemoveButton = computed(() => {
  if (props.selectedCount <= 0) return false;
  return props.isScrapheapView;
});

const removeButtonLabel = computed(() => {
  if (props.isScrapheapView) return "Restore Selected";
  return `Remove from ${props.selectedGroupName ? props.selectedGroupName : "group"}`;
});

const deleteButtonLabel = computed(() => {
  if (props.isScrapheapView) return "Permanently Delete";
  return "Delete";
});

function getMenuItems() {
  const panel = selectionMenuPanelRef.value;
  if (!panel) return [];
  const focused = document.activeElement;
  // Inside an open ATE flyout menu?
  const openAteMenu = focused?.closest(".ate-menu.open");
  if (openAteMenu && panel.contains(openAteMenu)) {
    return Array.from(
      openAteMenu.querySelectorAll("input, button:not(:disabled)"),
    ).filter((el) => el.offsetParent !== null);
  }
  // Inside a ctx-submenu (v-if, only in DOM when open)?
  const ctxSub = focused?.closest(".ctx-submenu");
  if (ctxSub && panel.contains(ctxSub)) {
    return Array.from(ctxSub.querySelectorAll("button:not(:disabled)")).filter(
      (el) => el.offsetParent !== null,
    );
  }
  // Top level: buttons not inside any .ate-menu
  return Array.from(panel.querySelectorAll("button:not(:disabled)")).filter(
    (el) => el.closest(".ate-menu") === null && el.offsetParent !== null,
  );
}

// Opens the submenu in `wrap` (a `[data-group]`) and focuses its first row
// (mirrors ImageGridContextMenu.vue).
async function openSubmenuAndFocus(wrap) {
  openGroup.value = wrap.dataset.group;
  await nextTick();
  wrap.querySelector(".ctx-submenu .ctx-item:not([disabled])")?.focus();
}

// Closes the submenu in `wrap` and puts focus back on the row that opened it.
async function closeSubmenu(wrap) {
  openGroup.value = null;
  await nextTick();
  wrap.querySelector(":scope > .ctx-item")?.focus();
}

async function onSelectionMenuKeydown(event) {
  const key = event.key;
  if (
    ![
      "ArrowUp",
      "ArrowDown",
      "ArrowLeft",
      "ArrowRight",
      "Enter",
      "Escape",
    ].includes(key)
  )
    return;
  const focused = document.activeElement;
  const panel = selectionMenuPanelRef.value;
  if (!panel) return;
  const groupWrap = focused?.closest("[data-group]");
  // Escape inside a submenu closes only that submenu and returns focus to its
  // row, as ArrowLeft does. Stopped here, so the v-menu (which closes on an
  // Escape that reaches the window) never sees it; the next Escape, from the
  // row, closes the menu.
  if (key === "Escape") {
    if (
      groupWrap &&
      panel.contains(groupWrap) &&
      focused.closest(".ctx-submenu")
    ) {
      event.preventDefault();
      event.stopPropagation();
      await closeSubmenu(groupWrap);
    }
    return;
  }
  // ArrowRight or Enter on a submenu's row opens it and focuses its first row.
  // Enter is taken here rather than left to the row's click, which opens
  // without moving focus (and toggles the rows whose click toggles).
  if (
    (key === "ArrowRight" || key === "Enter") &&
    groupWrap &&
    focused.parentElement === groupWrap
  ) {
    event.preventDefault();
    event.stopPropagation();
    await openSubmenuAndFocus(groupWrap);
    return;
  }
  // Any other Enter is the browser's: on a button it is that button's click,
  // which `keepEnterOnMenuButton` keeps the v-menu from cancelling. Clicking
  // here as well pressed the button twice.
  if (key === "Enter") return;
  // For left/right in a text input, only intercept Left at cursor start
  if (focused?.tagName === "INPUT") {
    if (key === "ArrowRight") return;
    if (key === "ArrowLeft") {
      const atStart =
        focused.selectionStart === 0 && focused.selectionEnd === 0;
      if (!atStart) return;
    }
  }
  event.preventDefault();
  event.stopPropagation();
  const items = getMenuItems();
  const idx = items.indexOf(focused);
  if (key === "ArrowDown") {
    (idx === -1
      ? items[0]
      : items[Math.min(idx + 1, items.length - 1)]
    )?.focus();
    return;
  }
  if (key === "ArrowUp") {
    (idx === -1
      ? items[items.length - 1]
      : items[Math.max(idx - 1, 0)]
    )?.focus();
    return;
  }
  if (key === "ArrowRight") {
    if (!focused) return;
    // ATE flyout trigger → open it and focus its search input
    if (
      focused.classList.contains("ate-btn") &&
      focused.closest(".ate--flyout")
    ) {
      const ateRoot = focused.closest(".ate");
      if (!ateRoot.classList.contains("open")) focused.click();
      await nextTick();
      ateRoot.querySelector(".ate-menu.open input")?.focus();
      return;
    }
    return;
  }
  if (key === "ArrowLeft") {
    if (!focused) return;
    // Inside an open ATE flyout → close it, refocus trigger
    const openAteMenu = focused.closest(".ate-menu.open");
    if (openAteMenu && panel.contains(openAteMenu)) {
      const ateRoot = openAteMenu.closest(".ate");
      for (const ateRef of [ateProjectRef, ateCharacterRef, ateSetRef]) {
        if (ateRef.value?.$el === ateRoot) {
          ateRef.value.closeMenu();
          break;
        }
      }
      await nextTick();
      ateRoot?.querySelector(".ate-btn")?.focus();
      return;
    }
    // Inside a submenu → close it, refocus its row
    if (
      groupWrap &&
      panel.contains(groupWrap) &&
      focused.closest(".ctx-submenu")
    ) {
      await closeSubmenu(groupWrap);
    }
  }
}

watch(
  () => props.open,
  async (open) => {
    if (!open) {
      selectionPanelFlipped.value = false;
      openGroup.value = null;
      return;
    }
    await nextTick();
    if (!selectionMenuPanelRef.value) return;
    const rect = selectionMenuPanelRef.value.getBoundingClientRect();
    // Room for the widest sub-menu, the entity flyouts at --filter-menu-w.
    selectionPanelFlipped.value =
      rect.right + entityMenuWidth() > window.innerWidth - 8;
  },
);

// ── Restore from snapshot (mirrors ImageGridContextMenu.vue) ─────────────────
// The five most-recent compatible snapshots offered as quick-restore targets
// for the current selection. Lives here so the pill's ⋯ menu exposes the same
// selection-scoped action as the right-click context menu. Like the context menu, it drives the app-wide
// RestoreConfirmDialog via the snapshots store (no parent wiring needed).
const recentSnapshots = computed(() =>
  snapshotsStore.snapshots.filter((cp) => cp.is_compatible).slice(0, 5),
);

// Run token guards against rapid submenu toggles: when the watcher fires again
// before its previous batch finishes, the old in-flight requests must not write
// their (now-stale) results into identicalSnapshotIds. Same pattern as
// ImageGridContextMenu.vue and SnapshotsSection.vue.
let _hashCompareRunToken = 0;

watch(() => openGroup.value === "restore", async (isOpen) => {
  if (!isOpen || !props.selectedImageIds.length) {
    return;
  }
  const token = ++_hashCompareRunToken;
  identicalSnapshotIds.value = new Set();
  const pictureIds = props.selectedImageIds;
  const matchedIds = new Set();
  await Promise.all(
    recentSnapshots.value.map(async (cp) => {
      try {
        const body = await hashCompareSnapshot(cp.id, pictureIds);
        // Bail on stale apply - a newer run has superseded this one.
        if (token !== _hashCompareRunToken) return;
        const identicalSet = new Set(body.identical_ids);
        const allIdentical = pictureIds.every((id) => identicalSet.has(id));
        if (allIdentical) {
          matchedIds.add(cp.id);
        }
      } catch (err) {
        // On error, leave the snapshot enabled (conservative).
        console.warn(`Hash-compare failed for snapshot ${cp.id}:`, err);
      }
    }),
  );
  if (token === _hashCompareRunToken) {
    identicalSnapshotIds.value = matchedIds;
  }
});

// Snapshot created_at may arrive as a bare ISO string (treat as UTC, append
// "Z") OR already carry a "Z" / offset suffix. Blindly appending "Z" to the
// latter yields "...+00:00Z" which Date parses as Invalid Date.
function formatSnapshotDate(iso) {
  if (!iso) return "";
  const hasTz = /(Z|[+-]\d{2}:?\d{2})$/.test(iso);
  const d = new Date(hasTz ? iso : iso + "Z");
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleDateString();
}

function handleRestoreFromSnapshot(cpId) {
  const resources = props.selectedImageIds.map((id) => ({
    type: "picture",
    id,
  }));
  snapshotsStore.openRestoreDialog(cpId, resources);
  emit("close");
}

function handleRestoreMore() {
  const resources = props.selectedImageIds.map((id) => ({
    type: "picture",
    id,
  }));
  snapshotsStore.openRestoreDialog(null, resources);
  emit("close");
}

function focusFirst() {
  getMenuItems()[0]?.focus();
}

function containsFocus() {
  return selectionMenuPanelRef.value?.contains(document.activeElement) ?? false;
}

defineExpose({ focusFirst, containsFocus });
</script>

<style scoped>
/* Surface and rows come from styles/context-menu.css (`.ctx-menu`). */
.selection-menu-panel {
  min-width: 160px;
}
</style>
