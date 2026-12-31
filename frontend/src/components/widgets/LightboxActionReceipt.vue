<script setup>
/**
 * The lightbox's own narration of an undoable action.
 *
 * The owner ruled that undo must work inside the lightbox, and that the
 * affordance may be fitted differently there because the lightbox has its own
 * GUI. So this is not the grid pill promoted above the modal layer - it is the
 * same receipt, rendered in the lightbox's own material.
 *
 * What is identical (all of it from `useActionReceipt`, so the two surfaces
 * cannot drift): the wording, the glyphs, the keycaps, the dwell window and its
 * hairline drain, the hover/focus/hidden-tab pause, the in-place flip to
 * "Undone … Redo", the "Can't be undone" limit instead of a dead button, and the
 * store's one-receipt-at-a-time rule.
 *
 * What is different, and why:
 *
 *   • Material. `dark-surface` / `on-dark-surface` at 0.9, the exact fill
 *     `.lightbox-topbar` and `.lightbox-rail` already carry, so it reads as this
 *     surface's chrome rather than as an imported card. `--elevation-4` is the
 *     rung visual-language.md §7 names for lightbox chrome; the grid pill takes
 *     -3 precisely because -4 was reserved for here.
 *   • NO live region. The grid's `ActionReceipt` stays mounted underneath and
 *     the lightbox does not `inert` or `aria-hidden` it, so its persistent
 *     `role="status"` region still speaks. A second region here would be
 *     guaranteed double-speak, not a risk of it.
 *   • A scope clause. In the grid you made the selection and can watch the
 *     tiles change; here you can see exactly one picture while Ctrl+Z reverts
 *     an action across thousands. Above one target the pill says how wide the
 *     step was, derived from the count alone so it stays true no matter which
 *     picture is on screen. Nothing here ever says "this picture" - that would
 *     become a lie the instant the user presses the right arrow.
 *   • One size. The same levels and colours as the grid's notice (#3858), on
 *     the fill alone: the 24px lane has no room for the pictures. Red has no
 *     countdown, so this pill carries a Dismiss of its own.
 *   • No History popover. Choosing a step is a browsing task whose preview has
 *     no visible referent on a surface showing one picture. Repeated Ctrl+Z
 *     still walks the stack, and the toolbar control is one Escape away.
 */
import { computed, ref } from "vue";

import { useActionReceipt } from "../../composables/useActionReceipt";
import KeyCap from "./KeyCap.vue";

// `announce: false`: the grid's receipt owns the single app-wide live region.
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
  showKeys,
  actionKeyShortcut,
  drainStyle,
  pillKey,
  held,
  pointerOn,
  pointerOff,
  focusIn,
  focusOut,
  takeAction,
} = useActionReceipt({ announce: false });

const rootEl = ref(null);

/**
 * How wide the step was, when it was wider than the picture on screen.
 *
 * Derived from `targetCount` only, never from the displayed picture, so
 * navigating away cannot falsify it. Absent at one target: "Just this picture"
 * would be noise on the common case and false the moment the user moves on.
 */
const scopeNote = computed(() => {
  const count = Number(receipt.value?.targetCount);
  if (!Number.isFinite(count) || count <= 1) return "";
  const pictures = `${count.toLocaleString()} pictures`;
  return undone.value
    ? `Reverted across ${pictures}, not just this one`
    : `Across ${pictures}, not just this one`;
});

/** The button's accessible name: the verb alone does not say what it undoes. */
const actionAccessibleName = computed(
  () => `${actionLabel.value}: ${text.value}`,
);

function onAction(event) {
  return takeAction(event, () =>
    rootEl.value?.querySelector?.(".r-btn")?.focus?.(),
  );
}

/** Does the keyboard currently sit inside the pill? Drives the Escape guard. */
function containsFocus() {
  if (typeof document === "undefined" || !rootEl.value) return false;
  return rootEl.value.contains(document.activeElement);
}

defineExpose({
  containsFocus,
  /** Escape pressed with focus in the pill: retire it, keep the lightbox. */
  dismiss() {
    store.dismissReceipt();
  },
});
</script>

<template>
  <!-- Pointer-transparent band; only the pill takes pointer events, so a click
       aimed at the image behind it is never eaten. `@click.stop` on the pill
       keeps the overlay's "any click reveals the chrome" handler from dragging
       the whole chrome back when the user just wanted Undo. -->
  <div
    ref="rootEl"
    class="lightbox-receipt-slot"
    data-testid="lightbox-action-receipt-slot"
  >
    <transition name="receipt">
      <div
        v-if="receipt"
        :key="pillKey"
        class="lightbox-receipt"
        :class="[
          `lightbox-receipt--${receipt.level}`,
          {
            'lightbox-receipt--undone': undone,
            'lightbox-receipt--blocked': blocked,
          },
        ]"
        :style="drainStyle"
        data-testid="lightbox-action-receipt"
        @click.stop
        @pointerenter="pointerOn"
        @pointerleave="pointerOff"
        @focusin="focusIn"
        @focusout="focusOut"
      >
        <v-icon class="r-ico" size="18">{{ glyph }}</v-icon>
        <span class="r-body">
          <span class="r-text">{{ title }}{{ note ? `. ${note}` : "" }}</span>
          <span v-if="scopeNote" class="r-scope">{{ scopeNote }}</span>
        </span>
        <span v-if="blocked" class="r-limit">Can't be undone</span>
        <template v-else>
          <button
            type="button"
            class="r-btn"
            :aria-disabled="store.busy"
            :aria-label="actionAccessibleName"
            :aria-keyshortcuts="showKeys ? actionKeyShortcut : undefined"
            @click="onAction"
          >
            <v-icon size="16">{{ actionGlyph }}</v-icon>
            <span>{{ actionLabel }}</span>
          </button>
          <span v-if="showKeys" class="kbdhint" aria-hidden="true">
            <KeyCap v-for="key in keyHint" :key="key" :k="key" />
          </span>
        </template>
        <button
          type="button"
          class="r-btn r-btn--icon"
          aria-label="Dismiss"
          @click="store.dismissReceipt()"
        >
          <v-icon size="16">mdi-close</v-icon>
        </button>
        <span
          v-if="receipt.durationMs"
          class="r-progress"
          :class="{ 'r-progress--held': held }"
          aria-hidden="true"
        ></span>
      </div>
    </transition>
  </div>
</template>

<style scoped>
/* The lightbox's transient-status lane: the --space-6 gutter between the
   fitted picture and the filmstrip (`.lightbox-canvas`'s padding), centred on
   the stage, or right of the open zoom map on a narrow one (Lightbox.css). The toolbar, filmstrip and rail are outside the box it is placed
   against (#2163).

   It used to float 64px up, over the bottom of the picture, and so covered
   the NEXT picture for the whole dwell window after a delete or a move
   (#3767). A picture zoomed past fit may still run under it. The pill is one slim line (~20px) so it fits inside the 24px
   gutter: --space-1 above the filmstrip and about as much below the picture.
   The swipe/chrome hints share this lane but stand down while a receipt is up.

   `--z-floating`, the floating-status-pill rung, and the same one as
   `.lightbox-progress`, which is the same class of object. Inside the lightbox's
   own stacking context, so it orders the lightbox's chrome and nothing else. */
.lightbox-receipt-slot {
  position: absolute;
  bottom: var(--space-1);
  left: 0;
  right: 0;
  z-index: var(--z-floating);
  display: flex;
  justify-content: center;
  pointer-events: none;
}

/* The grid pill's recipe in this surface's material, flattened to one line.
   Wide rather than tall: the scope clause rides on the same line as the
   sentence, and nothing caps the width below the stage's own - the progress
   cards sit 64px and more up, clear of this lane. Deliberately NO overflow:
   hidden - it would clip both the drain's tail inside the cap radius and the
   focus ring on the Undo button. */
.lightbox-receipt {
  --r-ink: var(--v-theme-on-dark-surface);
  position: relative;
  width: max-content;
  max-width: calc(100% - 2 * var(--space-6));
  display: flex;
  align-items: center;
  gap: var(--space-3);
  /* No block padding: the tallest child (the 18px glyph) sets the height,
     so the pill stays inside the 24px gutter. */
  padding: 0 var(--space-4);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-dark-surface), 0.9);
  /* 0.2, not the grid pill's 0.14: `.lightbox-nav` already solves this exact
     problem (a bordered floating control over an arbitrary photo) at 0.2, and
     a 0.14 hairline over a bright photo is not an edge. */
  border: 1px solid rgba(var(--r-ink), 0.2);
  /* -4, not the grid pill's -3. §7 assigns -4 to lightbox chrome, and the grid
     pill takes -3 precisely because -4 was reserved for here. */
  box-shadow: var(--elevation-4);
  backdrop-filter: blur(12px);
  pointer-events: auto;
}

/* The grid notice's levels, as the pill's whole ground: it is one slim line, so
   there is no block to carry the colour. */
.lightbox-receipt--amber {
  --r-ink: var(--v-theme-on-warning);
  background: rgb(var(--v-theme-warning));
}
.lightbox-receipt--red {
  --r-ink: var(--v-theme-on-error);
  background: rgb(var(--v-theme-error));
}
/* 0.6 of the ink is enough on the dark ground and not on a status fill. */
.lightbox-receipt--amber .r-scope,
.lightbox-receipt--red .r-scope {
  color: rgb(var(--r-ink));
}

.r-ico {
  color: rgb(var(--r-ink));
  flex-shrink: 0;
}

.r-body {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  min-width: 0;
}

.r-text {
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  color: rgb(var(--r-ink));
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* How wide the step was. Secondary weight, at the same treatment as the limit
   note, because it qualifies the sentence before it rather than competing with
   it. On the same line: the sentence keeps its room and this one gives way. */
.r-scope {
  flex-shrink: 1000;
  min-width: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: rgba(var(--r-ink), var(--opacity-text-secondary));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
/* The separator is drawn, not spoken: the empty alt text keeps it out of the
   accessible name. */
.r-scope::before {
  content: "·" / "";
  margin-inline-end: var(--space-2);
}

.r-limit {
  font-size: var(--text-xs);
  color: rgba(var(--r-ink), var(--opacity-text-secondary));
  padding-inline: var(--space-3);
  white-space: nowrap;
  flex-shrink: 0;
}

.r-btn {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  flex-shrink: 0;
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
  color: rgb(var(--r-ink));
  font-family: inherit;
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
  line-height: var(--leading-snug);
  text-decoration: underline;
  text-underline-offset: 2px;
}
/* The slim pill leaves the button ~18px tall; this invisible band makes the
   pointer target 26px (WCAG 2.5.8) without making the pill taller. */
.r-btn::after {
  content: "";
  position: absolute;
  inset-block: calc(-1 * var(--space-2));
  inset-inline: 0;
}
.r-btn--icon {
  padding: 0 var(--space-2);
}
/* The pill is dark in both themes, so hover takes the on-dark ink rather than
   the theme's. */
.r-btn:hover:not([aria-disabled="true"]) {
  background: rgba(var(--r-ink), 0.16);
}
/* `aria-disabled`, never the attribute: disabling a control the keyboard is on
   moves focus to <body>, and this button flips to Redo when the trip lands. */
.r-btn[aria-disabled="true"] {
  opacity: 0.35;
  cursor: default;
}

/* The chord's gap is the global `kbd + kbd` rule's. */
.kbdhint {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
}

/* The global App.css `kbd` rule with `on-background` swapped for
   `on-dark-surface`. The global rule is right in geometry and wrong in colour
   here: light-theme `on-background` is near-black, i.e. a dark fill and a dark
   border on a dark pill. The search field's flat inset, not the default one:
   the default's 2px above and below would make the keycap the one thing too
   tall for the gutter. */
.lightbox-receipt kbd {
  display: inline-block;
  padding: var(--kbd-pad-field);
  font-size: var(--text-2xs);
  font-family: var(--font-mono);
  background: rgba(var(--r-ink), 0.08);
  border: 1px solid rgba(var(--r-ink), 0.2);
  border-radius: var(--radius-sm);
  line-height: var(--kbd-leading);
}

/* ── Countdown drain ──────────────────────────────────────────────────────── */
.r-progress {
  position: absolute;
  inset-inline: var(--space-7);
  /* On the bottom edge: a pill this slim has no room under the text. */
  bottom: 0;
  height: var(--countdown-h);
  border-radius: var(--radius-pill);
  background: rgba(var(--r-ink), 0.12);
  overflow: hidden;
  pointer-events: none;
}

/* scaleX, never an animated `width`: width relayouts the pill every frame. */
.r-progress::after {
  content: "";
  display: block;
  height: 100%;
  border-radius: inherit;
  background: rgba(var(--r-ink), 0.45);
  transform: scaleX(1);
  transform-origin: left center;
  will-change: transform;
}

.r-progress::after {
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

/* WCAG 2.2.1. The store's dismissal timer stops on the same conditions. */
.r-progress--held::after {
  animation-play-state: paused;
}

/* The grid pill's timing, deliberately identical: the receipt's arrival should
   read the same on both surfaces. The 120% rise starts inside the canvas and
   nothing clips it, which is one reason this mounts outside `.lightbox-canvas`
   and its `overflow: hidden`. */
.receipt-enter-active {
  transition:
    transform var(--dur-3) var(--ease-decelerate),
    opacity var(--dur-3) var(--ease-decelerate);
}
.receipt-leave-active {
  transition:
    transform var(--dur-2) var(--ease-accelerate),
    opacity var(--dur-2) var(--ease-accelerate);
}
.receipt-enter-from,
.receipt-leave-to {
  transform: translateY(120%);
  opacity: 0;
}

@media (prefers-reduced-motion: reduce) {
  /* The travel goes; a zero-duration transition still snaps a translate into
     place, so it has to be removed rather than shortened. */
  .receipt-enter-from,
  .receipt-leave-to {
    transform: none;
  }
  /* The drain STAYS. It is essential animation (WCAG 2.3.3): the hairline is
     the time-remaining readout, and the global reduced-motion collapse would
     run it to completion in 0.001ms and leave it frozen at scaleX(0),
     asserting "expired" about a live receipt.

     The grid pill justifies this by pointing at the toolbar control surviving
     the receipt. The lightbox's top bar carries that control too (it rides in
     TbGlobalActions), and the Ctrl+Z binding this lightbox's own key handler
     keeps live, plus the hover/focus pause, survive as well. A 2px linear
     hairline is at the bottom of the vestibular-risk scale. */
  .r-progress::after {
    animation-duration: var(--r-drain-dur, 8000ms) !important;
  }
}
</style>
