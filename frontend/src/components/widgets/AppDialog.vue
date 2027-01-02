<template>
  <!-- width="auto": Vuetify's overlay box is otherwise nearly full-width, and
       the card's own --dialog-w-* width then sits at its left edge instead of
       the centre of the window.
       The key handler sits on the overlay root (it falls through, like
       aria-labelledby), not on the card: Vuetify focuses its content box, the
       card's parent, when the dialog has entered, and a key pressed there
       never passes through the card. The Tab wrap is bound to that content
       box itself (content-props), which is where focus sits on open. -->
  <v-dialog
    ref="dialogEl"
    :model-value="open"
    width="auto"
    :scrim="true"
    :persistent="persistent"
    :close-on-back="false"
    :transition="reducedMotion ? false : undefined"
    :aria-labelledby="title ? titleId : undefined"
    :content-props="{ onKeydown: onTabKeydown }"
    @update:model-value="(v) => !v && emit('close')"
    @keydown="onKeydown"
  >
    <div
      ref="cardEl"
      class="app-dialog"
      :class="[
        fullscreen ? 'app-dialog--fullscreen' : `app-dialog--${size}`,
      ]"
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

<script>
// Back (and Forward) with a dialog open closes the top dialog and keeps the
// page. Vuetify's own close-on-back reads only history entries the router
// pushed: it skips one written with `replace`, as the entry the app started
// on is, so Back there changed the page behind an open Settings. Every open
// AppDialog shares one handler on the router: the router's history reports a
// Back or Forward before any guard runs, and the guard then refuses that
// navigation (the router puts the address back) and hands it to the top dialog.
//
// The guard is a `beforeResolve` one, so it runs after every `beforeEach`:
// a menu's own close-on-back, which Vuetify adds when the menu mounts (after
// the dialog's guard, for a menu in a dialog), answers first. A menu over the
// top dialog is then the top overlay, and Back closes it alone; on an entry
// the router replaced, which the menu skips, the dialog and the page stay.

/** The open dialogs, the last one opened on top: what Back does to each. */
const openDialogs = [];
let stopBackHandler = null;

function startBackHandler(router) {
  const history = router.options.history;
  let fromHistory = false;
  let delta = 0;
  const stopListening = history.listen((_to, _from, info) => {
    fromHistory = true;
    delta = info.delta;
  });
  const removeGuard = router.beforeResolve((to) => {
    const isBack = fromHistory;
    fromHistory = false;
    const top = openDialogs.at(-1);
    if (!isBack || !top) return true;
    if (top.isTop()) top.back();
    // The router puts the address back after a refused Back, but not when the
    // entry's path redirects (an old /training-runs, kept in the tab across an
    // upgrade that made it a redirect): it follows that as a new navigation.
    // Put it back here as the router does for any other entry.
    if (to.redirectedFrom) history.go(delta ? -delta : -1, false);
    return false;
  });
  // An earlier guard that refused the navigation skipped this one; the next
  // navigation is not that Back.
  const removeAfter = router.afterEach(() => {
    fromHistory = false;
  });
  stopBackHandler = () => {
    stopListening();
    removeGuard();
    removeAfter();
    stopBackHandler = null;
  };
}

function addOpenDialog(entry, router) {
  if (!stopBackHandler) startBackHandler(router);
  openDialogs.push(entry);
}

function removeOpenDialog(entry) {
  const at = openDialogs.indexOf(entry);
  if (at === -1) return;
  openDialogs.splice(at, 1);
  if (!openDialogs.length) stopBackHandler?.();
}
</script>

<script setup>
import { getCurrentInstance, onUnmounted, ref, useId, watch } from "vue";
import { VDialog } from "vuetify/components";
import AppBarButton from "./AppBarButton.vue";
import { isImeKey } from "../../utils/keyboard";
import { reducedMotion } from "../../utils/reducedMotion";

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
// global CSS reduce rule cannot reach, so `reducedMotion` turns it off in the
// template.

const cardEl = ref(null);

// Focus goes back where it came from. Vuetify returns focus on close only to
// an activator it owns, and AppDialog opens from `open` with none, so a closed
// dialog left focus on <body>. Read when `open` turns true, before the dialog
// renders and anything in it takes focus.
let returnFocusTo = null;

/**
 * The control a dialog's opener stands for. An item in a Vuetify menu leaves
 * with its menu, which hands focus back to its trigger only on Tab, so the
 * trigger stands in for it: the activator Vuetify links to the menu's overlay
 * through aria-owns. A menu opened from an item of another menu repeats this.
 */
function standingOpener(el) {
  for (let menu = el.closest(".v-menu[id]"); menu; menu = el.closest(".v-menu[id]")) {
    const trigger = [...document.querySelectorAll("[aria-owns]")].find(
      (owner) => owner.getAttribute("aria-owns") === menu.id,
    );
    if (!trigger) return el;
    el = trigger;
  }
  return el;
}

watch(
  () => props.open,
  (open) => {
    if (!open) return;
    const active = document.activeElement;
    returnFocusTo =
      active instanceof HTMLElement && active !== document.body
        ? standingOpener(active)
        : null;
  },
  { immediate: true },
);

/**
 * Put focus back on the element that had it when the dialog opened, if it is
 * still in the document and focus is still in this dialog (or fell to <body>
 * with it). Focus the closing code moved elsewhere on purpose stays there.
 * Runs after the render that closed the dialog, when Vuetify has dropped its
 * focus trap, which would otherwise pull focus straight back in.
 */
function restoreFocus() {
  const target = returnFocusTo;
  returnFocusTo = null;
  if (!target?.isConnected) return;
  const active = document.activeElement;
  const stillHere =
    !active ||
    active === document.body ||
    !!cardEl.value?.closest(".v-overlay")?.contains(active);
  if (stillHere) target.focus({ preventScroll: true });
}

watch(
  () => props.open,
  (open, wasOpen) => {
    if (!open && wasOpen) restoreFocus();
  },
  { flush: "post" },
);

// Unmounted while open (a `v-if` on the dialog): its content, and the focus in
// it, are gone. After unmount, so Vuetify's trap has gone with the overlay.
onUnmounted(() => {
  if (props.open) restoreFocus();
});

// Back with this dialog on top closes it; a persistent one stays, and the
// page under it stays either way. No router (a test mount): nothing to do.
// The router is read as `$router`, as Vuetify reads it, not injected: a test
// that mocks vue-router with useRouter and useRoute only still mounts this.
const router = getCurrentInstance()?.proxy?.$router ?? null;
const dialogEl = ref(null);
const backEntry = {
  // Vuetify's own answer to whether an overlay sits over this one (a menu
  // opened in it): the stack its menus check before they close on Back.
  isTop: () => dialogEl.value?.globalTop !== false,
  back: () => {
    if (!props.persistent) emit("close");
  },
};

watch(
  () => props.open,
  (open) => {
    if (!router) return;
    if (open) addOpenDialog(backEntry, router);
    else removeOpenDialog(backEntry);
  },
  { immediate: true },
);

onUnmounted(() => removeOpenDialog(backEntry));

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
 * destructive accept only ever fires from its own button. Handled here, on the
 * dialog's own overlay (Vuetify's content box, which takes focus when the
 * dialog opens, and the card in it), so every AppDialog gets it and no
 * page-level Escape owner is consulted first. `accept` only fires for dialogs
 * that listen for it.
 */
function onKeydown(e) {
  // An input method's Escape is still stopped, or Vuetify's window listener
  // closes the dialog.
  const composing = isImeKey(e);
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

// What Tab can land on: Vuetify's focusableChildren() list plus a player with
// its own controls (a training sample's clip), kept to elements that are drawn.
const TABBABLE =
  "button, [href], input:not([type='hidden']), select, textarea, [tabindex], audio[controls], video[controls]";

const isPlayer = (el) => el instanceof HTMLMediaElement && el.controls;

function isDrawn(el, root) {
  for (let node = el; node && node !== root; node = node.parentElement) {
    if (getComputedStyle(node).display === "none") return false;
  }
  return getComputedStyle(el).visibility !== "hidden";
}

/**
 * Tab and Shift+Tab wrap inside the dialog. Vuetify's retain-focus wraps a
 * focus that has already left, to the first or last focusable element, without
 * asking whether it is drawn. A pane hidden with v-show (the Settings panes)
 * then holds the last one, focus() on it does nothing, and Shift+Tab from the
 * first control lands on the page behind. So the two ends are wrapped here,
 * from the drawn elements, before focus leaves. Bound to the overlay's content
 * box, which holds focus when the dialog opens.
 *
 * A player's own controls are the exception: focus on any of them reports as
 * the <audio> or <video>, so the browser walks them and then the stops around
 * it. If that walk leaves the dialog, Vuetify's retain-focus brings it back.
 */
function onTabKeydown(e) {
  if (e.key !== "Tab" || e.ctrlKey || e.metaKey || e.altKey) return;
  // A descendant that used Tab itself (a typeahead accepting a match).
  if (e.defaultPrevented) return;
  const active = document.activeElement;
  if (isPlayer(active)) return;
  const root = e.currentTarget;
  // A player is a stop unless tabindex takes it out; its tabIndex reads -1
  // in some engines even with controls.
  const stops = [...root.querySelectorAll(TABBABLE)].filter(
    (el) =>
      !el.disabled &&
      (el.tabIndex >= 0 || (isPlayer(el) && !el.hasAttribute("tabindex"))) &&
      isDrawn(el, root),
  );
  if (!stops.length) return;
  const first = stops[0];
  const last = stops[stops.length - 1];
  let to = null;
  if (e.shiftKey && (active === first || active === root)) to = last;
  else if (!e.shiftKey && active === last) to = first;
  if (!to) return;
  e.preventDefault();
  to.focus();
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
