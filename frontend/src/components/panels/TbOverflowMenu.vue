<template>
  <div ref="wrapEl" class="tbo-wrap" @keydown.esc="onEscape">
    <AppBarButton
      ref="triggerEl"
      class="tbo-trigger"
      icon="dots-horizontal"
      :open="open"
      tooltip="More actions"
      aria-haspopup="true"
      :aria-expanded="open ? 'true' : 'false'"
      @click="toggle"
    />
    <!-- The arrows, Home and End move between rows (`onMenuKeydown`, the
         shared menu surface's roving focus); the rows are real buttons, so
         Enter and Space are the browser's. -->
    <div
      v-if="open"
      ref="panelEl"
      class="ctx-menu tbo-panel"
      :class="`tbo-panel--${align}`"
      role="menu"
      aria-label="More actions"
      tabindex="-1"
      @keydown="onMenuKeydown"
    >
      <slot :close="close" />
    </div>
  </div>
</template>

<script setup>
// The toolbar's ⋯ overflow: where foldable controls land when the bar runs
// out of width.
//
// The panel is IN-PLACE (absolute inside the bar, the dq-tier-wrap pattern),
// deliberately NOT a teleported v-menu: teleport escapes the container, and
// the rows rely on the bar's `@container toolbar (…)` queries to appear
// exactly when their toolbar button folds. The fold is CSS both ways - every
// foldable control exists as a bar button AND as a slotted row with the same
// v-if, and the container queries flip which one is visible - so there is no
// ResizeObserver and no JS measurement anywhere.
//
// The trigger itself stays hidden until the host's first fold step (the host
// owns that rule; it knows its own ladder). Escape closes back to the
// trigger, a pointer press outside dismisses, and the rows are the one menu
// row, `.ctx-item` (styles/context-menu.css).

import { nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import AppBarButton from "../widgets/AppBarButton.vue";

defineProps({
  /**
   * Which edge the panel hangs from. `end` (the default) opens leftward and
   * suits a trigger near the bar's right side; `start` opens rightward, which
   * is what a trigger sitting near the LEFT edge needs - a 220px panel
   * right-anchored to it would open off-screen (the Duplicates bar's ⋯,
   * amendment #4).
   */
  align: {
    type: String,
    default: "end",
    validator: (value) => ["start", "end"].includes(value),
  },
});

const open = ref(false);
const wrapEl = ref(null);
const triggerEl = ref(null);
const panelEl = ref(null);

/**
 * Whether a row is drawn. A host's container queries can hide a slotted row
 * while its bar button is still on the bar, and focusing a hidden element is
 * a silent no-op. `checkVisibility` where the engine has it (every browser
 * and Electron this ships in); the row's own computed `display` otherwise.
 *
 * @param {HTMLElement} el
 * @returns {boolean}
 */
function isDrawn(el) {
  if (typeof el.checkVisibility === "function") return el.checkVisibility();
  return getComputedStyle(el).display !== "none";
}

function toggle() {
  if (open.value) {
    // Focus went into the panel when it opened, so closing must hand it back
    // to the trigger, or it falls to <body> with the panel it was in.
    close();
    return;
  }
  open.value = true;
  // Focus goes into the menu as it opens, onto the drawn row holding the
  // current value if one is checked, else the first drawn row, so the arrows
  // work at once. The panel itself only when no row is drawn.
  nextTick(() => {
    const panel = panelEl.value;
    const rows = panel
      ? [...panel.querySelectorAll(".ctx-item")].filter(isDrawn)
      : [];
    const row =
      rows.find((el) => el.getAttribute("aria-checked") === "true") ?? rows[0];
    (row ?? panel)?.focus?.();
  });
}

/**
 * Dismiss the panel. Escape (and a row's own close) return focus to the
 * trigger so the keyboard never has to hunt for where it went, and so does
 * the trigger's own toggle click (focus is in the panel by then).
 */
function close({ focusTrigger = true } = {}) {
  if (!open.value) return;
  open.value = false;
  if (focusTrigger) triggerEl.value?.focus?.();
}

/**
 * Escape is the menu's only while it is open. On the closed trigger, where
 * closing leaves the focus, it belongs to the host (the lightbox closes on it).
 */
function onEscape(event) {
  if (!open.value) return;
  event.stopPropagation();
  event.preventDefault();
  close();
}

/** A pointer press anywhere outside the wrap dismisses the panel. */
function onDocumentPointerDown(event) {
  if (!open.value) return;
  if (wrapEl.value?.contains?.(event.target)) return;
  open.value = false;
}

onMounted(() => {
  if (typeof document === "undefined") return;
  document.addEventListener("mousedown", onDocumentPointerDown);
});

onBeforeUnmount(() => {
  if (typeof document === "undefined") return;
  document.removeEventListener("mousedown", onDocumentPointerDown);
});

/**
 * The trigger element, for a host whose folded row opens a DIALOG rather than
 * toggling something: the dialog has to be told where to put focus back, and
 * below the fold the bar button that normally answers for that is
 * `display: none`, which cannot take focus.
 *
 * @returns {HTMLElement|null}
 */
function trigger() {
  return triggerEl.value?.el ?? null;
}

/**
 * Whether the panel is showing. A host whose surface owns the keyboard needs
 * this to tell "a key pressed inside my open menu" from "a key pressed with
 * the closed trigger focused" - the second one still belongs to the host.
 *
 * @returns {boolean}
 */
function isOpen() {
  return open.value;
}

defineExpose({ close, isOpen, trigger });
</script>

<style scoped>
.tbo-wrap {
  position: relative;
  display: none;
}

/* The trigger appears with the host's FIRST fold step, and the host owns that
   rule from its own ladder (`.dq-overflow` at dqbar ≤1180): only the host
   knows when its first control folds. The rule lives there rather than here
   because the breakpoint differs per bar. */

/* The in-place menu: the dq-tier-wrap positioning, the shared .ctx-menu surface. */
.tbo-panel {
  position: absolute;
  top: calc(100% + var(--space-2));
  z-index: var(--z-dropdown);
  min-width: 220px;
}

/* Which edge the panel hangs from; see the `align` prop. */
.tbo-panel--end {
  right: 0;
}

.tbo-panel--start {
  left: 0;
}
</style>
