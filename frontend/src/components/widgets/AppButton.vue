<template>
  <component
    :is="href ? 'a' : 'button'"
    ref="rootEl"
    :type="href ? undefined : 'button'"
    :href="href || undefined"
    :class="[
      'app-btn',
      `app-btn--${variant}`,
      `app-btn--${size}`,
      {
        'app-btn--icon-only': iconOnly,
        'app-btn--loading': loading,
        'app-btn--block': block,
        'app-btn--on-dark': onDark,
      },
    ]"
    :disabled="href ? undefined : disabled || loading"
    :aria-busy="loading ? 'true' : undefined"
    :aria-label="iconOnly && tooltip ? tooltip : undefined"
    :aria-keyshortcuts="keyShortcut"
  >
    <!-- One string, both jobs: an icon-only button's tooltip is also its
         name, so the two cannot drift. An explicit `aria-label` still wins
         (fallthrough attrs override this binding) where they differ on
         purpose; on a labelled button the tip describes instead. -->
    <Tooltip
      v-if="tooltip"
      :text="tooltip"
      activator="parent"
      :location="tooltipLocation"
      :describe="!iconOnly"
    />
    <!-- `icon` overrides `iconLeft` for the rare glyph that is not in mdi (the
         ai-toolkit mark). Loading still wins over both: a spinner replacing the
         icon is how this button says it is busy, whichever glyph it wears. -->
    <span
      v-if="!loading && $slots.icon"
      :class="['app-btn__icon', 'app-btn__icon--custom']"
    >
      <slot name="icon" :size="size === 'sm' ? 16 : 18" />
    </span>
    <v-icon
      v-else-if="loading || iconLeft"
      :size="size === 'sm' ? 16 : 18"
      :class="['app-btn__icon', { 'mdi-spin': loading }]"
    >
      {{ loading ? "mdi-loading" : `mdi-${iconLeft}` }}
    </v-icon>
    <span v-if="!iconOnly" class="app-btn__label"><slot /></span>
    <!-- ↵ is drawn as an icon in a cap taller than it is wide, as the key
         is: the character renders as a speck, and some mono faces lack it. -->
    <span v-if="keyHint" class="app-btn__keys" aria-hidden="true"
      ><kbd
        v-for="cap in keyCaps"
        :key="cap"
        :class="['app-btn__key', { 'app-btn__key--enter': cap === 'enter' }]"
        ><v-icon
          v-if="cap === 'enter'"
          :size="size === 'sm' ? 12 : 14"
          icon="mdi-subdirectory-arrow-left"
        /><template v-else>{{ cap }}</template></kbd
      ></span
    >
  </component>
</template>

<script setup>
import { computed, ref } from "vue";
import { VIcon } from "vuetify/components";
import { useRefocusAfterLoading } from "../../utils/dom";
import Tooltip from "./Tooltip.vue";

const props = defineProps({
  // primary (amber accent, the key action) | secondary (neutral) |
  // outline (bordered, no fill) | danger (error) | ghost (transparent) |
  // save (teal, the verb that keeps unsaved changes).
  // Amber acts, olive selects: there is no olive button.
  variant: { type: String, default: "secondary" },
  size: { type: String, default: "md" }, // md | sm
  iconLeft: { type: String, default: "" },
  iconOnly: { type: Boolean, default: false },
  // Full width of its container, for a panel-width key action.
  block: { type: Boolean, default: false },
  // On a ground that stays dark in both themes: the lightbox, a scrim over a
  // picture, a dark-surface card (docs/design/buttons.md, "The on-dark context").
  onDark: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false },
  // Renders an `<a>` instead, for a key action that leaves the app (an
  // external sign-up page). Pass `target` and `rel` as attributes. A link
  // cannot be disabled, so `disabled` and `loading` do not apply to it.
  href: { type: String, default: "" },
  // Pending / in-flight. NOT the same thing as `disabled`: "working", not "not
  // allowed" (visual-language.md §11). Forces the button disabled so a second
  // click cannot fire (issue #647), swaps the leading icon for the shared
  // spinner, and leaves the label alone. There is deliberately no loading-text
  // prop: the label is the accessible name and must not change mid-flight.
  loading: { type: Boolean, default: false },
  // The tip, and an icon-only button's accessible name (docs/design/buttons.md,
  // "Tooltips"). Never a native `title`: that reaches neither keyboard nor touch.
  tooltip: { type: String, default: "" },
  tooltipLocation: { type: String, default: "top" },
  // The visible shortcut affordance from the dialog keyboard contract:
  // "enter" wears the ↵ icon, "ctrl+enter" a Ctrl cap beside it and "esc"
  // Esc; any other single key (e.g. "s" on the dedup Keep separate) wears its
  // own uppercase label. A shortcut shown
  // next to the action it triggers is the only kind anyone discovers.
  keyHint: { type: String, default: "" },
});

// One cap per key of the chord; "enter" is drawn as the icon.
const keyCaps = computed(() =>
  props.keyHint === "enter"
    ? ["enter"]
    : props.keyHint === "ctrl+enter"
      ? ["Ctrl", "enter"]
      : [props.keyHint === "esc" ? "Esc" : props.keyHint.toUpperCase()],
);

const keyShortcut = computed(() =>
  props.keyHint === "enter"
    ? "Enter"
    : props.keyHint === "ctrl+enter"
      ? "Control+Enter"
      : props.keyHint === "esc"
        ? "Escape"
        : props.keyHint
          ? props.keyHint.toUpperCase()
          : undefined,
);

const rootEl = ref(null);
useRefocusAfterLoading(() => props.loading, rootEl);

/**
 * Put the keyboard on this button.
 *
 * Exposed for the dialogs that have to place initial focus deliberately rather
 * than let the browser pick. `KeepCoverOnlyDialog` focuses its Cancel on open,
 * because the user arrives from the duplicate queue with Enter under their
 * finger. Reaching through `$el` would work, but it hides that intent.
 */
function focus() {
  rootEl.value?.focus();
}

defineExpose({ focus });
</script>

<style scoped>
.app-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  font-family: var(--font-ui);
  font-weight: var(--weight-medium);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  white-space: nowrap;
  text-decoration: none;
  transition:
    background var(--dur-1) var(--ease-standard),
    border-color var(--dur-1) var(--ease-standard),
    color var(--dur-1) var(--ease-standard),
    background-image var(--dur-1) var(--ease-standard);
}

.app-btn--md {
  height: var(--control-h);
  padding: 0 var(--space-5);
  font-size: var(--text-base);
}

.app-btn--sm {
  height: var(--control-h-sm);
  padding: 0 var(--space-4);
  font-size: var(--text-sm);
}

.app-btn--icon-only.app-btn--md {
  width: var(--control-h);
  padding: 0;
}
.app-btn--icon-only.app-btn--sm {
  width: var(--control-h-sm);
  padding: 0;
}

.app-btn--block {
  display: flex;
  width: 100%;
}

/* ON DARK: the ground stays dark in both themes, so the theme's own values are
   the light theme's wrong ones there. The context swaps the tokens the variants
   read wherever a token exists: the bright amber (#1413), the
   dark-surface ink for the quiet and outlined labels and the hover wash (the
   focus ring is one blue on every ground). Custom properties holding var()
   resolve where they are declared, so `--hover-wash` and `--hover-neutral` are
   restated here
   rather than inherited from the theme root. The neutral fill is the ink at
   16%, which is the dark theme's own `cancel-button` to within a shade. */
.app-btn--on-dark {
  --v-theme-accent: var(--v-theme-dark-surface-accent);
  --v-theme-on-surface: var(--v-theme-on-dark-surface);
  --v-theme-cancel-button-text: var(--v-theme-on-dark-surface);
  --hover-wash: rgba(var(--v-theme-on-dark-surface), 0.16);
  --hover-neutral: linear-gradient(
    rgba(var(--v-theme-on-dark-surface), 0.16),
    rgba(var(--v-theme-on-dark-surface), 0.16)
  );
}
/* The neutral fill and the outline have no theme token to remap onto: their
   dark-ground values are washes of the ink, so they are set here. */
.app-btn--on-dark.app-btn--secondary {
  background-color: rgba(var(--v-theme-on-dark-surface), 0.16);
}
.app-btn--on-dark.app-btn--outline {
  border-color: rgba(var(--v-theme-on-dark-surface), 0.28);
}

/* Both spellings of "not allowed" fade the same way. `aria-disabled`, not the
   attribute, is how this app marks a control that is blocked FOR A REASON
   (UndoControl, ActionReceipt, ReviewDecisionBar): the button keeps its place
   in the tab order, so the `aria-describedby` reason it points at stays
   reachable by keyboard. It still has to LOOK disabled, which is why it shares
   this fade and why every variant's hover below excludes it: a control that
   lights up under the pointer promises a press that will not land. */
.app-btn:disabled,
.app-btn[aria-disabled="true"] {
  opacity: var(--opacity-disabled);
  cursor: not-allowed;
}

/* PENDING is not DISABLED. A disabled control is "not allowed" and may legally
   fade (WCAG 1.4.3 exempts it); a pending one is the only thing telling the user
   their click landed, so its label has to stay legible. Group opacity cannot do
   that on a filled variant: the whole button composites toward the surface, so
   white on the light `accent` fill measures 4.75:1 at full opacity, 3.97:1 at
   0.9, 2.70:1 at 0.7 and 1.67:1 at the disabled 0.38. The white-label rule
   (visual-language.md §4) only survives above ~0.97, i.e. there is no dim that is
   both perceptible and legal. So pending does not dim. `progress`, not
   `not-allowed`: the button is busy, the rest of the surface is still live. */
.app-btn--loading:disabled {
  opacity: 1;
  cursor: progress;
}

/* Primary - amber accent, the key action. A filled control's hover darkens
   the fill 20% (`--hover-shade`, a background-image), which leaves the label
   alone and lifts white on amber from 4.75 to 6.74:1 (light) and 3.41 to
   5.01:1 (dark). */
.app-btn--primary {
  background-color: rgb(var(--v-theme-accent));
  color: rgb(var(--v-theme-on-accent));
}
.app-btn--primary:not(:disabled):not([aria-disabled="true"]):hover,
.app-btn--save:not(:disabled):not([aria-disabled="true"]):hover,
.app-btn--danger:not(:disabled):not([aria-disabled="true"]):hover {
  background-image: var(--hover-shade);
}

/* Secondary - neutral. The Cancel partner. Its hover lightens in dark and
   darkens in light (`--hover-neutral`): a darkened grey on a dark panel vanishes. */
.app-btn--secondary {
  background-color: rgb(var(--v-theme-cancel-button));
  color: rgb(var(--v-theme-cancel-button-text));
}
.app-btn--secondary:not(:disabled):not([aria-disabled="true"]):hover {
  background-image: var(--hover-neutral);
}

/* Outline - the neutral without a fill, for page surfaces: queue rows, cards,
   in-grid trays (a toolbar takes AppBarButton). Inside a dialog or popover the neutral is the
   filled `secondary` instead (buttons.md, #1673). */
.app-btn--outline {
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  border-color: rgb(var(--v-theme-border));
}
.app-btn--outline:not(:disabled):not([aria-disabled="true"]):hover {
  background: var(--hover-wash);
}

/* Danger: destructive. `on-error`, not a hardcoded #fff. Both themes author
   `error: #b0392b` with `on-error: #f7f1ea`, the warm near-white, at 5.40:1:
   every status fill is one value in both themes. The comment here once
   claimed the pair flipped to the warm near-black in dark, which was never
   true of `error` (only `warning` takes a dark label). Recorded because a stale contrast note is the kind of
   thing that gets "corrected" by changing the value instead of the note. */
.app-btn--danger {
  background-color: rgb(var(--v-theme-error));
  color: rgb(var(--v-theme-on-error));
}

/* Save - teal, the verb that keeps what is not saved yet. Teal means that and
   nothing else on a button (visual-language.md §4), so this is never a second
   key action: amber stays the one per surface, and the two sit together in
   the Workflow tab's footer. `on-tertiary` on the fill is 4.85:1. */
.app-btn--save {
  background-color: rgb(var(--v-theme-tertiary));
  color: rgb(var(--v-theme-on-tertiary));
}

/* Ghost - transparent, recedes until hovered. */
.app-btn--ghost {
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.7);
}
.app-btn--ghost:not(:disabled):not([aria-disabled="true"]):hover {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-on-surface));
}

.app-btn__icon {
  flex-shrink: 0;
}

/* A slotted glyph is a bare <svg>, which is inline and would sit on the text
   baseline rather than centred against the label. `<v-icon>` handles this for
   itself; this box does it for anything else. */
.app-btn__icon--custom {
  display: inline-flex;
  align-items: center;
}

/* A chord's caps sit side by side; the global `kbd + kbd` rule spaces them. */
.app-btn__keys {
  flex-shrink: 0;
  display: inline-flex;
}

/* The key-hint badge. currentColor keeps it legible on every variant fill.
   The glyph and border are at 90%: 0.55 opacity on the whole chip measured
   2.6:1 on amber (2.1:1 dark). A fixed height, so the ↵ icon and the Esc
   text sit in equal boxes. */
.app-btn__key {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  box-sizing: border-box;
  height: var(--kbd-h-button);
  padding: 0 var(--kbd-side-tight);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  line-height: var(--kbd-leading);
  /* Centre on the capitals, not the line box: the mono face's empty
     descender room otherwise floats Esc a pixel high in the fixed height. */
  text-box: trim-both cap alphabetic;
  color: color-mix(in srgb, currentColor 90%, transparent);
  border: 1px solid currentColor;
  border-radius: var(--radius-sm);
  /* No wash (owner, 2026-10-28): the global `kbd` fill would add one. */
  background: none;
}
.app-btn--sm .app-btn__key {
  height: var(--kbd-h-button-sm);
}
/* Enter is a tall key: a cap a step narrower than it is high, the icon
   centred in it. */
.app-btn__key--enter {
  justify-content: center;
  width: calc(var(--kbd-h-button) - var(--space-1));
  padding: 0;
}
.app-btn--sm .app-btn__key--enter {
  width: calc(var(--kbd-h-button-sm) - var(--space-1));
}
/* No keyboard to hint at, and the wider chip pushes dialog buttons to wrap. */
@media (hover: none) and (pointer: coarse) {
  .app-btn__keys {
    display: none;
  }
}

/* The spinner keeps spinning under reduced motion. It is a status readout, not
   decoration - the same exception ActionReceipt's countdown hairline takes
   (visual-language.md §10). The global reset in design-tokens.css zeroes
   animation-duration and iteration-count on `*` and `*::before`, which freezes
   this into a static broken ring that reads as a rendering fault. @mdi/font puts
   the animation on `::before`, so that is what is restored; specificity beats the
   universal reset even though both are !important. A 16px rotating glyph is not
   a vestibular trigger. */
@media (prefers-reduced-motion: reduce) {
  .app-btn--loading .app-btn__icon.mdi-spin::before {
    animation-duration: 2s !important;
    animation-iteration-count: infinite !important;
  }
}
</style>
