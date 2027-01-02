<script setup>
/**
 * The toolbar history control - the persistent half of undo/redo.
 *
 * An undo/redo icon pair plus a chevron, in the main toolbar, which is in the
 * same place in the Electron shell and in the browser. The receipt is transient
 * and lives over the grid; this is what carries undo once the pill is gone, and
 * it is where the shortcut gets taught after that.
 *
 * Behaviour from the owner's "Undo / Redo System" design:
 *
 *   • Disabled-looking until there is history, but never `disabled`: the design
 *     requires the buttons to stay tabbable and to keep their tooltip
 *     ("Nothing to undo"), both of which the native attribute discards. So
 *     `aria-disabled` + a guarded handler, with the repo's own 35% disabled
 *     treatment applied by hand.
 *   • The tooltip names the exact step and its shortcut.
 *   • The chevron opens a History popover: newest first, hovering (or arrowing
 *     onto) a step previews how far back you would go by highlighting every
 *     step that would be undone, and activating it undoes to that step.
 *   • Steps that have been undone stay visible, struck through, until a new
 *     action supersedes them.
 *   • A step that touched one picture shows that picture beside its row, so
 *     "Moved 1 picture to the Scrapheap" says which one.
 *
 * Keyboard: the list is buttons in tab order, and ArrowDown/ArrowUp, Home and
 * End also move between them, so a long history is not one Tab per row. The
 * preview follows focus as well as hover, so a keyboard user sees the same
 * range a mouse user does.
 */
import { computed, nextTick, ref, watch } from "vue";
import { useRouter } from "vue-router";

import { getOperationPictures } from "../../api/operations";
import { pictureThumbnailUrl } from "../../api/pictures";
import { isReadOnly } from "../../utils/apiClient";
import { onMenuKeydown } from "../../utils/menuKeyboard";
import AppBarButton from "../widgets/AppBarButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import {
  formatOperationTime,
  iconForOpType,
  summarizeOperation,
  useOperationStore,
} from "../../stores/useOperationStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import {
  isApplePlatform,
  redoKeyHint,
  undoKeyHint,
} from "../../utils/shortcutHints";

const store = useOperationStore();
const userPrefs = useUserPrefsStore();
const router = useRouter();

const menuOpen = ref(false);
/**
 * The oldest step the pointer/focus is previewing, held by operation ID rather
 * than by list position: a refresh landing while the popover is open would
 * otherwise leave the highlight describing a different range than the one the
 * user is looking at.
 */
const previewId = ref(null);
const listEl = ref(null);
// The chevron cannot carry its own template ref: Vuetify's activator slot props
// already bind one (`mergeProps({ ref: activatorRef }, …)` in VOverlay), and a
// literal `ref` on the same element would win and break the menu's anchoring.
// Reach it through the component root instead.
const rootEl = ref(null);

function focusChevron() {
  rootEl.value?.querySelector?.(".uc-btn--chevron")?.focus?.();
}

const past = computed(() => store.past);
const future = computed(() => store.future);

const undoKeys = undoKeyHint();
const redoKeys = redoKeyHint();

// A read-only (share-token) session keeps the control MOUNTED and inert rather
// than hiding it: the demo has to show that undo exists. There is nothing to
// soften here - `/operations*` is owner-only, so the store never reads a stack
// and every affordance below states that reason instead of implying an empty
// history. Same `aria-disabled` treatment as "nothing to undo", so the buttons
// stay tabbable and keep explaining themselves.
const UNAVAILABLE = "only available in your own library";
const canUndo = computed(
  () => store.canUndo && !store.busy && !isReadOnly.value,
);
const canRedo = computed(
  () => store.canRedo && !store.busy && !isReadOnly.value,
);

/** What one Ctrl+Z would take back right now, for the tooltip. */
const undoLabel = computed(() =>
  store.nextUndo ? summarizeOperation(store.nextUndo) : "Nothing to undo",
);
const redoLabel = computed(() =>
  store.nextRedo ? summarizeOperation(store.nextRedo) : "Nothing to redo",
);

// The undo target can quietly become another tab's action: an external
// operation updates the stack silently (the receipt only narrates this
// client's own work), so the affordance has to say so before it reverts
// something the user never did.
const undoTitle = computed(() => {
  if (isReadOnly.value) return `Undo is ${UNAVAILABLE}`;
  if (!store.nextUndo) return `Nothing to undo (${undoKeys.join("+")})`;
  const where = store.nextUndoIsExternal ? "Changed elsewhere: " : "";
  return `Undo: ${where}${undoLabel.value} (${undoKeys.join("+")})`;
});
const redoTitle = computed(() => {
  if (isReadOnly.value) return `Redo is ${UNAVAILABLE}`;
  return store.nextRedo
    ? `Redo: ${redoLabel.value} (${redoKeys.join("+")})`
    : `Nothing to redo (${redoKeys.join("+")})`;
});

// The standard attribute for "this control has a keyboard shortcut". It
// survives the visual keycaps being aria-hidden and is read on focus, which
// `title` never is.
const undoKeyShortcut = isApplePlatform() ? "Meta+Z" : "Control+Z";
const redoKeyShortcut = isApplePlatform() ? "Shift+Meta+Z" : "Control+Y";

/** Rows, newest first: the redo side struck through, then the undo stack. */
const rows = computed(() => {
  const undoneRows = future.value.map((op) => ({
    op,
    kind: "future",
    index: -1,
  }));
  const appliedRows = past.value.map((op, index) => ({
    op,
    kind: "past",
    index,
  }));
  return [...undoneRows, ...appliedRows];
});

/** Where the previewed step currently sits in the stack, or -1. */
const previewIndex = computed(() =>
  previewId.value == null
    ? -1
    : past.value.findIndex((op) => op?.id === previewId.value),
);

/** How many steps the current preview would undo. */
const previewSteps = computed(() =>
  previewIndex.value < 0 ? 0 : previewIndex.value + 1,
);

const footerText = computed(() => {
  // "Choose", not "Click": the list is fully keyboard-operable and this is the
  // only sentence that says how to use it.
  if (previewSteps.value === 0) return "Choose a step to undo back to it";
  return `Undo ${previewSteps.value} step${previewSteps.value === 1 ? "" : "s"}`;
});

/** A past row is in the preview range when it is at or above the previewed one. */
function willUndo(row) {
  if (row.kind !== "past") return false;
  if (previewIndex.value < 0) return false;
  return row.index <= previewIndex.value;
}

/** How many steps activating this row would undo (for its accessible name). */
function rowSteps(row) {
  return row.kind === "past" ? row.index + 1 : 0;
}

function preview(row) {
  previewId.value = row.kind === "past" ? row.op.id : null;
  if (hasPicturePreview(row)) loadStepPicture(row.op.id);
}

/**
 * The one picture each step touched, by operation id: its id, or null when
 * there is none to show. Unset until the row is hovered or focused.
 */
const stepPictures = ref({});

/**
 * A step that deletes one picture from a stack also records the pictures it
 * renumbered, so its `target_count` is above one and only the server's
 * sentence says that one picture went.
 */
const ONE_TO_SCRAPHEAP = /(?:^Moved| \u00b7) 1 picture to the Scrapheap$/;

function hasPicturePreview(row) {
  if (row.kind !== "past") return false;
  return (
    Number(row.op.target_count) === 1 ||
    ONE_TO_SCRAPHEAP.test(String(row.op.summary ?? ""))
  );
}

/** Read on hover, ahead of the tooltip's delay, so the tip opens filled. */
async function loadStepPicture(operationId) {
  if (stepPictures.value[operationId] !== undefined) return;
  try {
    const step = await getOperationPictures(operationId);
    stepPictures.value[operationId] =
      step?.picture_count === 1 ? (step.picture_ids?.[0] ?? null) : null;
  } catch (e) {
    console.warn(
      `UndoControl: no picture for operation ${operationId}; ` +
        "its row is shown without a preview",
      e,
    );
    stepPictures.value[operationId] = null;
  }
}

/** Versioned by the newest step, or a rotate shows the picture as it was. */
function stepPictureUrl(operationId) {
  return pictureThumbnailUrl(stepPictures.value[operationId], {
    version: `history-${past.value[0]?.id}`,
  });
}

function rowIcon(op) {
  return iconForOpType(op?.op_type);
}

function rowLabel(op) {
  return summarizeOperation(op);
}

function rowTime(op) {
  return formatOperationTime(op?.created_at, userPrefs.dateFormat);
}

function onUndo() {
  if (!canUndo.value) return;
  store.undo();
}

function onRedo() {
  if (!canRedo.value) return;
  store.redo();
}

async function onPick(row) {
  if (row.kind !== "past" || store.busy) return;
  menuOpen.value = false;
  previewId.value = null;
  // Vuetify restores focus to the activator on Esc and on Tab-past-the-last
  // focusable, but not on a programmatic close: without this the row button is
  // unmounted under the keyboard and focus lands on <body> (WCAG 2.4.3).
  await nextTick();
  focusChevron();
  await store.undoTo(row.op.id);
}

/**
 * The operation ids an undo refusal asked History to open on, held until the
 * popover's rows are in the DOM, then cleared.
 */
let recoveryIds = null;

/**
 * The popover is opened long after mount, and Vuetify keeps menu content in the
 * DOM once it has been opened, so the read is driven by the open flag rather
 * than by `onMounted` - otherwise the list would show whatever the stack looked
 * like the first time it was opened.
 */
watch(menuOpen, async (isOpen) => {
  previewId.value = null;
  stepPictures.value = {};
  if (!isOpen) {
    recoveryIds = null;
    return;
  }
  store.refresh({ narrate: false });
  await nextTick();
  if (recoveryIds) {
    focusRecoveryStep();
    return;
  }
  // Focus the newest undoable step so the popover is operable from the keyboard
  // the moment it opens.
  listEl.value?.querySelector?.("button.uc-row--past")?.focus?.();
});

/**
 * Focus, and so preview, the step an undo refusal named: the range "undo back
 * to it" would take, ready for one Enter. The deepest row of the step's ids,
 * so a bulk action shown as several rows is covered whole. A step older than
 * the popover's list falls back to the newest row.
 */
function focusRecoveryStep() {
  const ids = new Set(recoveryIds ?? []);
  recoveryIds = null;
  let index = -1;
  past.value.forEach((op, at) => {
    if (ids.has(op?.id)) index = at;
  });
  const buttons = listEl.value?.querySelectorAll?.("button.uc-row--past") ?? [];
  const target = buttons[index >= 0 ? index : 0];
  target?.focus?.();
  if (index >= 0) previewId.value = past.value[index].id;
}

/**
 * Act on the store's recovery hand-off: the action on an "undo not on its own"
 * notice. History opens on the step; the Scrapheap opens as a view.
 */
watch(
  () => store.recoveryRequest,
  async (request) => {
    if (!request) return;
    if (request.kind === "scrapheap") {
      try {
        await router?.push({ name: "scrapheap" });
      } catch (e) {
        console.warn("UndoControl: could not open the Scrapheap", e);
      }
      return;
    }
    if (request.kind !== "history") return;
    recoveryIds = request.operationIds ?? [];
    if (!menuOpen.value) {
      menuOpen.value = true;
      return;
    }
    await nextTick();
    focusRecoveryStep();
  },
);

// The notice's Open asks for the list. The lightbox mounts a second control
// over the grid's, but its own notice has no Open.
watch(
  () => store.historyRequests,
  () => {
    menuOpen.value = true;
  },
);

defineExpose({
  /** Open the History popover (for a future menu/command-palette entry). */
  openHistory() {
    menuOpen.value = true;
  },
});
</script>

<template>
  <div ref="rootEl" class="uc" role="group" aria-label="Undo and redo">
    <!-- The global split-button chrome: the group takes the panel fill and
         border while History is open, and turns its chevron. -->
    <div
      class="bar-split-button"
      :class="{ 'bar-split-button--open': menuOpen }"
    >
      <AppBarButton
        class="uc-btn--undo"
        icon="undo-variant"
        :aria-disabled="!canUndo"
        :tooltip="undoTitle"
        :aria-keyshortcuts="undoKeyShortcut"
        @click="onUndo"
      />
      <AppBarButton
        class="uc-btn--redo"
        icon="redo-variant"
        :aria-disabled="!canRedo"
        :tooltip="redoTitle"
        :aria-keyshortcuts="redoKeyShortcut"
        @click="onRedo"
      />
      <v-menu
        v-model="menuOpen"
        :close-on-content-click="false"
        location="bottom end"
        origin="top end"
        :offset="8"
        transition="scale-transition"
        :activator-props="{ 'aria-haspopup': 'dialog' }"
      >
        <template #activator="{ props: menuProps }">
          <AppBarButton
            v-bind="menuProps"
            class="uc-btn--chevron"
            chevron
            tooltip="History"
            :aria-expanded="menuOpen"
          />
        </template>
        <div
          class="tbm uc-panel"
          role="dialog"
          aria-label="History"
          @mouseleave="previewId = null"
        >
          <span class="tbm-caret tbm-caret--icon-center-end"></span>
          <div class="tbm-header">
            <v-icon size="18" class="tbm-header-icon">mdi-history</v-icon>
            <span class="tbm-title">History</span>
            <span class="tbm-spacer"></span>
            <!-- No tally in a read-only session: the stack was never read, so
                 "0 steps" would be a claim about the library rather than a
                 count of what is on screen. -->
            <span v-if="!isReadOnly" class="uc-count"
              >{{ store.historyCount }} step{{
                store.historyCount === 1 ? "" : "s"
              }}</span
            >
          </div>
          <div
            ref="listEl"
            class="uc-list"
            @keydown="onMenuKeydown($event, '.uc-row')"
          >
            <p v-if="isReadOnly" class="uc-empty">
              History is only available in your own library. There, every change
              is listed here newest first, and you can step back to any of them.
            </p>
            <p v-else-if="!rows.length" class="uc-empty">
              Nothing recorded yet. Your next change lands here.
            </p>
            <button
              v-for="row in rows"
              :key="`${row.kind}-${row.op.id}`"
              type="button"
              class="uc-row"
              :class="{
                'uc-row--past': row.kind === 'past',
                'uc-row--future': row.kind === 'future',
                'uc-row--willundo': willUndo(row),
              }"
              :disabled="row.kind !== 'past'"
              :aria-label="
                row.kind === 'past'
                  ? `Undo back to: ${rowLabel(row.op)} (${rowSteps(row)} step${
                      rowSteps(row) === 1 ? '' : 's'
                    })`
                  : `${rowLabel(row.op)} (undone)`
              "
              @mouseenter="preview(row)"
              @focus="preview(row)"
              @click="onPick(row)"
              @keydown.enter.stop.prevent="onPick(row)"
            >
              <v-icon size="16" class="uc-row-icon">{{
                rowIcon(row.op)
              }}</v-icon>
              <span class="uc-row-label">{{ rowLabel(row.op) }}</span>
              <span class="uc-row-time">{{ rowTime(row.op) }}</span>
              <!-- To the side, so it never covers the next row. -->
              <Tooltip
                v-if="hasPicturePreview(row)"
                activator="parent"
                location="start"
                :describe="false"
                :disabled="stepPictures[row.op.id] === null"
              >
                <span class="uc-picture">
                  <img
                    v-if="stepPictures[row.op.id]"
                    :src="stepPictureUrl(row.op.id)"
                    alt=""
                    @error="stepPictures[row.op.id] = null"
                  />
                </span>
              </Tooltip>
            </button>
          </div>
          <!-- The footer teaches the one gesture the list answers to. A
               read-only session has no list, so it would be teaching nothing. -->
          <div v-if="!isReadOnly" class="tbm-footer">
            <v-icon size="16">mdi-gesture-tap</v-icon>
            <span>{{ footerText }}</span>
          </div>
        </div>
      </v-menu>
    </div>
  </div>
</template>

<style scoped>
.uc {
  position: relative;
  display: flex;
  align-items: center;
}

/* `aria-disabled`, not the `disabled` attribute: the design requires the
   buttons to stay tabbable and to keep naming the step ("Nothing to undo"),
   and a `disabled` button is neither focusable nor tooltip-bearing. The visual
   is the repo's own disabled treatment minus the pointer-events kill. */
.bar-btn[aria-disabled="true"] {
  opacity: 0.35;
  filter: grayscale(30%);
  cursor: default;
}
.bar-btn[aria-disabled="true"]:hover {
  background: transparent;
}

/* ── History popover ─────────────────────────────────────────────────────── */
/* Width invents nothing: 280px is the notice card's min-width and the max is
   the notice surface's own `--notice-max-w`. Content sizes between. */
.uc-panel {
  min-width: 280px;
  max-width: var(--notice-max-w);
}

.uc-count {
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-panel), 0.6);
  white-space: nowrap;
}

/* 50 steps needs a scroll region. */
.uc-list {
  max-height: 40vh;
  overflow-y: auto;
  scrollbar-width: thin;
  scrollbar-color: rgba(var(--v-theme-on-panel), 0.4) transparent;
  scrollbar-gutter: stable;
  padding: var(--space-3);
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.uc-empty {
  margin: 0;
  padding: var(--space-2) var(--space-3);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-panel), 0.6);
}

/* The row recipe, mirroring the toolbar's `.gb-recent-row`: leading icon,
   flexible ellipsised label, trailing meta. */
.uc-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  color: rgb(var(--v-theme-on-panel));
  font-family: var(--font-ui);
  font-size: var(--text-sm);
  text-align: left;
  transition: background var(--dur-1) var(--ease-standard);
}

.uc-row:hover:not(:disabled) {
  background: var(--hover-wash);
}

.uc-row-icon {
  color: rgba(var(--v-theme-on-panel), 0.5);
  flex-shrink: 0;
}

.uc-row-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.uc-row-time {
  color: rgba(var(--v-theme-on-panel), 0.35);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.uc-row:hover:not(:disabled) .uc-row-time {
  color: rgba(var(--v-theme-on-panel), 0.7);
}

/* The hover preview: every step that would be undone. Built from the shipped
   selected vocabulary (--active-wash + --active-bar) rather than a new
   highlight; the rail is what makes the EXTENT of the range read as one
   contiguous block, which a fill alone does not. */
.uc-row--willundo,
.uc-row--willundo:hover:not(:disabled) {
  background: var(--active-wash);
  box-shadow: inset var(--space-1) 0 0 0 var(--active-bar);
}
/* Focus inside the previewed block needs no rule of its own: the global ink
   outline draws outside the row, so it stays visible over the range wash. */

/* A fixed box, so the tip does not move when the picture arrives. */
.uc-picture {
  display: block;
  width: calc(2 * var(--space-9));
  height: calc(2 * var(--space-9));
}
.uc-picture img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
  border-radius: var(--radius-sm);
}

/* Undone steps: visible, struck through, inert. Mirrors the shortcuts dialog's
   own disabled-row treatment rather than inventing a second one. */
.uc-row--future {
  opacity: 0.35;
  text-decoration: line-through;
  text-decoration-color: rgba(var(--v-theme-on-panel), 0.4);
  cursor: default;
}
.uc-row--future:hover {
}

@media (prefers-reduced-motion: reduce) {
  .uc-row {
    transition: none;
  }
}

/* ── Shared toolbar collapse (docs/design/toolbar-responsive-decisions.md).
   Both host bars name their container `toolbar`, so these steps degrade
   identically everywhere the control mounts. Undo itself NEVER hides: the
   recovery control stays a single visible target at every width, which is
   also what keeps the "Changed elsewhere" warning surfaced. No host offers a
   History row, so at this width the popover opens only from an action
   receipt's Open; undo, redo and their shortcuts remain. ────── */
@container toolbar (max-width: 480px) {
  .uc-btn--chevron {
    display: none;
  }
}

/* `.uc` raises this above the global `.bar-btn.bar-btn--icon { display: flex }`
   in App.css, which has the same specificity and loads later. */
@container toolbar (max-width: 420px) {
  .uc .uc-btn--redo {
    display: none;
  }
}
</style>
