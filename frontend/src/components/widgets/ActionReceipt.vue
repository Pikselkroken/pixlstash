<script setup>
/**
 * The action receipt - one notice that says what just happened, how large it
 * was, and offers to take it back. One instance, rendered over the grid in the
 * same slot as the floating selection bar.
 *
 * Two sizes, one set of colours (#3858):
 *
 *   • Small: the count and Undo on a colour block, the sentence, three previews.
 *   • Large: adds up to seven pictures, the ones you would miss most first, and
 *     Open, which shows where they went.
 *   • Grey, amber from 100 pictures, red from 500. A change that only takes a
 *     detail (a tag, a set, a rating) is one step calmer and never red. The
 *     store decides the level (`receiptLevel`); this only paints it.
 *   • It opens on a click, on a 2-second rest of the pointer, and by itself in
 *     red. Resting on a button never opens it, so nothing moves under a pointer
 *     that is about to press.
 *
 * Unchanged from the owner's "Undo / Redo System" design:
 *
 *   • A hairline drains over the dwell window, and stops while the pointer or
 *     the keyboard is on the notice (WCAG 2.2.1). Red has no countdown.
 *   • Undoing flips it IN PLACE to "Undone: …" with Redo. Two receipts are
 *     never stacked; the store holds exactly one and the newest replaces it.
 *   • A one-way operation still gets a receipt, stating the limit. Never a dead
 *     Undo button.
 *
 * It sits on `--z-floating` with the selection pill and the breadcrumb, and it
 * registers with `useBottomAnchor` so the notice stack clears it by construction
 * rather than by a hardcoded guess.
 *
 * Stacking: when the selection bar is up, the receipt sits above it. The lift is
 * carried as padding on the (pointer-transparent) wrapper, so the wrapper's
 * measured border box is the FULL height this component occupies on the bottom
 * edge - which is exactly what the anchor registry needs to report.
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { useRouter } from "vue-router";

import { pictureThumbnailUrl } from "../../api/pictures";
import { useActionReceipt } from "../../composables/useActionReceipt";
import { useBottomAnchor } from "../../composables/useBottomAnchor";
import AppBarButton from "./AppBarButton.vue";
import AppButton from "./AppButton.vue";
import KeyCap from "./KeyCap.vue";

/** How long the pointer rests on the small notice before it opens. */
const HOVER_OPEN_MS = 2000;
/** Grace for a pointer that slips off the edge and comes straight back. */
const HOVER_CLOSE_MS = 300;
/** Previews: in the small notice, and in the large one before "+ N". */
const SMALL_PREVIEWS = 3;
const LARGE_PREVIEWS = 7;

const props = defineProps({
  /**
   * Lift the notice clear of another bottom-anchored element (the selection
   * bar), in pixels. Measured by the caller - never assumed, because the pill
   * wraps and grows on coarse pointers.
   */
  liftPx: { type: Number, default: 0 },
  /**
   * Hide the NOTICE while another surface renders the same receipt (the
   * lightbox has its own narration in its own chrome). The component stays
   * mounted: it carries the one app-wide live region, and the lightbox
   * deliberately has none, so unmounting this would silence every undo
   * announcement made there.
   */
  pillHidden: { type: Boolean, default: false },
});

// The receipt contract - wording, glyphs, keycaps, the drain window, the
// hover/focus/hidden-tab pause and the focus-preserving action - is shared with
// the lightbox's own narration (`LightboxActionReceipt.vue`). This surface owns
// the single app-wide live region; the lightbox's does not announce.
const {
  store,
  receipt,
  undone,
  blocked,
  glyph,
  actionLabel,
  actionGlyph,
  keyHint,
  text,
  title,
  note,
  count,
  showKeys,
  actionKeyShortcut,
  drainStyle,
  pillKey,
  announcement,
  held,
  pointerOn,
  pointerOff,
  focusIn,
  focusOut,
  takeAction,
} = useActionReceipt();

const router = useRouter();

/** The button's accessible name: the verb alone does not say what it undoes. */
const actionAccessibleName = computed(
  () => `${actionLabel.value}: ${text.value}`,
);

// AppButton adds the prefix itself.
const verbIcon = computed(() => actionGlyph.value.replace(/^mdi-/, ""));

const wrapperStyle = computed(() => ({
  paddingBottom: `${Math.max(0, props.liftPx)}px`,
  "--r-lift": `${Math.max(0, props.liftPx)}px`,
}));

// Registered so the notice stack sits clear of whatever this occupies. The
// wrapper (notice + lift) is the measured element, not the notice alone.
const wrapperEl = ref(null);
useBottomAnchor("action-receipt", wrapperEl);

// ── The pictures ────────────────────────────────────────────────────────────
const pictureIds = computed(() => receipt.value?.pictures?.picture_ids ?? []);
const canOpen = computed(() => pictureIds.value.length > 0);
const open = computed(() => canOpen.value && store.receiptOpen);

const previews = computed(() => {
  const total = receipt.value?.targetCount ?? 0;
  if (!open.value) return pictureIds.value.slice(0, SMALL_PREVIEWS);
  // From eight pictures the last square counts the rest.
  return total > LARGE_PREVIEWS
    ? pictureIds.value.slice(0, LARGE_PREVIEWS - 1)
    : pictureIds.value;
});
const restCount = computed(() =>
  open.value ? (receipt.value?.targetCount ?? 0) - previews.value.length : 0,
);

// Versioned by the step, or a rotate's notice shows the picture as it was.
function previewUrl(id) {
  return pictureThumbnailUrl(id, {
    version: `${receipt.value.operationId}-${receipt.value.mode}`,
  });
}
/** A picture deleted for good since has no thumbnail: leave its square empty. */
function onPreviewError(event) {
  event.target.style.visibility = "hidden";
}

/** "46 favourites, 212 rated 4 or 5", when the pictures themselves went. */
const prized = computed(() => {
  const { loss, pictures } = receipt.value ?? {};
  if (loss !== "pictures" || !pictures) return "";
  const { favourite_count: hearts, high_score_count: stars } = pictures;
  return [
    hearts &&
      `${hearts.toLocaleString()} ${hearts === 1 ? "favourite" : "favourites"}`,
    stars && `${stars.toLocaleString()} rated 4 or 5`,
  ]
    .filter(Boolean)
    .join(", ");
});

// ── Small and large ─────────────────────────────────────────────────────────
/** Set by a change of size, so a notice that arrives large does not also grow. */
const resized = ref(false);
let openTimer = null;
let closeTimer = null;

function clearHoverTimers() {
  clearTimeout(openTimer);
  clearTimeout(closeTimer);
  openTimer = null;
  closeTimer = null;
}

function resize(toOpen, options) {
  clearHoverTimers();
  resized.value = true;
  store.setReceiptOpen(toOpen, options);
}

function onPointerOver(event) {
  if (event.pointerType === "touch") return;
  clearTimeout(closeTimer);
  pointerOn();
  if (open.value || !canOpen.value || event.target.closest("button")) {
    clearTimeout(openTimer);
    openTimer = null;
  } else if (openTimer == null) {
    openTimer = setTimeout(() => resize(true, { pinned: false }), HOVER_OPEN_MS);
  }
}

function onPointerLeave() {
  clearHoverTimers();
  pointerOff();
  if (!open.value || store.receiptPinned) return;
  closeTimer = setTimeout(() => resize(false), HOVER_CLOSE_MS);
}

/** A click anywhere but a button opens it, and keeps one a hover opened. */
function onClick(event) {
  if (!canOpen.value || store.receiptPinned) return;
  if (event.target.closest("button")) return;
  resize(true);
}

watch(pillKey, () => {
  clearHoverTimers();
  resized.value = false;
});
onBeforeUnmount(clearHoverTimers);

// ── The verbs ───────────────────────────────────────────────────────────────
// The notice is REPLACED (a new node, keyed on the store's raise counter) when
// undo flips it to "Undone … Redo", so the keyboard has to be put back on the
// button the flip produced (WCAG 2.4.3). The button is `aria-disabled` rather
// than `disabled` for the same reason: disabling a focused control moves focus
// off it.
function onUndo(event) {
  return takeAction(event, () =>
    wrapperEl.value?.querySelector?.(".r-btn")?.focus?.(),
  );
}

/** Where the pictures went: the Scrapheap after a delete, else the History. */
const toScrapheap = computed(
  () => receipt.value?.loss === "pictures" && !undone.value,
);
function onOpen() {
  if (toScrapheap.value) router.push({ name: "scrapheap" });
  else store.requestHistory();
}
</script>

<template>
  <div
    ref="wrapperEl"
    class="receipt-slot"
    :style="wrapperStyle"
    data-testid="action-receipt-slot"
  >
    <!-- One persistent region, always mounted, so an announcement is never
         raced by the node that carries it. It is also the ONLY one in the app:
         the lightbox's narration deliberately has none, because the lightbox
         does not `inert` or `aria-hidden` the grid, so this region still speaks
         from underneath it. Do not gate it on the lightbox being closed, and do
         not add a second one there.

         If the lightbox is ever made a proper modal (`aria-modal` + `inert`),
         this region goes inert with the rest of the grid and undo announcements
         go silent everywhere. The fix then is to MOVE this one region up beside
         NoticeHost, not to duplicate it. -->
    <span
      class="visually-hidden"
      role="status"
      aria-live="polite"
      aria-atomic="true"
      data-testid="action-receipt-announcement"
      >{{ announcement }}</span
    >
    <transition name="receipt">
      <div
        v-if="receipt && !pillHidden"
        :key="pillKey"
        class="receipt"
        :class="[
          `receipt--${receipt.level}`,
          {
            'receipt--open': open,
            'receipt--openable': canOpen && !open,
            'receipt--resized': resized,
            'receipt--undone': undone,
            'receipt--blocked': blocked,
          },
        ]"
        :style="drainStyle"
        @pointerover="onPointerOver"
        @pointerleave="onPointerLeave"
        @focusin="focusIn"
        @focusout="focusOut"
        @click="onClick"
      >
        <div class="r-block">
          <div v-if="count" class="r-count">
            <b>{{ count.value.toLocaleString() }}</b
            >{{ count.noun }}
          </div>
          <v-icon v-else class="r-ico" size="18">{{ glyph }}</v-icon>
          <span v-if="blocked" class="r-limit">Can't be undone</span>
          <AppButton
            v-else
            class="r-btn"
            :icon-left="verbIcon"
            :aria-disabled="store.busy"
            :aria-label="actionAccessibleName"
            :aria-keyshortcuts="showKeys ? actionKeyShortcut : undefined"
            @click="onUndo"
            >{{ actionLabel
            }}<span v-if="showKeys" class="kbdhint" aria-hidden="true">
              <KeyCap v-for="key in keyHint" :key="key" :k="key" /> </span
          ></AppButton>
          <AppButton
            v-if="open"
            class="r-open"
            variant="outline"
            :aria-label="toScrapheap ? 'Open Scrapheap' : 'Open History'"
            @click="onOpen"
            >Open
            <v-icon size="16" aria-hidden="true">{{
              toScrapheap ? "mdi-trash-can-outline" : "mdi-history"
            }}</v-icon></AppButton
          >
        </div>
        <div class="r-body">
          <div class="r-head">
            <span class="r-text">{{ title }}</span>
            <span v-if="open && prized" class="r-fact">{{ prized }}</span>
            <span v-if="note" class="r-fact r-note">{{ note }}</span>
          </div>
          <div v-if="previews.length" class="r-pics">
            <img
              v-for="id in previews"
              :key="id"
              :src="previewUrl(id)"
              alt=""
              draggable="false"
              @error="onPreviewError"
            />
            <span v-if="restCount > 0" class="r-rest"
              >+ {{ restCount.toLocaleString() }}</span
            >
          </div>
          <div class="r-tools">
            <AppBarButton
              v-if="canOpen"
              class="r-toggle"
              :icon="open ? 'chevron-down' : 'chevron-up'"
              :icon-size="20"
              :tooltip="open ? 'Make it small' : 'Show the pictures'"
              :aria-expanded="open"
              @click="resize(!open)"
            />
            <AppBarButton
              class="r-dismiss"
              icon="close"
              :icon-size="20"
              tooltip="Dismiss"
              @click="store.dismissReceipt()"
            />
          </div>
          <span
            v-if="receipt.durationMs"
            class="r-progress"
            :class="{ 'r-progress--held': held }"
            aria-hidden="true"
          ></span>
        </div>
      </div>
    </transition>
  </div>
</template>

<style scoped>
/* The slot spans from the bottom edge up through the notice. Pointer-transparent
   so it never eats a click aimed at the grid underneath; only the notice itself
   takes pointer events. */
.receipt-slot {
  position: absolute;
  bottom: var(--space-5);
  left: 0;
  right: 0;
  z-index: var(--z-floating);
  display: flex;
  justify-content: center;
  padding-inline: var(--space-4);
  pointer-events: none;
  /* The lift changes when the selection pill appears or leaves; without this
     the receipt jumps instead of moving with it. */
  transition: padding-bottom var(--dur-2) var(--ease-standard);
}

/* The level is the block's fill and the border, so the whole notice reads as
   one colour. The border is 2px at every level, so only the colour changes.
   --elevation-3, not -4: -4 is reserved for dialogs and lightbox chrome. */
.receipt {
  --r-fill: var(--v-theme-cancel-button);
  --r-on-fill: var(--v-theme-cancel-button-text);
  --r-verb: var(--v-theme-on-warning);
  --r-tint: transparent;
  --r-drain: rgba(var(--v-theme-on-surface), 0.66);
  position: relative;
  display: flex;
  width: max-content;
  max-width: 100%;
  min-width: 0;
  overflow: hidden;
  color: rgb(var(--v-theme-on-surface));
  background:
    linear-gradient(var(--r-tint), var(--r-tint)), rgb(var(--v-theme-surface));
  border: 2px solid rgb(var(--r-fill));
  border-radius: var(--radius-md);
  box-shadow: var(--elevation-3);
  pointer-events: auto;
}
.receipt--amber {
  --r-fill: var(--v-theme-warning);
  --r-on-fill: var(--v-theme-on-warning);
  --r-tint: rgba(var(--v-theme-warning), 0.08);
}
.receipt--red {
  --r-fill: var(--v-theme-error);
  --r-on-fill: var(--v-theme-on-error);
  --r-verb: var(--v-theme-error);
  --r-tint: rgba(var(--v-theme-error), 0.08);
}
.receipt--openable {
  cursor: pointer;
}
.receipt--open {
  width: 100%;
  max-width: 720px;
}

/* ── The colour block ───────────────────────────────────────────────────── */
.r-block {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-4);
  padding: var(--space-2) var(--space-3) var(--space-2) var(--space-4);
  color: rgb(var(--r-on-fill));
  background: rgb(var(--r-fill));
}
.receipt--open .r-block {
  width: 168px;
  flex-direction: column;
  align-items: stretch;
  justify-content: space-between;
  gap: var(--space-2);
  padding: var(--space-4);
}

.r-count {
  display: flex;
  align-items: baseline;
  justify-content: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  white-space: nowrap;
}
.r-count b {
  font-size: var(--text-lg);
  font-weight: var(--weight-semibold);
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
.receipt--open .r-count b {
  font-size: var(--text-2xl);
}

/* The limit, stated up front on a one-way operation, in place of the button. */
.r-limit {
  font-size: var(--text-sm);
  white-space: nowrap;
}

/* A light button on every fill. `on-error` is the warm near-white of both
   themes. `aria-disabled`, never the attribute: disabling a control the
   keyboard is currently ON moves focus to <body>, and this button flips to Redo
   the moment the round trip lands. */
.r-block .r-btn {
  padding: 0 var(--space-4);
  font-weight: var(--weight-semibold);
  color: rgb(var(--r-verb));
  background-color: rgb(var(--v-theme-on-error));
}
.r-block .r-btn:not([aria-disabled="true"]):hover {
  background-image: var(--hover-shade);
}
.r-block .r-open {
  padding: 0 var(--space-4);
  color: inherit;
  border-color: color-mix(in srgb, currentColor 50%, transparent);
}
.r-block .r-open:not([aria-disabled="true"]):hover {
  background-image: var(--hover-shade);
}

/* The chord's gap is the global `kbd + kbd` rule's. */
.r-btn :deep(.app-btn__label) {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
}
.kbdhint {
  display: inline-flex;
}
.kbdhint kbd {
  padding: var(--kbd-pad-field);
  background: color-mix(in srgb, currentColor 8%, transparent);
  border-color: color-mix(in srgb, currentColor 26%, transparent);
}

/* ── The sentence and the pictures ──────────────────────────────────────── */
.r-body {
  position: relative;
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: var(--space-4);
  padding: var(--space-2) var(--space-2) var(--space-2) var(--space-4);
}
.receipt--open .r-body {
  flex-direction: column;
  align-items: stretch;
  justify-content: center;
  gap: var(--space-3);
  padding: var(--space-4);
}

.r-head {
  min-width: 0;
  overflow: hidden;
  font-size: var(--text-base);
  line-height: var(--leading-snug);
  text-overflow: ellipsis;
  white-space: nowrap;
}
.r-note {
  margin-inline-start: var(--space-3);
}
.r-fact {
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-variant-numeric: tabular-nums;
}
.receipt--open .r-head {
  display: flex;
  flex-wrap: wrap;
  column-gap: var(--space-4);
  /* Clear of the two tools in the corner. */
  padding-inline-end: calc(2 * var(--control-h-bar));
  white-space: normal;
}
.receipt--open .r-text {
  font-weight: var(--weight-semibold);
}
.receipt--open .r-note {
  margin: 0;
}

.r-pics {
  flex: none;
  display: flex;
  gap: var(--space-1);
}
.r-pics img {
  display: block;
  width: var(--control-h);
  height: var(--control-h);
  object-fit: cover;
  border-radius: var(--radius-sm);
}
.receipt--open .r-pics {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: var(--space-2);
}
.receipt--open .r-pics img,
.r-rest {
  width: 100%;
  height: auto;
  aspect-ratio: 1;
}
.r-rest {
  display: grid;
  place-items: center;
  font-size: var(--text-base);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  background: rgb(var(--v-theme-input-background));
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-sm);
}

.r-tools {
  flex: none;
  display: flex;
}
.receipt--open .r-tools {
  position: absolute;
  top: var(--space-2);
  right: var(--space-2);
}

/* ── Countdown drain ────────────────────────────────────────────────────────
   scaleX, never an animated `width`: width relayouts the notice every frame. */
.r-progress {
  position: absolute;
  inset: auto 0 0;
  height: var(--countdown-h);
  background: var(--r-drain);
  transform-origin: left center;
  will-change: transform;
  pointer-events: none;
  animation: r-drain var(--r-drain-dur, 8000ms) linear forwards;
}
@keyframes r-drain {
  from {
    transform: scaleX(1);
  }
  to {
    transform: scaleX(0);
  }
}
/* WCAG 2.2.1. The store's dismissal timer stops on the same conditions, so a
   frozen hairline never sits under a notice that vanishes anyway. */
.r-progress--held {
  animation-play-state: paused;
}

/* ── Motion ─────────────────────────────────────────────────────────────────
   Grows upwards from the bottom edge. Two names, because one name on both
   sizes would not run again. */
.receipt--resized {
  transform-origin: 50% 100%;
  animation: r-shrink var(--dur-2) var(--ease-decelerate);
}
.receipt--resized.receipt--open {
  animation-name: r-grow;
}
@keyframes r-grow {
  from {
    opacity: 0.3;
    transform: scale(0.96);
  }
}
@keyframes r-shrink {
  from {
    opacity: 0.3;
    transform: scale(0.96);
  }
}

/* Enter is a 250ms rise with no bounce, exit is quicker - the design's timing.
   It is slower than the selection pill's --dur-2/--dur-1 on purpose: the two
   never co-occur, and a slightly slower arrival reads as "read me". */
.receipt-enter-active {
  transition:
    transform var(--dur-3) var(--ease-decelerate),
    opacity var(--dur-3) var(--ease-decelerate);
}
.receipt-leave-active {
  /* Out of the row: a replaced notice must not squeeze the one arriving. */
  position: absolute;
  bottom: var(--r-lift);
  transition:
    transform var(--dur-2) var(--ease-accelerate),
    opacity var(--dur-2) var(--ease-accelerate);
}
.receipt-enter-from,
.receipt-leave-to {
  transform: translateY(120%);
  opacity: 0;
}

@media (max-width: 600px) {
  .kbdhint,
  .receipt:not(.receipt--open) .r-pics {
    display: none;
  }
  .receipt--open {
    flex-direction: column;
  }
  .receipt--open .r-block {
    width: auto;
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    padding-inline-end: calc(2 * var(--control-h-bar) + var(--space-4));
  }
  .receipt--open .r-count {
    margin-inline-end: auto;
  }
  /* The tools and the hairline belong to the whole notice here. */
  .receipt--open .r-body {
    position: static;
  }
  .receipt--open .r-tools {
    color: rgb(var(--r-on-fill));
  }
  .receipt--open .r-head {
    padding-inline-end: 0;
  }
  .receipt--open .r-pics {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
  .r-rest {
    grid-column: span 2;
    aspect-ratio: auto;
  }
}

@media (prefers-reduced-motion: reduce) {
  /* The travel goes; a zero-duration transition still snaps a translate into
     place, so it has to be removed rather than shortened. */
  .receipt-enter-from,
  .receipt-leave-to {
    transform: none;
  }
  /* The drain STAYS. It is essential animation (WCAG 2.3.3): the hairline is
     the time-remaining readout, not decoration, and the global reduced-motion
     collapse would run it to completion in 0.001ms and leave it frozen at
     scaleX(0) - asserting "expired" about a live receipt. A 2px linear hairline
     is at the bottom of the vestibular-risk scale. Defensible only because the
     drain is never the deadline on the capability: undo survives the receipt in
     the toolbar control, and hover/focus pauses the clock. */
  .r-progress {
    animation-duration: var(--r-drain-dur, 8000ms) !important;
  }
}
</style>
