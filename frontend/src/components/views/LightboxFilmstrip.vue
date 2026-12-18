<template>
  <!-- A band under the stage (#2163): the neighbouring pictures at their own
       aspect ratios, the one on screen ringed in olive and the rest dimmed. -->
  <div
    class="lightbox-rail"
    :class="{ hidden: hidden, 'lightbox-rail--ratings': ratings }"
  >
    <!-- On a video, the switch between the set's pictures and the clip
         (#2147); the clip's frames then stand in for the thumbs, which stay
         mounted so the strip keeps its place. -->
    <div v-if="$slots.lead || !$slots.clip" class="filmstrip-lead">
      <slot name="lead" />
      <!-- The switch for the stars and hearts under the pictures (#3826).
           Gone with the pictures while a clip's frames stand in for them. -->
      <AppBarButton
        v-if="!$slots.clip"
        class="filmstrip-ratings-btn"
        icon="star-outline"
        on-dark
        tooltip="Ratings under the pictures"
        tooltip-location="top"
        :active="ratings"
        :aria-pressed="ratings ? 'true' : 'false'"
        @click.stop="emit('toggle-ratings')"
      />
      <span class="filmstrip-lead-sep" aria-hidden="true"></span>
    </div>
    <div v-if="$slots.clip" class="filmstrip-clip">
      <slot name="clip" />
    </div>
    <div
      v-show="!$slots.clip"
      ref="viewportRef"
      class="filmstrip-viewport"
      :class="{ 'filmstrip-viewport--dragging': dragging }"
      role="group"
      aria-label="Filmstrip"
      @scroll.passive="onViewportScroll"
      @wheel="onViewportWheel"
      @keydown="onViewportKeydown"
      @pointerdown="onViewportPointerDown"
      @pointermove="onViewportPointerMove"
      @pointerup="endDrag"
      @pointercancel="endDrag"
      @lostpointercapture="endDrag"
      @click.capture="onViewportClickCapture"
    >
      <div class="filmstrip-sizer" :style="{ width: `${totalWidth}px` }">
        <!-- No enter/leave transitions: Vue keeps a leaving thumb in the DOM
             for two frames even with no CSS. Moves (stack reorder) still
             animate. -->
        <transition-group
          name="filmstrip-slide"
          tag="div"
          :css="false"
          class="filmstrip-list"
        >
          <!-- A thumb holds the picture's button and, beside it, the rating
               lane's and the stack bar's own buttons: no control inside
               another, so Tab reaches each one and Enter presses it. A press
               anywhere else on the thumb is the picture's, as before. -->
          <div
            v-for="item in items"
            :key="item.id ? `filmstrip-${item.id}` : `filmstrip-${item.index}`"
            :class="[
              'filmstrip-thumb',
              {
                'filmstrip-thumb--active': item.isActive,
                'filmstrip-thumb--picked': isPicked(item),
                'filmstrip-thumb--rating': ratingItem?.id === item.id,
              },
            ]"
            :style="slotStyle(item.index)"
            @click.stop="onThumbClick(item, $event)"
            @contextmenu.prevent.stop="emit('context-menu', item, $event)"
            @pointerenter="onThumbPoint(item, $event)"
            @pointerleave="onThumbPoint(null, $event)"
          >
            <button
              type="button"
              class="filmstrip-picture"
              :aria-label="pictureGridLabel(item, { video: item.isVideo })"
              :aria-current="item.isActive ? 'true' : undefined"
              :aria-pressed="
                pickedIds.length ? String(isPicked(item)) : undefined
              "
            >
              <Tooltip
                :text="item.description || 'Image'"
                activator="parent"
                :describe="false"
              />
              <div class="filmstrip-thumb-tile" :style="item.stackTileStyle">
                <img
                  v-if="item.thumbSrc && !isThumbBroken(item)"
                  class="filmstrip-thumb-image"
                  :src="item.thumbSrc"
                  alt=""
                  decoding="async"
                  draggable="false"
                  @error="onThumbError(item)"
                />
                <div v-else class="filmstrip-thumb-placeholder">
                  <v-icon :size="isThumbBroken(item) ? 22 : 18">
                    {{
                      isThumbBroken(item)
                        ? "mdi-image-broken-variant"
                        : item.isVideo
                          ? "mdi-video"
                          : "mdi-image"
                    }}
                  </v-icon>
                </div>
              </div>
              <div
                v-if="isPicked(item)"
                class="filmstrip-badge filmstrip-badge--pick"
                aria-hidden="true"
              >
                {{ pickNumber(item) }}
              </div>
              <div
                v-if="item.stackBadgeVisible && item.thumbSrc && item.isStackLead"
                class="filmstrip-badge filmstrip-badge--top-left"
                @click.stop="emit('toggle-expand', item)"
                @mouseenter.stop="emit('prefetch', item)"
              >
                <Tooltip :text="item.stackBadgeTitle" activator="parent" />
                <v-icon size="12" :style="item.stackIconStyle">mdi-layers</v-icon>
              </div>
              <div
                v-if="item.problemBadgeVisible"
                class="filmstrip-badge filmstrip-badge--top-right"
              >
                <Tooltip :text="item.problemTitle" activator="parent" />
                <v-icon size="12" color="dark-surface-error"
                  >mdi-emoticon-sad-outline</v-icon
                >
              </div>
            </button>
            <!-- The rating lane: the room under the picture, shared with the
                 stack colour, where a chip keeps the amber legible. Bare SVG
                 and not `v-icon`, as it is drawn under every thumb. A press
                 with a modifier is the thumb's own pick. -->
            <div v-if="ratings" class="filmstrip-lane">
              <span
                class="filmstrip-lane-marks"
                :class="{ 'filmstrip-lane-marks--chip': item.onStackMat }"
              >
                <button
                  type="button"
                  class="filmstrip-rate"
                  :class="{ 'filmstrip-rate--locked': item.ratingLock }"
                  :aria-label="rateLabel(item)"
                  :aria-disabled="item.ratingLock ? 'true' : undefined"
                  @click.exact.stop="toggleRateRow(item, $event)"
                >
                  <Tooltip
                    :text="rateLabel(item)"
                    activator="parent"
                    :describe="false"
                  />
                  <b v-if="item.rating">{{ item.rating }}</b>
                  <svg width="12" height="12" viewBox="0 0 24 24">
                    <path
                      class="filmstrip-star"
                      :class="{ 'filmstrip-star--on': item.rating }"
                      :d="STAR_PATH"
                    />
                  </svg>
                </button>
                <button
                  v-if="favouritable"
                  type="button"
                  class="filmstrip-fav"
                  :class="{ 'filmstrip-fav--on': item.favourite }"
                  :aria-label="item.favourite ? 'Unfavourite' : 'Favourite'"
                  :aria-pressed="item.favourite ? 'true' : 'false'"
                  @click.exact.stop="emit('toggle-favourite', item)"
                >
                  <Tooltip
                    :text="item.favourite ? 'Unfavourite' : 'Favourite'"
                    activator="parent"
                    :describe="false"
                  />
                  <svg width="11" height="11" viewBox="0 0 24 24">
                    <path
                      :d="item.favourite ? HEART_PATH : HEART_OUTLINE_PATH"
                    />
                  </svg>
                </button>
              </span>
            </div>
            <!-- Move earlier / Make cover / Move later on a picture of a stack
                 opened here. -->
            <div
              v-if="item.stackPlace && !readOnly"
              class="filmstrip-stack-bar"
              role="group"
              aria-label="Stack order"
            >
              <button
                v-for="handle in stackHandles(item.stackPlace)"
                :key="handle.where"
                type="button"
                class="filmstrip-stack-btn"
                :class="{
                  'filmstrip-stack-btn--cover': handle.where === 'cover',
                  'filmstrip-stack-btn--disabled': handle.disabled,
                  'filmstrip-stack-btn--is-cover': handle.isCover,
                }"
                :aria-label="handle.label"
                :aria-disabled="
                  handle.disabled || handle.isCover ? 'true' : undefined
                "
                @click.stop="
                  !handle.disabled &&
                  !handle.isCover &&
                  emit('stack-move', item, handle.where)
                "
              >
                <Tooltip :text="handle.label" activator="parent" />
                <v-icon size="14">{{ handle.icon }}</v-icon>
              </button>
            </div>
          </div>
        </transition-group>
        <!-- The full-size stars a press on a thumb's rating opens. Beside
             the thumbs and not in one, so it is no thumb's control. -->
        <div
          v-if="ratingItem"
          ref="rateRowRef"
          class="filmstrip-rate-row"
          :style="{ left: `${rateRowLeft}px` }"
          @keydown="onRateRowKeydown"
        >
          <StarRatingOverlay
            :score="ratingItem.rating"
            icon-size="18"
            @set-score="rateAndClose"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import {
  computed,
  nextTick,
  onMounted,
  onUnmounted,
  reactive,
  ref,
  watch,
} from "vue";
import AppBarButton from "../widgets/AppBarButton.vue";
import StarRatingOverlay from "../widgets/StarRatingOverlay.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { pictureGridLabel } from "../../utils/gridAccessibility.js";
import {
  COVER,
  COVER_OUTLINE,
  HEART,
  HEART_OUTLINE,
  STAR,
  iconPath,
} from "../../utils/iconPaths";

const STAR_PATH = iconPath(STAR);
const HEART_PATH = iconPath(HEART);
const HEART_OUTLINE_PATH = iconPath(HEART_OUTLINE);

const props = defineProps({
  // The thumbs to draw: a window of the strip, each carrying its `index`.
  items: { type: Array, default: () => [] },
  // Every thumb's left edge and width in px, for the whole strip and not just
  // the window, so the strip scrolls natively over its full length.
  offsets: { type: Array, default: () => [] },
  widths: { type: Array, default: () => [] },
  hidden: { type: Boolean, default: false },
  readOnly: { type: Boolean, default: false },
  // Ids Ctrl/Cmd- or Shift-clicked, in the order picked: what the right-click
  // menu acts on when it is opened on one of them.
  pickedIds: { type: Array, default: () => [] },
  // The rating lane under the pictures: each thumb's stars and heart, from its
  // item's `rating`, `ratingLock` (why it cannot be rated, or "") and
  // `favourite`. Off, the pictures sit centred in the band.
  ratings: { type: Boolean, default: false },
  // Whether the lane has hearts: a guest and the Scrapheap have none.
  favouritable: { type: Boolean, default: false },
});

const emit = defineEmits([
  "select",
  "toggle-expand",
  "prefetch",
  "visible-range",
  "stack-move",
  "toggle-ratings",
  "set-score",
  "toggle-favourite",
  "pick",
  "pick-range",
  "context-menu",
  "point",
]);

// The thumb the pointer is on, or null as it leaves one: the picture a click
// would open. A finger has no resting place to say so from.
function onThumbPoint(item, event) {
  if (event.pointerType !== "touch") emit("point", item);
}

function isPicked(item) {
  return item.id != null && props.pickedIds.includes(String(item.id));
}

// 1, 2, 3…: the order the picks were made in.
function pickNumber(item) {
  const at = props.pickedIds.indexOf(String(item.id));
  return at === -1 ? "" : String(at + 1);
}

// Ctrl or Cmd picks a thumb, Shift picks the run up to it; a plain click goes
// to it.
function onThumbClick(item, event) {
  if (event.shiftKey) emit("pick-range", item);
  else if (event.ctrlKey || event.metaKey) emit("pick", item);
  else emit("select", item.index);
}

function rateLabel(item) {
  if (item.ratingLock) return item.ratingLock;
  return item.rating
    ? `Rated ${item.rating} - click to change`
    : "Click to rate";
}

// The thumb whose full-size stars are open, by id: the items are rebuilt as
// the strip scrolls and as a rating lands.
const ratingId = ref(null);
const rateRowRef = ref(null);
const rateRowLeft = ref(0);
const ratingItem = computed(() =>
  ratingId.value === null || !props.ratings
    ? null
    : props.items.find((item) => item.id === ratingId.value) || null,
);

// The thumb's star that opened the row from the keyboard: the focus goes
// back to it when the row shuts from inside.
let rateOpener = null;

function closeRateRow() {
  ratingId.value = null;
}

// Shut the row; if the focus was in it, hand it back to the star that opened
// it rather than lose it to the page.
function closeRateRowFromInside() {
  const row = rateRowRef.value;
  const hadFocus = !!row && row.contains(document.activeElement);
  closeRateRow();
  if (hadFocus && rateOpener?.isConnected) rateOpener.focus();
}

async function toggleRateRow(item, event) {
  if (item.ratingLock) return;
  ratingId.value = ratingId.value === item.id ? null : item.id;
  if (ratingId.value === null) return;
  // Enter on the star (a click with no pointer) carries the focus into the
  // row, onto the star for the rating it has now.
  const fromKeyboard = event?.detail === 0;
  rateOpener = fromKeyboard ? event.currentTarget : null;
  rateRowLeft.value = props.offsets[item.index] ?? 0;
  await nextTick();
  // Wider than a narrow thumb, so one at the strip's right edge slides back
  // into view. A short strip is centred, which moves its origin.
  const el = viewportRef.value;
  const row = rateRowRef.value;
  if (!el || !row) return;
  const origin = Math.max(0, (el.clientWidth - totalWidth.value) / 2);
  const viewLeft = el.scrollLeft - origin;
  const max = viewLeft + el.clientWidth - row.offsetWidth;
  rateRowLeft.value = Math.max(viewLeft, Math.min(rateRowLeft.value, max));
  if (!fromKeyboard) return;
  // Once the row is in view, and with no scroll of the browser's own to the
  // star: a scroll of the strip shuts the row.
  await nextTick();
  const stars = row.querySelectorAll("button, [tabindex='0']");
  if (!stars.length) return;
  const at = Math.min(Math.max((item.rating || 1) - 1, 0), stars.length - 1);
  stars[at].focus({ preventScroll: true });
}

function rateAndClose(n) {
  emit("set-score", ratingItem.value, n);
  closeRateRowFromInside();
}

// Open, a press anywhere else shuts it, and so does Escape, which must not
// also close the lightbox: hence the capture.
function onRatePress(event) {
  if (event.target?.closest?.(".filmstrip-rate, .filmstrip-rate-row")) return;
  closeRateRow();
}
function onRateKeydown(event) {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  closeRateRowFromInside();
}
// The full-size stars are icons that Vuetify makes focusable but gives no
// key, so Enter and Space press the one the focus is on. A real button
// presses itself. Stopped here, so Space does not also hide the lightbox's
// controls.
function onRateRowKeydown(event) {
  if (event.key !== "Enter" && event.key !== " ") return;
  const star = event.target;
  if (!(star instanceof Element) || star.tagName === "BUTTON") return;
  if (star.getAttribute("role") !== "button") return;
  event.preventDefault();
  event.stopPropagation();
  star.click();
}
function listenWhileRating(on) {
  const change = on ? "addEventListener" : "removeEventListener";
  window[change]("pointerdown", onRatePress, true);
  window[change]("keydown", onRateKeydown, true);
}
watch(
  () => ratingItem.value !== null,
  (open) => {
    listenWhileRating(open);
    // Its thumb left the strip, or the lane was switched off.
    if (!open) closeRateRow();
  },
);
onUnmounted(() => listenWhileRating(false));

function stackHandles(place) {
  const isCover = place.position === 0;
  const last = place.position >= place.count - 1;
  return [
    {
      where: "earlier",
      label: "Move earlier",
      icon: "mdi-arrow-left",
      disabled: isCover,
    },
    {
      where: "cover",
      label: isCover ? "This is the cover" : "Make this the cover",
      icon: isCover ? COVER : COVER_OUTLINE,
      isCover,
    },
    {
      where: "later",
      label: "Move later",
      icon: "mdi-arrow-right",
      disabled: last,
    },
  ];
}

// Thumbs whose <img> fired @error (e.g. an undecodable source, #585): show a
// centered broken-image icon instead of the browser's alt-text rendering.
const failedThumbKeys = reactive(new Set());

function thumbKey(item) {
  return item.id ?? `idx-${item.index}`;
}

function onThumbError(item) {
  failedThumbKeys.add(thumbKey(item));
}

function isThumbBroken(item) {
  return failedThumbKeys.has(thumbKey(item));
}

const viewportRef = ref(null);
defineExpose({ reveal });

const totalWidth = computed(() => {
  const n = props.offsets.length;
  return n ? props.offsets[n - 1] + (props.widths[n - 1] || 0) : 0;
});

function slotStyle(index) {
  return {
    left: `${props.offsets[index] ?? 0}px`,
    width: `${props.widths[index] ?? 0}px`,
  };
}

/** The last thumb whose left edge is at or before `x`. */
function indexAt(x) {
  const offsets = props.offsets;
  let lo = 0;
  let hi = offsets.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (offsets[mid] <= x) lo = mid;
    else hi = mid - 1;
  }
  return Math.max(0, lo);
}

// Scrolled natively, as the grid is: the parent draws the thumbs around the
// range reported here.
function onViewportScroll() {
  closeRateRow();
  const el = viewportRef.value;
  if (!el || !props.offsets.length) return;
  emit("visible-range", {
    first: indexAt(el.scrollLeft),
    last: indexAt(el.scrollLeft + el.clientWidth),
  });
}

// The strip widens when the rail shuts or the window grows, with no scroll to
// say so: report the range again, or the far end is drawn blank. Observing
// also reports once on mount.
let viewportObserver = null;
onMounted(() => {
  if (typeof ResizeObserver === "undefined" || !viewportRef.value) return;
  viewportObserver = new ResizeObserver(() => onViewportScroll());
  viewportObserver.observe(viewportRef.value);
});
onUnmounted(() => viewportObserver?.disconnect());

// A mouse wheel turns vertically; across a horizontal strip it should move
// the strip. A trackpad's own sideways swipe is left alone.
const WHEEL_LINE_PX = 40;
function onViewportWheel(event) {
  const el = viewportRef.value;
  if (!el || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
  event.preventDefault();
  // Lines (Firefox's wheel) and pages are not pixels.
  const unit =
    event.deltaMode === 1 ? WHEEL_LINE_PX : event.deltaMode === 2 ? el.clientWidth : 1;
  el.scrollLeft += event.deltaY * unit;
}

// A mouse drags the strip along (a touch pans it natively). Past a few pixels
// it is a pan, not a click, so the thumb it started on is not opened.
const DRAG_START_PX = 4;
const dragging = ref(false);
let drag = null;
let panned = false;

function onViewportPointerDown(event) {
  panned = false;
  if (event.pointerType !== "mouse" || event.button !== 0) return;
  drag = {
    pointerId: event.pointerId,
    x: event.clientX,
    left: viewportRef.value.scrollLeft,
  };
  // Any release ends it, also one outside the strip before the pan took the
  // pointer; otherwise a later press elsewhere would pan from this origin.
  window.addEventListener("pointerup", endDrag);
  window.addEventListener("pointercancel", endDrag);
}

function onViewportPointerMove(event) {
  if (!drag || event.pointerId !== drag.pointerId) return;
  const el = viewportRef.value;
  const dx = event.clientX - drag.x;
  if (!dragging.value) {
    if (Math.abs(dx) < DRAG_START_PX) return;
    dragging.value = true;
    panned = true;
    el.setPointerCapture?.(event.pointerId);
  }
  el.scrollLeft = drag.left - dx;
}

function endDrag() {
  drag = null;
  dragging.value = false;
  window.removeEventListener("pointerup", endDrag);
  window.removeEventListener("pointercancel", endDrag);
}
onUnmounted(endDrag);

// The click that ends a pan (when the browser sends one) goes nowhere. The
// flag is cleared by the next press; a keyboard click (no press, detail 0)
// always goes through.
function onViewportClickCapture(event) {
  if (!panned || event.detail === 0) return;
  panned = false;
  event.stopPropagation();
  event.preventDefault();
}

// The arrow keys step the lightbox's picture (its window listener still gets
// them); with a thumb focused they must not also scroll the strip natively,
// or it drifts away from the picture they step to.
const STEP_KEYS = ["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"];

function onViewportKeydown(event) {
  if (STEP_KEYS.includes(event.key)) event.preventDefault();
}

function scrollViewportTo(left, smooth) {
  const el = viewportRef.value;
  const max = Math.max(0, totalWidth.value - el.clientWidth);
  const target = Math.min(Math.max(0, left), max);
  if (smooth && typeof el.scrollTo === "function") {
    el.scrollTo({ left: target, behavior: "smooth" });
  } else {
    el.scrollLeft = target;
    // Report at once, so the window is drawn in the same frame as the jump.
    onViewportScroll();
  }
}

/**
 * Bring thumb `index` into view. In view, nothing moves; a thumb at or just
 * past an edge scrolls smoothly by the least that shows it whole; anything
 * further, or `centre`, jumps to centre it.
 */
function reveal(index, { centre = false } = {}) {
  const el = viewportRef.value;
  if (!el || !(index >= 0) || index >= props.offsets.length) return;
  const left = props.offsets[index];
  const width = props.widths[index] || 0;
  const right = left + width;
  const viewLeft = el.scrollLeft;
  const viewRight = viewLeft + el.clientWidth;
  if (!centre && left >= viewLeft && right <= viewRight) return;
  if (!centre && left >= viewLeft - width && right <= viewRight + width) {
    scrollViewportTo(left < viewLeft ? left : right - el.clientWidth, true);
  } else {
    scrollViewportTo(left - (el.clientWidth - width) / 2, false);
  }
}
</script>

<style scoped>
/* The band's height and its thumbs' are the design's layout fixtures
   (#2163): 96px pictures, as tall as a clip's frames may be, with 8px of band
   either side. */
.lightbox-rail {
  --filmstrip-thumb-h: 96px;
  --filmstrip-lane-h: 15px;

  flex: 0 0 112px;
  display: flex;
  min-width: 0;
  background: rgb(var(--v-theme-dark-surface));
  border-top: 1px solid rgba(var(--v-theme-on-dark-surface), 0.12);
  transition: opacity var(--dur-2) var(--ease-standard);
}

/* A clip's frames keep their own shape, so the band grows to hold them and
   any waveform lane, but is never shorter than a band of pictures. */
.lightbox-rail:has(.storyboard) {
  flex-basis: auto;
  min-height: 112px;
  padding-block: var(--space-3);
}

.lightbox-rail.hidden {
  opacity: 0;
  pointer-events: none;
}

/* Dark in both themes: the Segmented track and its icons read on the dark
   band as they do on the paint options bar. */
.filmstrip-lead {
  --v-theme-on-surface: var(--v-theme-on-dark-surface);
  --hover-wash: rgba(var(--v-theme-on-dark-surface), 0.16);
  --track-trough: rgba(var(--v-theme-scrim), 0.34);
  --track-ring: rgba(var(--v-theme-on-dark-surface), 0.4);

  flex: none;
  display: flex;
  align-items: center;
  padding-left: var(--space-3);
}

.filmstrip-lead-sep {
  width: 1px;
  height: var(--space-6);
  margin: 0 var(--space-2) 0 var(--space-4);
  background: rgba(var(--v-theme-on-dark-surface), 0.12);
}

.filmstrip-clip {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  padding: 0 var(--space-3) 0 var(--space-2);
}

.filmstrip-viewport {
  flex: 1;
  min-width: 0;
  overflow-x: auto;
  overflow-y: hidden;
  overscroll-behavior: contain;
  scrollbar-width: none;
}

.filmstrip-viewport::-webkit-scrollbar {
  display: none;
}

.filmstrip-viewport--dragging,
.filmstrip-viewport--dragging .filmstrip-thumb,
.filmstrip-viewport--dragging .filmstrip-picture {
  cursor: grabbing;
  user-select: none;
}

/* Short strips sit in the middle of the band; a long one starts at its
   left edge and scrolls. No padding on the viewport: `reveal` measures the
   thumbs from the scroll origin. */
.filmstrip-sizer {
  position: relative;
  height: 100%;
  margin: 0 auto;
}

.filmstrip-list {
  position: relative;
  height: 100%;
}

.filmstrip-thumb {
  position: absolute;
  top: 0;
  bottom: 0;
}

/* The picture's button fills its thumb; the lane and the stack bar lie over
   it as its siblings. */
.filmstrip-picture {
  position: absolute;
  inset: 0;
  padding: 0;
  border-radius: 0;
}

/* The rating lane (#3826). The pictures move up to the band's top edge, and
   the 15px that leaves below them holds the marks and, in an open stack, the
   stack's colour. The band keeps its height, so the stage never moves. */
.lightbox-rail--ratings .filmstrip-thumb-tile {
  align-items: flex-start;
}

.lightbox-rail--ratings .filmstrip-badge--top-left,
.lightbox-rail--ratings .filmstrip-badge--top-right {
  top: var(--space-1);
}

.lightbox-rail--ratings .filmstrip-badge--pick,
.lightbox-rail--ratings .filmstrip-stack-bar {
  bottom: calc(var(--filmstrip-lane-h) + var(--space-1));
}

.filmstrip-lane {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: var(--filmstrip-lane-h);
  display: flex;
  align-items: center;
  color: rgb(var(--v-theme-on-dark-surface));
}

.filmstrip-lane svg {
  display: block;
  fill: currentColor;
}

.filmstrip-lane-marks {
  display: flex;
  align-items: center;
  height: 13px;
  margin-left: 1px;
  border-radius: var(--radius-sm);
}

/* Amber straight on the stack colour falls to 1.7:1 (olive); on the scrim it
   is at least 4:1 on all eight hues. */
.filmstrip-lane-marks--chip {
  padding: 0 var(--space-1) 0 1px;
  background: var(--scrim-photo);
}

.filmstrip-rate,
.filmstrip-fav {
  position: relative;
  display: flex;
  align-items: center;
  height: 13px;
  padding: 0 1px;
  border-radius: var(--radius-sm);
  cursor: pointer;
}

/* 24px to hit: the rest of it reaches up over the picture's edge. */
.filmstrip-rate::after,
.filmstrip-fav::after {
  content: "";
  position: absolute;
  inset: -10px 0 -1px;
}

.filmstrip-rate:hover:not(.filmstrip-rate--locked),
.filmstrip-fav:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}

.filmstrip-rate--locked {
  cursor: default;
}

.filmstrip-rate b {
  padding-left: var(--space-1);
  margin-right: 1px;
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

.filmstrip-star {
  color: rgba(var(--v-theme-on-dark-surface), 0.28);
  fill: currentColor;
}

.filmstrip-lane-marks--chip .filmstrip-star {
  color: rgba(var(--v-theme-on-dark-surface), 0.4);
}

.filmstrip-lane .filmstrip-star--on {
  color: rgb(var(--v-theme-dark-surface-accent));
  fill: currentColor;
}

/* A heart is drawn when it is on; the outline shows on the thumb pointed at.
   `visibility`, so a tap on a touch screen never lands on a heart not seen. */
.filmstrip-fav {
  visibility: hidden;
  color: rgba(var(--v-theme-on-dark-surface), 0.75);
}

.filmstrip-lane-marks--chip .filmstrip-fav:not(.filmstrip-fav--on) {
  display: none;
}

.filmstrip-fav--on {
  visibility: visible;
  color: rgb(var(--v-theme-dark-surface-favourite));
}

.filmstrip-thumb:hover .filmstrip-lane .filmstrip-fav,
.filmstrip-thumb:has(:focus-visible) .filmstrip-lane .filmstrip-fav {
  display: flex;
  visibility: visible;
}

.filmstrip-rate-row {
  position: absolute;
  bottom: calc(var(--filmstrip-lane-h) + var(--space-1));
  padding: var(--space-1) var(--space-2);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.16);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-dark-surface));
  box-shadow: var(--elevation-3);
  z-index: var(--z-raised);
}

/* The theme class on every glyph restates the page's inks: the row is dark in
   both themes, so they are pointed back here (as RailPicture does). The box
   round each 18px star is the part that takes the press: `!important`, as
   `size` writes its own width and height inline. */
.filmstrip-rate-row :deep(.v-icon) {
  --v-theme-accent: var(--v-theme-dark-surface-accent);
  --v-theme-on-background: var(--v-theme-on-dark-surface);

  box-sizing: border-box;
  width: var(--control-h-sm) !important;
  height: var(--control-h-sm) !important;
  padding: calc((var(--control-h-sm) - 18px) / 2);
}

.filmstrip-thumb--rating .filmstrip-stack-bar {
  display: none;
}

.filmstrip-slide-move {
  transition: transform 0.34s cubic-bezier(0.22, 1, 0.36, 1);
}

/* A stack opened here wears its colour behind its members, which sit with no
   gap between them, so the run reads as one object. */
.filmstrip-thumb-tile {
  height: 100%;
  display: flex;
  align-items: center;
  background: var(--filmstrip-stack-bg, transparent);
}

.filmstrip-thumb-image,
.filmstrip-thumb-placeholder {
  width: 100%;
  height: var(--filmstrip-thumb-h);
  display: block;
  opacity: var(--opacity-text-secondary);
  transition: opacity var(--dur-1) var(--ease-standard);
}

.filmstrip-thumb-image {
  object-fit: cover;
}

.filmstrip-thumb-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
  color: rgba(var(--v-theme-on-dark-surface), 0.85);
}

.filmstrip-thumb:hover .filmstrip-thumb-image,
.filmstrip-thumb:hover .filmstrip-thumb-placeholder,
.filmstrip-thumb--active .filmstrip-thumb-image,
.filmstrip-thumb--active .filmstrip-thumb-placeholder {
  opacity: 1;
}

/* The picture on screen: the selection's olive, as a ring. */
.filmstrip-thumb--active .filmstrip-thumb-image,
.filmstrip-thumb--active .filmstrip-thumb-placeholder {
  outline: var(--focus-width) solid rgb(var(--v-theme-dark-surface-primary));
  outline-offset: calc(-1 * var(--focus-width));
}

/* Picked for Compare: the comparison's teal, so it never reads as the olive
   of the picture on screen. */
.filmstrip-thumb--picked .filmstrip-thumb-image,
.filmstrip-thumb--picked .filmstrip-thumb-placeholder {
  opacity: 1;
  box-shadow: inset 0 0 0 var(--focus-width)
    rgb(var(--v-theme-dark-surface-tertiary));
}

.filmstrip-badge {
  position: absolute;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-sm);
  padding: var(--space-1);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-dark-surface));
  z-index: var(--z-raised);
}

.filmstrip-badge--top-left {
  top: calc(var(--space-3) + var(--space-1));
  left: var(--space-1);
}

.filmstrip-badge--top-right {
  top: calc(var(--space-3) + var(--space-1));
  right: var(--space-1);
}

.filmstrip-badge--pick {
  bottom: calc(var(--space-3) + var(--space-1));
  right: var(--space-1);
  min-width: 16px;
  padding: 0 var(--space-2);
  background: rgb(var(--v-theme-tertiary));
  color: rgb(var(--v-theme-on-tertiary));
  font-size: var(--text-2xs);
  font-weight: var(--weight-medium);
}

/* Wider than a narrow thumb, so it lies over its neighbours while shown. */
.filmstrip-stack-bar {
  position: absolute;
  bottom: var(--space-1);
  left: 50%;
  transform: translateX(-50%);
  display: flex;
  gap: var(--space-1);
  padding: var(--space-1);
  border-radius: var(--radius-pill);
  background: var(--scrim-photo-strong);
  z-index: var(--z-raised);
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--dur-1) var(--ease-standard);
}

.filmstrip-thumb:hover .filmstrip-stack-bar,
.filmstrip-thumb:has(:focus-visible) .filmstrip-stack-bar {
  opacity: 1;
  pointer-events: auto;
}

.filmstrip-stack-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  border-radius: var(--radius-pill);
  color: rgb(var(--v-theme-on-dark-surface));
  cursor: pointer;
}

.filmstrip-stack-btn:hover:not(.filmstrip-stack-btn--disabled):not(
    .filmstrip-stack-btn--is-cover
  ) {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}

.filmstrip-stack-btn--cover:not(.filmstrip-stack-btn--is-cover) {
  background: rgba(var(--v-theme-dark-surface-accent), 0.28);
}

/* A fact, not a control: the picture is the cover already. */
.filmstrip-stack-btn--is-cover {
  cursor: default;
}

.filmstrip-stack-btn--disabled {
  opacity: var(--opacity-disabled);
  cursor: default;
}
</style>
