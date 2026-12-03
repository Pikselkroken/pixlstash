<script setup>
/**
 * The Workbench docked along the foot of the Studio, under whichever section
 * is open: never a destination, so pictures put aside stay in view while a
 * scene's takes land on it. The Studio sidebar's Workbench row opens and
 * closes it (`useWorkbenchStore().docked`); its top edge drags its height.
 *
 * Deliberately small: one tile size, no captions, stars, sort or filters.
 * Click selects (Ctrl adds), double-click opens the Lightbox over the bench's
 * set, × or W (or Delete) takes off. A take that arrived on its own wears the
 * amber "new" dot until it is clicked or opened.
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import AppButton from "../widgets/AppButton.vue";
import PicturePicker from "../widgets/PicturePicker.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { pictureThumbnailUrl } from "../../api/pictures";
import { NOT_IN_PROJECT_QUERY } from "../../stores/useViewStore";
import {
  DOCK_HEIGHT_MAX,
  DOCK_HEIGHT_MIN,
  WORKBENCH_KEY,
  clampDockHeight,
  useWorkbenchStore,
} from "../../stores/useWorkbenchStore";
import { errorMessage } from "../../utils/apiError";
import { useNoticeStore } from "../../stores/useNoticeStore";

const route = useRoute();
const router = useRouter();
const workbench = useWorkbenchStore();
const noticeStore = useNoticeStore();
if (!workbench.loaded) workbench.refresh();
// A session reset empties the store under an open dock: read it again.
watch(
  () => workbench.loaded,
  (loaded) => {
    if (!loaded) workbench.refresh();
  },
);

const pickerOpen = ref(false);
const selected = ref([]);
const ids = computed(() => workbench.pictureIds);

// A picture taken off (here, or by W elsewhere) leaves the selection.
watch(ids, (now) => {
  const on = new Set(now);
  selected.value = selected.value.filter((id) => on.has(id));
});

function isSelected(id) {
  return selected.value.includes(id);
}

function pick(id, event) {
  workbench.seen(id);
  if (event.ctrlKey || event.metaKey) {
    selected.value = isSelected(id)
      ? selected.value.filter((x) => x !== id)
      : [...selected.value, id];
  } else {
    selected.value = [id];
  }
}

/** The bench's set in Media's grid, with the picture's Lightbox over it. */
async function open(id) {
  workbench.seen(id);
  try {
    const setId = await workbench.ensureSet();
    if (setId == null) return;
    const scope = workbench.scope;
    const query = { overlay: String(id), from: route.fullPath };
    router.push(
      typeof scope === "number"
        ? {
            name: "project-set",
            params: { projectId: String(scope), id: String(setId) },
            query,
          }
        : {
            name: "set",
            params: { id: String(setId) },
            query: scope === "none" ? { ...query, project: NOT_IN_PROJECT_QUERY } : query,
          },
    );
  } catch (e) {
    console.error("Couldn't open a Workbench picture", workbench.scope, id, e);
    noticeStore.error(
      `Couldn't open that picture. ${errorMessage(e, "Please try again.")}`,
      { key: "workbench-open" },
    );
  }
}

/** Off the bench: the selection when the picture is in it, else that one. */
function takeOff(id) {
  workbench.remove(isSelected(id) ? selected.value : [id]);
}

function onTileKey(id, event) {
  const key = String(event.key).toLowerCase();
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  if (key === WORKBENCH_KEY || key === "delete" || key === "backspace") {
    event.preventDefault();
    event.stopPropagation();
    takeOff(id);
  } else if (key === "enter") {
    event.preventDefault();
    open(id);
  } else if (key === " ") {
    event.preventDefault();
    pick(id, event);
  }
}

async function onPicked(picture) {
  pickerOpen.value = false;
  const id = picture?.id ?? picture;
  if (id != null) await workbench.add([id]);
}

// ── the height ─────────────────────────────────────────────────────────────
// Dragging the top edge up makes the dock taller; it commits once on release.
const dragHeight = ref(null);
const height = computed(() => dragHeight.value ?? workbench.dockHeight);
let startY = 0;
let startHeight = 0;

function onMove(event) {
  dragHeight.value = clampDockHeight(startHeight - (event.clientY - startY));
}

function onEnd() {
  window.removeEventListener("pointermove", onMove);
  window.removeEventListener("pointerup", onEnd);
  window.removeEventListener("pointercancel", onEnd);
  document.body.style.cursor = "";
  document.body.style.userSelect = "";
  if (dragHeight.value != null) {
    workbench.dockHeight = dragHeight.value;
    dragHeight.value = null;
  }
}

function onGrip(event) {
  if (event.button !== 0) return;
  event.preventDefault();
  startY = event.clientY;
  startHeight = workbench.dockHeight;
  dragHeight.value = startHeight;
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onEnd);
  window.addEventListener("pointercancel", onEnd);
  document.body.style.cursor = "ns-resize";
  document.body.style.userSelect = "none";
}

function onGripKey(event) {
  const step = event.shiftKey ? 48 : 16;
  const by = { ArrowUp: step, ArrowDown: -step }[event.key];
  if (!by) return;
  event.preventDefault();
  workbench.dockHeight = clampDockHeight(workbench.dockHeight + by);
}

onBeforeUnmount(() => {
  if (dragHeight.value != null) onEnd();
});
</script>

<template>
  <section
    class="wb-dock"
    :style="{ height: `${height}px` }"
    aria-label="Workbench"
    data-testid="workbench-dock"
  >
    <div
      class="wb-dock__grip"
      role="separator"
      aria-orientation="horizontal"
      aria-label="Resize the Workbench"
      :aria-valuenow="height"
      :aria-valuemin="DOCK_HEIGHT_MIN"
      :aria-valuemax="DOCK_HEIGHT_MAX"
      tabindex="0"
      data-testid="workbench-dock-grip"
      @pointerdown="onGrip"
      @keydown="onGripKey"
    >
      <Tooltip text="Drag to resize the Workbench" activator="parent" />
    </div>
    <div class="wb-dock__bar">
      <v-icon size="16" aria-hidden="true">mdi-wrench-outline</v-icon>
      <span class="section-label wb-dock__label">Workbench</span>
      <span class="wb-dock__count">{{ ids.length }}</span>
      <span v-if="workbench.news" class="wb-dock__news" data-testid="workbench-dock-news"
        >· {{ workbench.news }}</span
      >
      <span class="wb-dock__spacer"></span>
      <AppButton
        variant="ghost"
        icon-left="image-plus-outline"
        data-testid="workbench-dock-add"
        @click="pickerOpen = true"
        >Add pictures…</AppButton
      >
      <AppButton
        variant="ghost"
        icon-left="chevron-down"
        icon-only
        tooltip="Close the Workbench"
        data-testid="workbench-dock-close"
        @click="workbench.docked = false"
      />
    </div>
    <div class="wb-dock__tiles" role="listbox" aria-label="Workbench" aria-multiselectable="true">
      <div
        v-for="id in ids"
        :key="id"
        class="wb-dock__tile"
        :class="{ 'wb-dock__tile--on': isSelected(id) }"
        role="option"
        tabindex="0"
        :aria-selected="isSelected(id) ? 'true' : 'false'"
        :aria-label="`Picture ${id}${workbench.fresh.has(id) ? ', new' : ''}`"
        :data-testid="`workbench-dock-${id}`"
        @click="pick(id, $event)"
        @dblclick="open(id)"
        @keydown="onTileKey(id, $event)"
      >
        <img :src="pictureThumbnailUrl(id)" alt="" loading="lazy" draggable="false" />
        <span
          v-if="workbench.fresh.has(id)"
          class="wb-dock__new"
          aria-hidden="true"
          :data-testid="`workbench-dock-new-${id}`"
        ></span>
        <button
          type="button"
          class="wb-dock__off"
          tabindex="-1"
          :aria-label="`Take picture ${id} off the Workbench`"
          :data-testid="`workbench-dock-off-${id}`"
          @click.stop="takeOff(id)"
          @dblclick.stop
        >
          <v-icon size="14">mdi-close</v-icon>
          <Tooltip text="Take off the Workbench (W)" activator="parent" />
        </button>
      </div>
      <button
        type="button"
        class="wb-dock__tile wb-dock__more"
        aria-label="Add pictures to the Workbench"
        data-testid="workbench-dock-more"
        @click="pickerOpen = true"
      >
        <v-icon size="22">mdi-plus</v-icon>
      </button>
      <p v-if="workbench.loaded && !ids.length" class="wb-dock__empty">
        Nothing on the Workbench yet. Press <kbd class="fm-kbd">W</kbd> on a picture, or
        shoot a scene: its takes land here.
      </p>
    </div>
    <PicturePicker
      v-if="pickerOpen"
      open
      subtitle="for the Workbench"
      :project="typeof workbench.scope === 'number' ? workbench.scope : null"
      @close="pickerOpen = false"
      @pick="onPicked"
    />
  </section>
</template>

<style scoped>
/* A band on the chrome under the section, its bar in the toolbar's voice. */
.wb-dock {
  /* The design's fixed tile, about the lightbox shelf's size; no slider. */
  --wb-dock-tile: 88px;
  position: relative;
  flex: none;
  display: flex;
  flex-direction: column;
  min-height: 0;
  /* However tall it was dragged, the section above keeps some room. */
  max-height: 70%;
  background: rgb(var(--v-theme-toolbar));
  border-top: 1px solid rgb(var(--v-theme-divider));
}

/* Over the top rule, drawn as the sidebar's resize handle is. */
.wb-dock__grip {
  position: absolute;
  top: -3px;
  left: 0;
  right: 0;
  height: 6px;
  z-index: var(--z-raised);
  cursor: ns-resize;
  touch-action: none;
  transition: background var(--dur-1) var(--ease-standard);
}

.wb-dock__grip:hover {
  background: var(--hover-wash);
}

.wb-dock__grip:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}

.wb-dock__bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  height: var(--toolbar-height);
  padding: 0 var(--space-3) 0 var(--space-5);
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}

.wb-dock__count,
.wb-dock__news {
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.wb-dock__news {
  font-size: var(--text-xs);
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.wb-dock__spacer {
  flex: 1;
}

.wb-dock__tiles {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-wrap: wrap;
  align-content: flex-start;
  gap: var(--space-2);
  padding: var(--space-4) var(--space-5);
}

.wb-dock__tile {
  position: relative;
  flex: none;
  width: var(--wb-dock-tile);
  aspect-ratio: 1;
  padding: 0;
  border: 0;
  border-radius: var(--radius-md);
  overflow: hidden;
  background: rgba(var(--v-theme-on-surface), 0.08);
  cursor: pointer;
}

.wb-dock__tile img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
  object-position: top center;
}

.wb-dock__tile:hover {
  box-shadow: 0 0 0 1px var(--track-ring);
}

.wb-dock__tile:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: 1px;
}

/* Selected: the grid's olive ring and wash. */
.wb-dock__tile--on,
.wb-dock__tile--on:hover {
  box-shadow: 0 0 0 2px var(--active-bar);
}

.wb-dock__tile--on::after {
  content: "";
  position: absolute;
  inset: 0;
  background: var(--active-wash);
  pointer-events: none;
}

/* Arrived on its own: the title bar's amber attention dot. */
.wb-dock__new {
  position: absolute;
  top: var(--space-2);
  right: var(--space-2);
  z-index: var(--z-raised);
  width: var(--badge-size-dot);
  height: var(--badge-size-dot);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-accent));
}

.wb-dock__off {
  position: absolute;
  top: var(--space-2);
  right: var(--space-2);
  z-index: var(--z-raised);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-1);
  border-radius: var(--radius-pill);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-dark-surface));
  opacity: 0;
  transition: opacity var(--dur-1) var(--ease-standard);
}

.wb-dock__tile:hover .wb-dock__off,
.wb-dock__tile:focus-within .wb-dock__off {
  opacity: 1;
}

.wb-dock__more {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  border: 1px dashed rgb(var(--v-theme-divider));
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.wb-dock__empty {
  align-self: center;
  margin: 0;
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
</style>
