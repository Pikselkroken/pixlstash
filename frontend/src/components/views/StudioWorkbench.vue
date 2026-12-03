<template>
  <!-- The Workbench (`?section=workbench`): the project's pictures put aside
       to change, along the foot of the screen, and the one picked in the
       strip on the stage as the plate. Change marks are painted on it with
       the lightbox's own mark tools and run through an edit workflow from
       the Change tab; the result stacks with the picture in Media. -->
  <div class="studio-lightbox wb" data-testid="studio-workbench">
    <div class="studio-lightbox__main">
      <div class="studio-toolbar">
        <span class="studio-title">Workbench</span>
        <span class="studio-sub">{{ benchName }} · {{ ids.length }}</span>
        <span class="studio-spacer"></span>
        <template v-if="picked">
          <AppBarButton
            icon="arrow-expand"
            tooltip="Open this picture in the lightbox"
            data-testid="workbench-open-lightbox"
            @click="openInLightbox(picked)"
            >Open in the lightbox</AppBarButton
          >
          <AppBarButton
            icon="tray-remove"
            tooltip="Take it off the Workbench; it stays in the library"
            data-testid="workbench-take-off"
            @click="takeOff(picked)"
            >Take off</AppBarButton
          >
        </template>
      </div>

      <div v-if="picked" class="wb-band">
        <span class="section-label">Plate</span>
        <span class="num">{{ plateSize }}</span>
        <span class="studio-spacer"></span>
        <span v-if="paint.tool.value" class="wb-band-tool">
          {{ toolLabel }} in hand · Esc puts it down
        </span>
      </div>

      <div ref="stageEl" class="wb-stage">
        <div v-if="picked && meta" class="wb-plate" :style="plateStyle">
          <img
            :key="`${picked}-${version}`"
            class="wb-plate-pic"
            :src="plateSrc"
            alt=""
            draggable="false"
            @load="onPlateLoad"
          />
          <PaintLayer v-if="ready" :paint="paint" :dims="dims" />
          <div
            v-if="ready && paint.tool.value"
            class="wb-plate-input"
            :class="`wb-plate-input--${paint.tool.value}`"
            @pointerdown.prevent="onPaintStart"
            @pointermove.prevent="onPaintMove"
            @pointerup.prevent="onPaintEnd"
            @pointercancel.prevent="onPaintCancel"
          ></div>
        </div>
        <div v-else-if="!ids.length" class="studio-empty" data-testid="workbench-empty">
          <v-icon size="32">mdi-wrench-outline</v-icon>
          <p>
            Nothing on this Workbench yet. In Media, select pictures and press
            <kbd class="fm-kbd">W</kbd>, or use the selection pill's
            Workbench.
          </p>
          <AppButton size="sm" @click="addPictures">Add pictures…</AppButton>
        </div>
      </div>

      <!-- The strip: every picture on this Workbench, the one on the stage
           ringed in olive, each with its state. -->
      <div class="wb-strip" role="listbox" aria-label="Workbench pictures">
        <div class="wb-strip-label">
          <span class="section-label">Workbench</span>
          <b class="num">{{ ids.length }}</b>
        </div>
        <div class="wb-strip-tiles">
          <div
            v-for="id in ids"
            :key="id"
            class="wb-tile"
            :class="{ 'wb-tile--on': id === picked }"
            role="option"
            tabindex="0"
            :aria-selected="id === picked ? 'true' : 'false'"
            :aria-label="tileLabel(id)"
            :data-testid="`workbench-tile-${id}`"
            @click="pick(id)"
            @keydown.enter.prevent="pick(id)"
            @keydown.delete.prevent="takeOff(id)"
            @dblclick="openInLightbox(id)"
          >
            <img :src="pictureThumbnailUrl(id, { version })" alt="" loading="lazy" />
            <span v-if="running.has(id)" class="wb-tile-run" aria-hidden="true"
              ><b></b
            ></span>
            <span v-else-if="done.has(id)" class="wb-tile-state" aria-hidden="true">
              <v-icon size="12">mdi-check</v-icon>
            </span>
            <button
              type="button"
              class="wb-tile-off"
              :aria-label="`Take picture ${id} off the Workbench`"
              @click.stop="takeOff(id)"
            >
              <v-icon size="14">mdi-close</v-icon>
            </button>
          </div>
          <button type="button" class="wb-add" @click="addPictures">
            <v-icon size="20">mdi-plus</v-icon>
            Add pictures…
          </button>
        </div>
        <AppButton
          v-if="ids.length"
          size="sm"
          icon-left="broom"
          data-testid="workbench-clear"
          @click="clearBench"
          >Done, clear it</AppButton
        >
      </div>
    </div>

    <AppInspector
      v-model="tab"
      class="wb-inspector"
      label="Workbench picture"
      lightbox
      :open="!!picked"
      :tabs="TABS"
    >
      <div v-if="picked" v-show="tab === 'change'" class="wb-pane wb-pane--change">
        <LightboxEditPanel
          :picture-id="picked"
          :active="tab === 'change'"
          :paint="paint"
          :comfyui-configured="filterStore.comfyuiConfigured"
          @show-picture="onResult"
          @running="onRunning"
        >
          <template #quick-changes>
            <p class="wb-note">
              Turn, upscale and filter the picture on the Adjust tab.
            </p>
          </template>
        </LightboxEditPanel>
      </div>
      <div v-if="picked" v-show="tab === 'adjust'" class="wb-pane">
        <div class="section-label section-label--on-dark wb-sec">Turn</div>
        <div class="wb-row">
          <AppButton
            size="sm"
            on-dark
            icon-left="rotate-left"
            data-testid="workbench-rotate-ccw"
            @click="rotate(ROTATE_CCW)"
            >Left</AppButton
          >
          <AppButton
            size="sm"
            on-dark
            icon-left="rotate-right"
            data-testid="workbench-rotate-cw"
            @click="rotate(ROTATE_CW)"
            >Right</AppButton
          >
        </div>
        <div class="section-label section-label--on-dark wb-sec">Size</div>
        <AppButton
          size="sm"
          block
          on-dark
          icon-left="image-size-select-large"
          @click="upscale.openFor([picked])"
          >Upscale…</AppButton
        >
        <div class="section-label section-label--on-dark wb-sec">Crop and filters</div>
        <p class="wb-note">
          Crop and the image plugins' filters are on the lightbox's Edit tab
          for now.
        </p>
        <AppButton size="sm" block on-dark @click="openInLightbox(picked)"
          >Open in the lightbox</AppButton
        >
      </div>
      <div v-if="picked" v-show="tab === 'info'" class="wb-pane">
        <dl class="wb-kv">
          <dt>Size</dt>
          <dd class="num">{{ plateSize }}</dd>
          <dt>Format</dt>
          <dd>{{ meta?.format?.toUpperCase() || "—" }}</dd>
          <dt>Workbench</dt>
          <dd>{{ benchOf(picked) }}</dd>
        </dl>
        <template v-if="meta?.description">
          <div class="section-label section-label--on-dark wb-sec">Description</div>
          <p class="wb-note">{{ meta.description }}</p>
        </template>
      </div>
    </AppInspector>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import AppInspector from "../widgets/AppInspector.vue";
import LightboxEditPanel from "./LightboxEditPanel.vue";
import PaintLayer from "./PaintLayer.vue";
import { listProjects } from "../../api/projects";
import {
  getPictureMetadata,
  pictureMediaUrl,
  pictureThumbnailUrl,
  rotatePictures,
} from "../../api/pictures";
import { useOpenInLightbox } from "../../composables/useOpenInLightbox";
import { PAINT_TOOLS, usePaintSelection } from "../../composables/usePaintSelection";
import { useFilterStore } from "../../stores/useFilterStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useUpscaleStore } from "../../stores/useUpscaleStore";
import { useWorkbenchStore } from "../../stores/useWorkbenchStore";
import { errorMessage } from "../../utils/apiError";
import { isTypingTarget } from "../../utils/dom";
import { ROTATE_CCW, ROTATE_CW } from "../../utils/rotate";

const TABS = [
  { value: "change", label: "Change", icon: "mdi-auto-fix" },
  { value: "adjust", label: "Adjust", icon: "mdi-tune-variant" },
  { value: "info", label: "Info", icon: "mdi-information-outline" },
];

const router = useRouter();
const workbench = useWorkbenchStore();
const filterStore = useFilterStore();
const upscale = useUpscaleStore();
const noticeStore = useNoticeStore();
const openInLightbox = useOpenInLightbox();

const tab = ref("change");
const ids = computed(() => workbench.pictureIds);
const picked = ref(null);
const meta = ref(null);
// The plate has loaded and its size is known, so marks can be drawn on it.
const ready = ref(false);
// Bumped after a turn, so the plate and the strip load the new file.
const version = ref(0);
// The pictures with an edit still drawing, and those an edit has finished on.
const running = ref(new Set());
const done = ref(new Set());

const projectNames = ref(new Map());
onMounted(async () => {
  if (!workbench.loaded) await workbench.refresh();
  try {
    const list = await listProjects();
    projectNames.value = new Map(
      (Array.isArray(list) ? list : []).map((p) => [p.id, p.name]),
    );
  } catch (e) {
    console.warn("Couldn't read the project names for the Workbench", e);
  }
});

function nameOf(projectId) {
  if (projectId == null) return "No project";
  return projectNames.value.get(projectId) ?? "A project";
}

const benchName = computed(() =>
  workbench.scope === "any" ? "Any project" : nameOf(workbench.scope === "none" ? null : workbench.scope),
);

/** Which Workbenches a picture is on, by project name. */
function benchOf(id) {
  const names = workbench.items
    .filter((item) => item.picture_id === id)
    .map((item) => nameOf(item.project_id));
  return [...new Set(names)].join(", ") || "—";
}

function tileLabel(id) {
  const state = running.value.has(id)
    ? ", drawing"
    : done.value.has(id)
      ? ", done"
      : "";
  return `Picture ${id}${id === picked.value ? ", on the stage" : ""}${state}`;
}

// The stage keeps a picture while there is one: the first, or the next one
// along when the picked one leaves.
watch(
  ids,
  (list, before) => {
    if (list.includes(picked.value)) return;
    const at = before ? before.indexOf(picked.value) : -1;
    picked.value = list[Math.min(Math.max(at, 0), list.length - 1)] ?? null;
  },
  { immediate: true },
);

function pick(id) {
  picked.value = id;
}

watch(
  picked,
  async (id) => {
    meta.value = null;
    ready.value = false;
    if (id == null) return;
    try {
      const read = await getPictureMetadata(id);
      if (picked.value === id) meta.value = read;
    } catch (e) {
      console.error("Couldn't read the Workbench picture", id, e);
      noticeStore.error(
        `Couldn't open that picture. ${errorMessage(e, "Please try again.")}`,
        { key: "workbench-picture" },
      );
    }
  },
  { immediate: true },
);

const plateSrc = computed(() =>
  meta.value
    ? `${pictureMediaUrl(picked.value, meta.value.format || "png")}${version.value ? `?v=${version.value}` : ""}`
    : "",
);

const plateSize = computed(() =>
  meta.value?.width && meta.value?.height
    ? `${meta.value.width} × ${meta.value.height}`
    : "—",
);

// ── The stage: the plate fitted into it, the paint layer over it ──────────
const stageEl = ref(null);
const stageBox = ref({ width: 0, height: 0 });
const natural = ref({ width: 1, height: 1 });
let resizeObserver = null;

onMounted(() => {
  resizeObserver = new ResizeObserver(([entry]) => {
    stageBox.value = {
      width: entry.contentRect.width,
      height: entry.contentRect.height,
    };
  });
  if (stageEl.value) resizeObserver.observe(stageEl.value);
});
onBeforeUnmount(() => resizeObserver?.disconnect());

function onPlateLoad(event) {
  natural.value = {
    width: event.target.naturalWidth || 1,
    height: event.target.naturalHeight || 1,
  };
  ready.value = true;
}

/** The plate's drawn size: the picture's shape, as large as the stage holds. */
const fitted = computed(() => {
  const { width: sw, height: sh } = stageBox.value;
  const { width: nw, height: nh } = natural.value;
  const scale = Math.min(sw / nw, sh / nh, 1) || 0;
  return { width: Math.round(nw * scale), height: Math.round(nh * scale) };
});

const plateStyle = computed(() =>
  ready.value
    ? { width: `${fitted.value.width}px`, height: `${fitted.value.height}px` }
    : { maxWidth: "100%", maxHeight: "100%" },
);

const dims = computed(() => ({
  width: fitted.value.width,
  height: fitted.value.height,
  naturalWidth: natural.value.width,
  naturalHeight: natural.value.height,
  offsetX: 0,
  offsetY: 0,
}));

const paint = usePaintSelection({ pictureId: picked, dims });
const toolLabel = computed(
  () => PAINT_TOOLS.find((t) => t.id === paint.tool.value)?.label ?? "",
);

/** A pointer's place on the plate, as shares of its width and height. */
function platePoint(event) {
  const rect = event.currentTarget.getBoundingClientRect();
  if (!rect.width || !rect.height) return null;
  const clamp = (v) => Math.min(1, Math.max(0, v));
  return {
    x: clamp((event.clientX - rect.left) / rect.width),
    y: clamp((event.clientY - rect.top) / rect.height),
  };
}

function onPaintStart(event) {
  // ponytail: Extend's edges are dragged in the lightbox only; on the stage
  // its side fields on the Change tab set it.
  if (event.button !== 0 || paint.tool.value === "extend") return;
  const at = platePoint(event);
  if (!at) return;
  paint.begin(at, { shift: event.shiftKey, alt: event.altKey });
  event.currentTarget.setPointerCapture?.(event.pointerId);
}

function onPaintMove(event) {
  if (!paint.draft.value) return;
  const at = platePoint(event);
  if (at) paint.move(at);
}

function release(event) {
  const target = event?.currentTarget;
  if (target?.hasPointerCapture?.(event.pointerId)) {
    target.releasePointerCapture(event.pointerId);
  }
}

function onPaintEnd(event) {
  release(event);
  paint.end();
}

function onPaintCancel(event) {
  release(event);
  paint.cancel();
}

const PAINT_KEYS = new Map(PAINT_TOOLS.map((t) => [t.key.toLowerCase(), t.id]));

// The mark tools' keys, Esc to put a tool down and Ctrl+Z to undo, while the
// Change tab is up, nothing is being typed and no menu or dialog is open.
function onKey(event) {
  if (!picked.value || tab.value !== "change" || isTypingTarget(event.target)) return;
  if (document.querySelector(".v-overlay--active")) return;
  if (event.ctrlKey || event.metaKey) {
    if (event.key.toLowerCase() === "z" && paint.hasSelection.value) {
      event.preventDefault();
      if (event.shiftKey) paint.redo();
      else paint.undo();
    }
    return;
  }
  if (event.altKey) return;
  if (event.key === "Escape" && paint.tool.value) {
    event.preventDefault();
    event.stopPropagation();
    paint.setTool(null);
    return;
  }
  const tool = PAINT_KEYS.get(event.key.toLowerCase());
  if (tool && tool !== "crop" && tool !== "extend" && filterStore.comfyuiConfigured) {
    event.preventDefault();
    paint.setTool(tool);
  }
}
window.addEventListener("keydown", onKey);
onBeforeUnmount(() => window.removeEventListener("keydown", onKey));

// ── What the Change tab's run says ────────────────────────────────────────
function onRunning(on) {
  const id = picked.value;
  if (id == null) return;
  const next = new Set(running.value);
  if (on) next.add(id);
  else next.delete(id);
  running.value = next;
}

/** An edit finished: its result is stacked with the plate in Media. */
function onResult() {
  const id = picked.value;
  if (id == null) return;
  done.value = new Set(done.value).add(id);
}

// ── Verbs ─────────────────────────────────────────────────────────────────
function takeOff(id) {
  workbench.remove([id], { tray: false });
}

function clearBench() {
  workbench.clear();
}

function addPictures() {
  router.push({ name: "all-pictures" });
}

async function rotate(direction) {
  const id = picked.value;
  if (id == null) return;
  try {
    await rotatePictures([id], direction);
    paint.clear();
    version.value += 1;
    meta.value = await getPictureMetadata(id, { cacheBuster: version.value });
  } catch (e) {
    console.error("Couldn't turn the Workbench picture", id, direction, e);
    noticeStore.error(
      `Couldn't turn the picture. ${errorMessage(e, "Please try again.")}`,
      { key: "workbench-rotate" },
    );
  }
}
</script>

<style scoped src="./Studio.css"></style>

<style scoped>
.wb {
  --wb-tile: 72px;
}

.wb-band {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  height: var(--toolbar-height);
  padding: 0 var(--space-4);
  border-bottom: 1px solid rgb(var(--v-theme-divider));
  font-size: var(--text-sm);
}

.wb-band-tool {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.7);
}

/* The stage is dark in both themes, as the lightbox's is: a picture is
   judged on it. */
.wb-stage {
  flex: 1;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  margin: var(--space-4) var(--space-5);
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-dark-surface));
  color: rgb(var(--v-theme-on-dark-surface));
  overflow: hidden;
}

.wb-plate {
  position: relative;
  flex: none;
}

.wb-plate-pic {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
  user-select: none;
}

.wb-plate-input {
  position: absolute;
  inset: 0;
  cursor: crosshair;
  touch-action: none;
}

.wb-strip {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  height: calc(var(--wb-tile) + 2 * var(--space-4));
  padding: 0 var(--space-4);
  background: rgb(var(--v-theme-toolbar));
  border-top: 1px solid rgb(var(--v-theme-divider));
}

.wb-strip-label {
  flex: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.wb-strip-label b {
  font-size: var(--text-md);
  font-weight: var(--weight-semibold);
}

.wb-strip-tiles {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  overflow-x: auto;
  padding: var(--space-1);
}

.wb-tile {
  position: relative;
  width: var(--wb-tile);
  height: var(--wb-tile);
  flex: none;
  border-radius: var(--radius-md);
  overflow: hidden;
  background: rgb(var(--v-theme-input-background));
  cursor: pointer;
}

.wb-tile img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.wb-tile--on {
  box-shadow: 0 0 0 2px rgb(var(--v-theme-selected-ink));
}

.wb-tile-state {
  position: absolute;
  right: var(--space-2);
  bottom: var(--space-2);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: var(--tag-h-xs);
  height: var(--tag-h-xs);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-dark-surface), 0.78);
  color: rgb(var(--v-theme-on-dark-surface));
}

/* An edit still drawing: a bar along the foot that moves, not a percentage
   (the run reports progress to the tasks pill). */
.wb-tile-run {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: var(--space-1);
  background: rgba(var(--v-theme-on-dark-surface), 0.2);
  overflow: hidden;
}

.wb-tile-run b {
  display: block;
  width: 40%;
  height: 100%;
  background: rgb(var(--v-theme-selected-ink));
  animation: wb-run 1.2s var(--ease-standard) infinite alternate;
}

@keyframes wb-run {
  from {
    transform: translateX(0);
  }
  to {
    transform: translateX(150%);
  }
}

.wb-tile-off {
  position: absolute;
  right: var(--space-1);
  top: var(--space-1);
  display: none;
  align-items: center;
  justify-content: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-dark-surface), 0.78);
  color: rgb(var(--v-theme-on-dark-surface));
}

.wb-tile:hover .wb-tile-off,
.wb-tile:focus-within .wb-tile-off {
  display: inline-flex;
}

.wb-add {
  width: var(--wb-tile);
  height: var(--wb-tile);
  flex: none;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--space-1);
  border: 1px dashed rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  background: none;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: var(--text-2xs);
  text-align: center;
  cursor: pointer;
}

.wb-inspector {
  width: var(--stats-width);
  flex: none;
}

.wb-pane {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: 0 var(--space-4) var(--space-4);
  min-height: 0;
}

.wb-pane--change {
  flex: 1;
  padding: 0;
}

.wb-sec {
  margin-top: var(--space-3);
}

.wb-row {
  display: flex;
  gap: var(--space-2);
}

.wb-note {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
}

.wb-kv {
  display: grid;
  grid-template-columns: 96px 1fr;
  gap: var(--space-3);
  margin: var(--space-4) 0 0;
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-on-dark-surface));
}

.wb-kv dt {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
}

.wb-kv dd {
  margin: 0;
}

.num {
  font-variant-numeric: tabular-nums;
}
</style>
