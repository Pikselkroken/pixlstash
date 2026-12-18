<template>
  <!-- The lightbox's small map of a zoomed picture (#3880): the whole picture
       with a frame round the part on screen. A click on it, or Z, zooms out.
       When a face is out of view, a button on top goes to it. The face being
       looked at can be pinned: every picture then opens on it. The panel keeps
       its own clicks: through to the canvas they would hide the chrome, or
       close the lightbox from the dark area beside the picture. -->
  <div
    v-if="shown && picture"
    class="zoom-map"
    :class="{ 'zoom-map--wide': wide, 'zoom-map--flash': flashing }"
    role="group"
    aria-label="Where you are in the picture"
    @click.stop
    @dblclick.stop
    @touchstart.stop
    @touchmove.stop
    @touchend.stop
  >
    <!-- On, the whole row is the way off: it says who is pinned. -->
    <AppButton
      v-if="pinned"
      class="zoom-map-pinned"
      variant="ghost"
      size="sm"
      on-dark
      icon-left="pin"
      tooltip="Unpin: the next pictures keep the zoom, not the face"
      aria-pressed="true"
      @click="act('unpin')"
    >
      <span class="zoom-map-pinned-text">{{ pinned }}</span>
      <v-icon size="16">mdi-close</v-icon>
    </AppButton>
    <AppButton
      v-else-if="facing"
      class="zoom-map-pin"
      variant="outline"
      size="sm"
      on-dark
      icon-left="pin-outline"
      tooltip="Show this face like this on every picture you open"
      @click="act('pin', facing.index)"
      >Pin {{ facing.label }}</AppButton
    >
    <div v-if="target" class="zoom-map-faces">
      <AppButton
        v-if="away.length > 1"
        variant="ghost"
        size="sm"
        on-dark
        icon-only
        icon-left="chevron-left"
        tooltip="Previous face"
        @click="step(-1)"
      />
      <AppButton
        class="zoom-map-face"
        variant="secondary"
        size="sm"
        on-dark
        @click="goToFace"
        >Zoom to {{ target.label }}</AppButton
      >
      <AppButton
        v-if="away.length > 1"
        variant="ghost"
        size="sm"
        on-dark
        icon-only
        icon-left="chevron-right"
        tooltip="Next face"
        @click="step(1)"
      />
    </div>
    <button
      v-if="zoomed"
      type="button"
      class="zoom-map-out"
      aria-label="Zoom out to the whole picture"
      aria-keyshortcuts="Z"
      @click="emit('zoom-out')"
    >
      <span v-if="!picture.video" class="zoom-map-picture" :style="mapSize">
        <img :src="picture.src" alt="" draggable="false" />
        <span class="zoom-map-frame" :style="boxStyle(frame)"></span>
        <span
          v-if="target"
          class="zoom-map-target"
          :style="boxStyle(target.box)"
        ></span>
      </span>
      <span class="zoom-map-caption">
        <v-icon size="18">mdi-magnify-minus-outline</v-icon>
        Zoom out
        <kbd aria-hidden="true">Z</kbd>
      </span>
    </button>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { VIcon } from "vuetify/components";
import { cssDurationMs } from "../../utils/dom.js";
import { lookedAt, shareInside } from "../../utils/zoomMath.js";
import AppButton from "./AppButton.vue";

const props = defineProps({
  /** The picture is zoomed in or a face is pinned, with the controls up. */
  shown: { type: Boolean, default: false },
  /** Above fit. Not, while a face is pinned, on a picture without one. */
  zoomed: { type: Boolean, default: true },
  /** What the row says while a face is pinned, or "". */
  pinned: { type: String, default: "" },
  /** What is on the stage: `{id, src, width, height, video}`, or null. Only
   * the shape of `width` × `height` matters here. */
  picture: { type: Object, default: null },
  /** The part of the picture on screen, `{left, top, right, bottom}` as
   * fractions of the picture. */
  frame: { type: Object, required: true },
  /** `[{label, named, box}]`, `box` in the same fractions. Null while the
   * faces, or the names of their people, are still being read. */
  faces: { type: Array, default: null },
  /** The stage's height in px: the panel stays below the ‹ arrow. */
  stageHeight: { type: Number, default: 0 },
});

const emit = defineEmits([
  "zoom-out",
  "zoom-to-face",
  "pin",
  "unpin",
  "focus-lost",
]);

// ── The faces out of view ───────────────────────────────────────────────────
/** A face with less than this share of its box on screen gets a button. */
const FACE_SEEN_SHARE = 0.75;

/** The faces out of view, left to right. */
const away = computed(() =>
  (props.faces ?? [])
    .map((face, index) => ({ ...face, index }))
    .filter((face) => shareInside(face.box, props.frame) < FACE_SEEN_SHARE)
    .sort((a, b) => a.box.left - b.box.left),
);

const area = ({ box }) => (box.right - box.left) * (box.bottom - box.top);

// The face last stepped to or zoomed to, kept for this picture only.
const last = ref(null);

/** The face the button offers: the one stepped to; once that one is on
 * screen, the next along. Before any of that the largest face of a person,
 * or the largest face when nobody is named. */
const target = computed(() => {
  const list = away.value;
  if (last.value) {
    return (
      list.find((face) => face.index === last.value.index) ??
      list.find((face) => face.box.left >= last.value.box.left) ??
      list[0] ??
      null
    );
  }
  return (
    [...list].sort((a, b) => b.named - a.named || area(b) - area(a))[0] ?? null
  );
});

/** The face the reader has zoomed in on, which the pin offers to keep. */
const facing = computed(() =>
  lookedAt(
    (props.faces ?? []).map((face, index) => ({ ...face, index })),
    props.frame,
    props.picture.width / props.picture.height,
  ),
);

function step(by) {
  const list = away.value;
  const at = list.findIndex((face) => face.index === target.value.index);
  last.value = list[(at + by + list.length) % list.length];
}

function goToFace() {
  last.value = target.value;
  return act("zoom-to-face", target.value.index);
}

async function act(event, index) {
  emit(event, index);
  await nextTick();
  // The press may take its own button away, and focus with it.
  if (document.activeElement === document.body) emit("focus-lost");
}

// ── The map ─────────────────────────────────────────────────────────────────
// Wide for a picture with faces, so the button fits; kept while the next
// picture's faces are read, so stepping does not resize it twice.
const wide = ref(false);
watch(
  () => props.faces,
  (faces) => {
    if (faces) wide.value = faces.length > 0;
  },
  { immediate: true },
);

/** Half the ‹ arrow, the gap under the panel and above it, and the panel's
 * own two face rows, caption and padding. */
const PANEL_ROOM_PX = 148;
const MIN_MAP_PX = 48;

const mapSize = computed(() => {
  const { width, height } = props.picture;
  const maxWidth = wide.value ? 232 : 168;
  const maxHeight = Math.min(
    wide.value ? 144 : 126,
    Math.max(MIN_MAP_PX, props.stageHeight / 2 - PANEL_ROOM_PX),
  );
  const scale = Math.min(maxWidth / width, maxHeight / height);
  return {
    width: `${Math.round(width * scale)}px`,
    height: `${Math.round(height * scale)}px`,
  };
});

function boxStyle({ left, top, right, bottom }) {
  return {
    left: `${left * 100}%`,
    top: `${top * 100}%`,
    width: `${(right - left) * 100}%`,
    height: `${(bottom - top) * 100}%`,
  };
}

// ── The flash ───────────────────────────────────────────────────────────────
// Once on landing zoomed in on another picture. Stepping on while it is lit
// does not light it again. A class on a timer, not `animationend`: reduced
// motion lights the border with no animation.
const flashing = ref(false);
let flashTimer = 0;

function endFlash() {
  clearTimeout(flashTimer);
  flashing.value = false;
}

watch(
  () => props.picture?.id,
  (id) => {
    last.value = null;
    if (id == null || !props.shown || flashing.value) return;
    flashing.value = true;
    flashTimer = setTimeout(
      endFlash,
      cssDurationMs(
        getComputedStyle(document.documentElement),
        "--dur-attention",
        500,
      ),
    );
  },
);
watch(
  () => props.shown,
  (shown) => {
    if (!shown) endFlash();
  },
);
onBeforeUnmount(() => clearTimeout(flashTimer));
</script>

<style scoped>
/* Lightbox chrome over a photo, dark in both themes. Its foot is at the top of
   the --space-6 gutter, which is the undo receipt's lane. */
.zoom-map {
  position: absolute;
  left: var(--space-4);
  bottom: var(--space-6);
  z-index: var(--z-raised);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  box-sizing: border-box;
  padding: var(--space-2);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.2);
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-dark-surface), 0.94);
  color: rgb(var(--v-theme-on-dark-surface));
  box-shadow: var(--elevation-4);
  font-size: var(--text-sm);
  cursor: default;
}

/* The widest map, 232px, with the padding and the border. */
.zoom-map--wide {
  width: 242px;
}

.zoom-map-faces {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.zoom-map-face {
  flex: 1;
  min-width: 0;
  padding: 0 var(--space-2);
}

.zoom-map-pin,
.zoom-map-pinned {
  justify-content: flex-start;
  min-width: 0;
  padding: 0 var(--space-2);
}

.zoom-map-face :deep(.app-btn__label),
.zoom-map-pin :deep(.app-btn__label) {
  overflow: hidden;
  text-overflow: ellipsis;
}

/* On is olive, as every selected thing is; the words stay the ink. */
.zoom-map-pinned {
  border-color: rgb(var(--v-theme-dark-surface-primary));
  background: rgba(var(--v-theme-dark-surface-primary), 0.2);
  color: rgb(var(--v-theme-on-dark-surface));
}

.zoom-map-pinned :deep(.app-btn__label) {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.zoom-map-pinned-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: left;
}

.zoom-map-out {
  display: block;
  width: 100%;
  border-radius: var(--radius-sm);
  cursor: pointer;
}

.zoom-map-out:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}

.zoom-map-picture {
  display: block;
  position: relative;
  overflow: hidden;
  margin: 0 auto;
  border-radius: var(--radius-sm);
}

.zoom-map-picture img {
  display: block;
  width: 100%;
  height: 100%;
}

/* The part on screen. The spread shades the rest of the picture. */
.zoom-map-frame {
  position: absolute;
  box-sizing: border-box;
  border: 2px solid rgb(var(--v-theme-on-dark-surface));
  border-radius: var(--radius-sm);
  box-shadow: 0 0 0 400px var(--scrim-drawer);
}

/* The face the button goes to: teal, the hue that identifies. */
.zoom-map-target {
  position: absolute;
  box-sizing: border-box;
  min-width: 10px;
  min-height: 10px;
  border: 2px solid rgb(var(--v-theme-dark-surface-tertiary));
  border-radius: var(--radius-sm);
}

.zoom-map-caption {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
  padding: 0 var(--space-2);
  font-weight: var(--weight-medium);
  white-space: nowrap;
}

.zoom-map-caption kbd {
  margin-left: auto;
  padding: var(--kbd-pad-tight);
  border-color: rgba(var(--v-theme-on-dark-surface), 0.35);
  background: none;
}

.zoom-map--flash {
  animation: zoom-map-flash var(--dur-attention) var(--ease-decelerate);
}

.zoom-map--flash .zoom-map-frame {
  animation: zoom-map-flash-frame var(--dur-attention) var(--ease-decelerate);
}

@keyframes zoom-map-flash {
  0%,
  45% {
    border-color: rgb(var(--v-theme-on-dark-surface));
    box-shadow:
      0 0 0 2px rgb(var(--v-theme-on-dark-surface)),
      0 0 24px 4px rgba(var(--v-theme-on-dark-surface), 0.8);
  }
}

@keyframes zoom-map-flash-frame {
  0%,
  45% {
    border-width: 4px;
  }
}

/* Lit and then out, with no fade. */
@media (prefers-reduced-motion: reduce) {
  .zoom-map--flash {
    animation: none;
    border-color: rgb(var(--v-theme-on-dark-surface));
    box-shadow:
      0 0 0 2px rgb(var(--v-theme-on-dark-surface)),
      0 0 24px 4px rgba(var(--v-theme-on-dark-surface), 0.8);
  }

  .zoom-map--flash .zoom-map-frame {
    animation: none;
    border-width: 4px;
  }
}
</style>
