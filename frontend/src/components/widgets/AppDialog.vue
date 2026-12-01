<template>
  <!-- width="auto": Vuetify's overlay box is otherwise nearly full-width, and
       the card's own --dialog-w-* width then sits at its left edge instead of
       the centre of the window. -->
  <v-dialog
    :model-value="open"
    width="auto"
    :scrim="true"
    :persistent="persistent"
    :transition="reducedMotion ? false : undefined"
    :aria-labelledby="title ? titleId : undefined"
    @update:model-value="(v) => !v && emit('close')"
  >
    <div
      class="app-dialog"
      :class="[
        fullscreen ? 'app-dialog--fullscreen' : `app-dialog--${size}`,
      ]"
      @keydown="onKeydown"
    >
      <header class="app-dialog__header">
        <div class="app-dialog__titlewrap">
          <h2 :id="titleId" class="app-dialog__title">{{ title }}</h2>
          <span v-if="subtitle || $slots.subtitle" class="app-dialog__subtitle"
            ><slot name="subtitle">{{ subtitle }}</slot></span
          >
        </div>
        <div class="app-dialog__actions">
          <slot name="header-right" />
          <AppBarButton
            icon="close"
            :icon-size="20"
            tooltip="Close"
            @click="emit('close')"
          />
        </div>
      </header>
      <div
        :class="['app-dialog__body', { 'app-dialog__body--flush': !padBody }]"
      >
        <slot />
      </div>
      <footer v-if="$slots.footer" class="app-dialog__footer">
        <slot name="footer" />
      </footer>
    </div>
  </v-dialog>
</template>

<script setup>
import { useId } from "vue";
import { VDialog } from "vuetify/components";
import AppBarButton from "./AppBarButton.vue";

const props = defineProps({
  open: { type: Boolean, default: false },
  title: { type: String, default: "" },
  subtitle: { type: String, default: "" },
  // One of four width steps (--dialog-w-*). Never a pixel width at a call
  // site: that is how sixteen widths accumulated (docs/design/buttons.md).
  size: {
    type: String,
    default: "md",
    validator: (v) => ["sm", "md", "lg", "xl", "2xl"].includes(v),
  },
  // When false the body is flush (no padding) - used by the two-pane Settings
  // dialog where the nav rail and content own their own padding.
  padBody: { type: Boolean, default: true },
  persistent: { type: Boolean, default: false },
  // Near-viewport-sized dialog for working surfaces (Compare) where the
  // content is the point and a fixed width would waste the screen.
  fullscreen: { type: Boolean, default: false },
});

const emit = defineEmits(["close", "accept"]);

// The dialog names itself: Vuetify puts role="dialog" on the overlay root but
// wires no name, so the heading's id is passed through as aria-labelledby.
const titleId = useId();

// Vuetify's default dialog transition is a Web Animations call, which the
// global CSS reduce rule cannot reach, so reduced motion turns it off here.
const reducedMotion =
  typeof window !== "undefined" &&
  !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

// `update:model-value` is the one close source. Vuetify emits `click:outside`
// even on a persistent dialog (it only stops closing itself), which let a stray
// click dismiss the folder-mapping wizard, and on a non-persistent one it
// doubled the close `update:model-value` already reports.

// Enter is inert wherever the key already means something: multiline fields,
// buttons and links (native activation must win, so Enter on Cancel cancels),
// selects, disclosure summaries, and ARIA text boxes.
const ENTER_EXEMPT =
  "textarea, select, button, a[href], summary, [contenteditable='true'], [role='textbox']";

/**
 * The dialog keyboard contract (owner decision, 2026-07-29 - see
 * docs/frontend_architecture.md "App* design-system primitives"): Escape
 * dismisses, plain Enter accepts. `persistent` suppresses both, so a
 * destructive accept only ever fires from its own button. Handled here, on the dialog's own subtree,
 * so every AppDialog gets it and no page-level Escape owner is consulted
 * first. `accept` only fires for dialogs that listen for it.
 */
function onKeydown(e) {
  // The Enter or Escape that commits or cancels an input method's composition
  // is the input method's. Safari sends it with isComposing false and keyCode
  // 229. Escape is still stopped, or Vuetify's window listener closes the dialog.
  const composing = e.isComposing || e.keyCode === 229;
  if (e.key === "Escape") {
    if (props.persistent) return;
    e.stopPropagation();
    if (composing) return;
    emit("close");
    return;
  }
  if (e.key !== "Enter" || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
  if (composing) return;
  if (props.persistent) return;
  // A descendant that handled Enter itself (e.g. a role="radio" row) has
  // already preventDefault-ed; respect that instead of double-acting.
  if (e.defaultPrevented) return;
  const el = e.target instanceof Element ? e.target : null;
  if (el && el.closest(ENTER_EXEMPT)) return;
  e.preventDefault();
  emit("accept");
}
</script>

<style scoped>
/* A dialog is the highest elevation in the app: the --surface fill, --elevation-4
   shadow, --radius-lg corners, over the v-dialog scrim. The title bar is a real
   header row - title left, actions + an inline ghost close button right - never a
   floating circular FAB. Same chrome language as the toolbar popovers, one
   elevation level up. */
.app-dialog {
  display: flex;
  flex-direction: column;
  max-height: 100%;
  overflow: hidden;
  max-width: 100%;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-lg);
  box-shadow: var(--elevation-4);
}

.app-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-5);
  flex-shrink: 0;
  /* 16px left onto the shared gutter; the right stays 12px, where the 32px
     close button's own inset carries the edge (docs/design/buttons.md). */
  padding: var(--space-4) var(--space-4) var(--space-4) var(--space-5);
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}

.app-dialog__titlewrap {
  display: flex;
  align-items: baseline;
  gap: var(--space-4);
  min-width: 0;
}

.app-dialog__title {
  margin: 0;
  font-size: var(--text-lg);
  font-weight: var(--weight-semibold);
  letter-spacing: 0.01em;
  line-height: var(--leading-tight);
}

.app-dialog__subtitle {
  font-size: var(--text-xs);
  font-family: var(--font-mono);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.app-dialog__actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-shrink: 0;
}

.app-dialog--sm {
  width: var(--dialog-w-sm);
}
.app-dialog--md {
  width: var(--dialog-w-md);
}
.app-dialog--lg {
  width: var(--dialog-w-lg);
}
.app-dialog--xl {
  width: var(--dialog-w-xl);
}
.app-dialog--2xl {
  width: var(--dialog-w-2xl);
}

/* One 16px gutter with the footer. The body spaces its own children with
   `gap`: a field must not carry a trailing margin, which would stack under
   this padding as dead space. */
.app-dialog__body {
  overflow-y: auto;
  padding: var(--space-5);
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
}

/* The body scrolls, not its children: a child that scrolls itself would
   otherwise be squeezed by the column before the body ever overflows. */
.app-dialog:not(.app-dialog--fullscreen)
  > .app-dialog__body:not(.app-dialog__body--flush)
  > * {
  flex-shrink: 0;
}

/* A working surface, not a form: take (nearly) the whole viewport and let the
   body flex, so the content decides its own internal scrolling. */
.app-dialog--fullscreen {
  width: min(1800px, 96vw);
  height: 94vh;
}

.app-dialog--fullscreen .app-dialog__body {
  flex: 1;
  min-height: 0;
}

.app-dialog__body--flush {
  padding: 0;
  overflow: hidden;
  display: flex;
  flex-direction: row;
  gap: 0;
  min-height: 0;
}

.app-dialog__footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-4);
  flex-shrink: 0;
  padding: var(--space-4) var(--space-5);
  border-top: 1px solid rgb(var(--v-theme-divider));
}
</style>
