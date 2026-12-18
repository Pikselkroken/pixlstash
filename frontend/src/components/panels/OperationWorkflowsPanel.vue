<template>
  <!-- One operation's page: which workflows its menu lists. PixlStash's own
       first, then the owner's ticked ones in menu order, then the rest of
       their workflows, each saying whether it fits. The rows are selected,
       opened and deleted as the grid's cards are: `WorkflowsView` listens on
       this root and reads the row off its `data-key`. The root takes focus so
       a click beside the rows keeps Ctrl+A on them. -->
  <section class="owp" :aria-labelledby="headId" tabindex="-1">
    <header class="owp-head">
      <div class="owp-head-text">
        <h2 :id="headId" class="owp-title">
          <v-icon size="20" aria-hidden="true">{{ op.icon }}</v-icon>
          {{ op.label }}
        </h2>
        <p class="owp-lead">{{ op.where }} lists only these, in this order.</p>
      </div>
      <AppButton
        variant="outline"
        size="sm"
        icon-left="refresh"
        :loading="checking"
        tooltip="Check every workflow again, for example after a model download"
        @click="checkAgain"
        >Check again</AppButton
      >
    </header>

    <div class="owp-body">
      <div class="owp-label">
        <span>PixlStash · tested</span>
      </div>
      <ul v-if="builtIns.length" class="owp-box">
        <li
          v-for="card in builtIns"
          :key="card.id"
          class="owp-row"
          :class="{ 'owp-row--selected': selected.includes(card.id) }"
          :data-key="card.id"
          :tabindex="card.id === cursor ? 0 : -1"
        >
          <span class="owp-handle owp-handle--none" aria-hidden="true"></span>
          <v-checkbox-btn
            class="owp-check"
            density="compact"
            color="primary"
            :model-value="!off.has(card.id)"
            :aria-label="`List ${card.name} in the menu`"
            @update:model-value="(on) => setBuiltIn(card.id, on)"
          />
          <span class="owp-name" :class="{ 'owp-name--off': off.has(card.id) }">{{
            card.name
          }}</span>
          <FavouriteHeart v-if="isFavourite(card)" passive />
          <span class="owp-badge">Built-in</span>
          <OperationFitStatus :fit="fitOf(card)" />
          <span class="owp-act"></span>
        </li>
      </ul>
      <p v-else-if="shipped.length" class="owp-empty">
        None of PixlStash's own fits here yet.
      </p>
      <p v-else class="owp-empty">PixlStash ships no workflow for this yet.</p>

      <div class="owp-label">
        <span>Yours · listed</span>
        <span v-if="listed.length > 1" class="owp-label-note"
          >Drag to change the order</span
        >
      </div>
      <ul v-if="listed.length" class="owp-box">
        <li
          v-for="(card, index) in listed"
          :key="card.id"
          class="owp-row"
          :data-key="card.id"
          :tabindex="card.id === cursor ? 0 : -1"
          :class="{
            'owp-row--selected': selected.includes(card.id),
            'owp-row--dragging': dragFrom === index,
            'owp-row--over': dragOver === index && dragFrom !== index,
          }"
          @dragover.prevent="dragOver = index"
          @dragleave="dragOver === index && (dragOver = null)"
          @drop.prevent="dropOn(index)"
        >
          <!-- The handle is the drag source and the keyboard path, and the
               keyboard path is in its name, as the LoRA chain's is. -->
          <button
            class="owp-handle"
            type="button"
            draggable="true"
            :aria-label="`Move ${card.name}: hold Alt and press the up or down arrow, or drag`"
            @dragstart="startDrag(index, $event)"
            @dragend="endDrag"
            @keydown.up.alt.prevent="move(index, -1)"
            @keydown.down.alt.prevent="move(index, 1)"
          >
            <Tooltip
              text="Drag to reorder, or Alt with the arrow keys"
              activator="parent"
              :describe="false"
            />
            <v-icon size="16">mdi-drag-vertical</v-icon>
          </button>
          <v-checkbox-btn
            class="owp-check"
            density="compact"
            color="primary"
            :model-value="true"
            :aria-label="`List ${card.name} in the menu`"
            @update:model-value="() => setListed(card.id, false)"
          />
          <span class="owp-name">{{ card.name }}</span>
          <FavouriteHeart v-if="isFavourite(card)" passive />
          <OperationFitStatus :fit="fitOf(card)" />
          <span class="owp-act">
            <AppButton
              v-if="unsupported(card)"
              size="sm"
              variant="ghost"
              icon-left="content-copy"
              :disabled="!canOpenComfyui"
              :tooltip="cloneTip"
              @click="cloneAndEdit(card)"
              >Clone &amp; edit</AppButton
            >
          </span>
        </li>
      </ul>
      <p v-else class="owp-empty">
        None yet. Tick one of your workflows below that fits.
      </p>

      <div class="owp-label">
        <span>Your other workflows</span>
        <span v-if="othersToCheck.length" class="owp-label-note"
          >{{ checkedCount }} of {{ othersToCheck.length }} checked</span
        >
      </div>
      <ul v-if="others.length" class="owp-box">
        <li
          v-for="card in others"
          :key="card.id"
          class="owp-row"
          :class="{
            'owp-row--selected': selected.includes(card.id),
            'owp-row--dim': fitOf(card).static,
          }"
          :data-key="card.id"
          :tabindex="card.id === cursor ? 0 : -1"
        >
          <span class="owp-handle owp-handle--none" aria-hidden="true"></span>
          <v-checkbox-btn
            class="owp-check"
            density="compact"
            color="primary"
            :model-value="false"
            :disabled="!!fitOf(card).static || card.built_in"
            :aria-label="`List ${card.name} in the menu`"
            @update:model-value="() => setListed(card.id, true)"
          />
          <span class="owp-name">{{ card.name }}</span>
          <FavouriteHeart v-if="isFavourite(card)" passive />
          <span v-if="card.built_in" class="owp-badge">Built-in</span>
          <OperationFitStatus :fit="fitOf(card)" />
          <span class="owp-act">
            <AppButton
              v-if="unsupported(card)"
              size="sm"
              variant="ghost"
              icon-left="content-copy"
              :disabled="!canOpenComfyui"
              :tooltip="cloneTip"
              @click="cloneAndEdit(card)"
              >Clone &amp; edit</AppButton
            >
          </span>
        </li>
      </ul>
      <p v-else class="owp-empty">
        {{
          store.filters.name
            ? "None of your other workflows matches the search."
            : "You have no other workflows."
        }}
      </p>
    </div>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, useId, watch } from "vue";
import { VIcon } from "vuetify/components";

import FavouriteHeart from "../widgets/FavouriteHeart.vue";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import OperationFitStatus from "./OperationFitStatus.vue";
import {
  duplicateWorkflow,
  getWorkflowCard,
  preflightWorkflowRun,
} from "../../api/workflows";
import {
  openHeldInComfyui,
  useComfyuiOpen,
} from "../../composables/useComfyuiOpen";
import { useTasksStore } from "../../stores/useTasksStore";
import { useWorkflowOperationsStore } from "../../stores/useWorkflowOperationsStore";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { useFavouritesStore } from "../../stores/useFavouritesStore";
import { errorMessage } from "../../utils/apiError";
import {
  FIT_CACHE_KEY,
  fitFromPreflight,
  operationById,
  sheetFit,
} from "../../utils/workflowOperations";

const props = defineProps({
  /** The operation's id: `character_sheet`, `inpaint`, ... */
  operation: { type: String, required: true },
  /** Ids of the selected workflows. */
  selected: { type: Array, default: () => [] },
  /** The id of the row the keyboard is on, the one row Tab stops on. */
  cursor: { type: String, default: "" },
});

const favourites = useFavouritesStore();
const isFavourite = (card) => favourites.isFavourite("workflow", card.id);
const store = useWorkflowsStore();
const operations = useWorkflowOperationsStore();
const tasksStore = useTasksStore();
const { canOpenComfyui } = useComfyuiOpen();
const headId = useId();

const op = computed(() => operationById(props.operation));
const choice = computed(() => operations.choiceOf(props.operation));
const off = computed(() => new Set(choice.value.off));

const nameCollator = new Intl.Collator(undefined, { numeric: true });
const byName = (a, b) => nameCollator.compare(a.name ?? "", b.name ?? "");

/** The workflows that fit by what they are, before any is checked. */
const candidates = computed(() =>
  store.cards.filter((card) => !op.value.whyNot(card)),
);

/** PixlStash's own of the right kind, the ones checked first. */
const shipped = computed(() =>
  candidates.value.filter((card) => card.built_in).sort(byName),
);

/** PixlStash's own on the page, ticked unless switched off: all but those a
 * check found cannot do the job, which go to the list below. One that only
 * lacks a model or node stays, to be fixed here. */
const builtIns = computed(() =>
  shipped.value.filter((card) => !unfit.value.has(card.id)),
);

/** The owner's ticked ones, in menu order. One that no longer fits stays,
 * saying why, so it can be unticked. */
const listed = computed(() => {
  const byId = new Map(store.cards.map((card) => [card.id, card]));
  return choice.value.listed
    .map((id) => byId.get(id))
    .filter((card) => card && !card.built_in);
});

/** The rest of the owner's workflows, and PixlStash's own that do not fit:
 * the ones that may fit first. Only the wrong kind of workflow cannot be
 * ticked: a missing model or node is the owner's to fix, and the dialog
 * checks again before it runs. A built-in is switched on and off above. */
const others = computed(() => {
  const shown = new Set(listed.value.map((card) => card.id));
  const query = (store.filters.name || "").trim().toLowerCase();
  const rest = store.cards.filter(
    (card) =>
      (!card.built_in || op.value.whyNot(card) || unfit.value.has(card.id)) &&
      !shown.has(card.id) &&
      (!query || (card.name || "").toLowerCase().includes(query)),
  );
  const fit = (card) => (op.value.whyNot(card) ? 1 : 0);
  return rest.sort((a, b) => fit(a) - fit(b) || byName(a, b));
});

/** Every row, top to bottom: the order the arrow keys and Shift walk. */
const rows = computed(() => [
  ...builtIns.value,
  ...listed.value,
  ...others.value,
]);
defineExpose({ rows });

// ── Whether each one fits ────────────────────────────────────────────────
//
// What a workflow is (its type, its model) is read off its card at once.
// Whether it runs is a pre-flight, one workflow at a time, remembered until
// the workflow changes: a new version or a change is a new key.

const fits = ref({});
/** Ids of PixlStash's own a check found cannot do the job. Kept through
 * Check again, so a row does not come back while it is asked again. */
const unfit = ref(new Set());
const checkingId = ref(null);
const checking = ref(false);
let run = 0;
/** Ids to ask afresh once, past what is remembered: rows that lacked models
 * when a download landed. */
const fresh = new Set();
/** Whether the running check is a Check again, which asks every row afresh. */
let askingAfresh = false;

function cacheKey(card) {
  return `${props.operation}|${card.id}|${card.version ?? 1}|${card.changed_at ?? ""}`;
}

function readCache() {
  try {
    return JSON.parse(localStorage.getItem(FIT_CACHE_KEY) || "{}") || {};
  } catch (err) {
    console.warn("[workflows] the remembered fits could not be read; checking again", err);
    return {};
  }
}

/** Keep only what still names a workflow, so the list cannot grow forever. */
function writeCache(entries) {
  const ids = new Set(store.cards.map((card) => card.id));
  const kept = Object.fromEntries(
    Object.entries(entries).filter(([key]) => ids.has(key.split("|")[1])),
  );
  try {
    localStorage.setItem(FIT_CACHE_KEY, JSON.stringify(kept));
  } catch (err) {
    console.warn("[workflows] the fits could not be remembered; they are checked again next time", err);
  }
}

const PENDING = { fits: false, checked: false, pending: true, text: "", tip: "" };

/** A row's fit: what it is, else its check, else waiting for one. */
function fitOf(card) {
  const why = op.value.whyNot(card);
  if (why) return { fits: false, checked: true, text: why, tip: "", static: true };
  if (checkingId.value === card.id) return { ...PENDING, busy: true };
  return fits.value[card.id] || PENDING;
}

/** Whether a check answered that the workflow does not fit. */
function isUnfit(fit) {
  return fit.checked && !fit.fits;
}

/** Whether a check answered that it cannot do the job, not only lacks a
 * model or node. */
function cannotDo(fit) {
  return isUnfit(fit) && !fit.missing;
}

/** Whether a row gets Clone & edit: it was found not to fit. */
function unsupported(card) {
  return isUnfit(fitOf(card));
}

async function checkOne(card, cached) {
  const sheet = op.value.sheet;
  const reference = sheet && card.reference_inputs > 0;
  const [full, answer] = await Promise.all([
    sheet ? getWorkflowCard(card.id).then((body) => body.card) : null,
    preflightWorkflowRun(
      {
        workflow_id: card.id,
        count: 1,
        ...(sheet ? { prompt: "A character sheet." } : {}),
      },
      { cached },
    ),
  ]);
  const fit = fitFromPreflight(answer, { pictureInput: !sheet || reference });
  if (!fit.fits || !sheet) return fit;
  return sheetFit(full, answer, reference) || fit;
}

/** Check every workflow that may fit, the menu's first, one at a time. */
async function checkAll({ cached = true } = {}) {
  const mine = ++run;
  askingAfresh = !cached;
  const order = [...shipped.value, ...listed.value, ...candidates.value];
  const queue = [...new Map(order.map((card) => [card.id, card])).values()];
  const remembered = cached ? readCache() : {};
  const known = {};
  for (const card of queue) {
    const hit = !fresh.has(card.id) && remembered[cacheKey(card)];
    if (hit) known[card.id] = hit;
  }
  fits.value = known;
  if (cached) {
    unfit.value = new Set(
      Object.keys(known).filter((id) => cannotDo(known[id])),
    );
  }
  checking.value = true;
  try {
    for (const card of queue) {
      if (mine !== run) return;
      if (known[card.id]) continue;
      checkingId.value = card.id;
      let fit;
      try {
        fit = await checkOne(card, cached && !fresh.has(card.id));
      } catch (err) {
        console.warn(`[workflows] could not check ${card.id} for ${props.operation}`, err);
        fit = {
          fits: false,
          checked: false,
          text: "Not checked",
          tip: errorMessage(err, "The check failed."),
        };
      }
      if (mine !== run) return;
      fresh.delete(card.id);
      fits.value = { ...fits.value, [card.id]: fit };
      // An outage brings the row back, so its "Not checked" is seen.
      const next = new Set(unfit.value);
      if (cannotDo(fit)) next.add(card.id);
      else next.delete(card.id);
      unfit.value = next;
      // Only a definite answer is remembered: an outage is asked again.
      if (fit.checked) {
        const all = readCache();
        all[cacheKey(card)] = fit;
        writeCache(all);
      }
    }
  } finally {
    if (mine === run) {
      checkingId.value = null;
      checking.value = false;
    }
  }
}

/** The section's rows a check can answer: the ones that may fit. */
const othersToCheck = computed(() =>
  others.value.filter((card) => !op.value.whyNot(card)),
);
const checkedCount = computed(
  () => othersToCheck.value.filter((card) => fits.value[card.id]?.checked).length,
);

function checkAgain() {
  void checkAll({ cached: false });
}

// A new operation, or the grid read for the first time, starts the checks.
// A re-read grid (a copy made, a workflow changed) checks again: what was
// checked is remembered, so only the new and the changed are asked.
watch(
  () => [props.operation, store.loaded, store.cards],
  ([, ready]) => {
    if (ready) void checkAll();
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  run += 1;
});

// A landed download checks the rows that lacked models again, afresh: the
// cached check may not see the new file yet. So is the row being checked,
// whose answer may predate it, and a Check again under way stays one.
watch(
  () => tasksStore.downloadsLanded,
  () => {
    for (const [id, fit] of Object.entries(fits.value)) {
      if (fit.download) fresh.add(id);
    }
    if (checkingId.value) fresh.add(checkingId.value);
    if (fresh.size) void checkAll({ cached: !(checking.value && askingAfresh) });
  },
);

// ── Choosing ─────────────────────────────────────────────────────────────

function setBuiltIn(id, on) {
  const now = new Set(choice.value.off);
  if (on) now.delete(id);
  else now.add(id);
  void operations.save(props.operation, { off: [...now] });
}

function setListed(id, on) {
  const now = choice.value.listed.filter((other) => other !== id);
  if (on) now.push(id);
  const changes = { listed: now };
  if (!on && choice.value.default_id === id) changes.default_id = null;
  void operations.save(props.operation, changes);
}

/**
 * Move the listed row at *index* by *delta*; the menu follows. A ticked
 * workflow the page does not show (hidden, or gone for now) keeps its tick
 * and its place: only the shown rows trade places.
 */
function move(index, delta) {
  const shown = listed.value.map((card) => card.id);
  const to = index + delta;
  if (to < 0 || to >= shown.length) return;
  shown.splice(to, 0, ...shown.splice(index, 1));
  const visible = new Set(shown);
  let next = 0;
  const ids = choice.value.listed.map((id) =>
    visible.has(id) ? shown[next++] : id,
  );
  void operations.save(props.operation, { listed: ids });
}

const dragFrom = ref(null);
const dragOver = ref(null);

function startDrag(index, event) {
  dragFrom.value = index;
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", listed.value[index].id);
}

function endDrag() {
  dragFrom.value = null;
  dragOver.value = null;
}

function dropOn(index) {
  const from = dragFrom.value;
  endDrag();
  if (from != null && from !== index) move(from, index - from);
}

// ── Clone & edit ─────────────────────────────────────────────────────────

const cloneTip = computed(() =>
  canOpenComfyui.value
    ? "Copy this workflow and open the copy in ComfyUI to change it"
    : "Set up ComfyUI in Settings to edit a copy there",
);

/** Copy the workflow and open the copy in ComfyUI. The tab opens before
 * the copy is made, so a pop-up blocker lets it through. */
async function cloneAndEdit(card) {
  await openHeldInComfyui(
    () => duplicateWorkflow(card.id),
    `Could not copy ${card.name || "that workflow"}.`,
    (made) => ({ pixlstash_workflow: made.workflow_id }),
  );
  store.invalidate();
}
</script>

<style scoped>
.owp {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}

.owp-head {
  display: flex;
  align-items: flex-start;
  gap: var(--space-5);
  padding: var(--space-6) var(--space-6) var(--space-4);
}

.owp-head-text {
  flex: 1;
  min-width: 0;
}

.owp-title {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  margin: 0;
  font-size: var(--text-xl);
  font-weight: var(--weight-semibold);
  line-height: var(--leading-snug);
}

.owp-lead {
  margin: var(--space-3) 0 0;
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.owp-body {
  padding: 0 var(--space-6) var(--space-7);
}

/* The ALL-CAPS section label, with its note in ordinary case beside it. */
.owp-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--space-5) 0 var(--space-3);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.owp-label-note {
  font-size: var(--text-xs);
  font-weight: var(--weight-regular);
  letter-spacing: 0;
  text-transform: none;
}

.owp-box {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.owp-row {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  min-height: calc(var(--control-h-bar) + var(--space-3));
  padding: 0 var(--space-4);
  border-top: 1px solid rgb(var(--v-theme-divider));
  font-size: var(--text-sm);
  cursor: pointer;
  /* A Shift-click selects rows, not the words between them. */
  user-select: none;
}

.owp-row:first-child {
  border-top: 0;
}

.owp-row:hover {
  background: var(--hover-wash);
}

/* The one selection mark (style.css), as on the model shelf's rows. */
.owp-row--selected {
  background: var(--active-wash);
  box-shadow: var(--selection-edge);
}

.owp-row--dragging {
  opacity: var(--opacity-disabled);
}

.owp-row--over {
  box-shadow: inset 0 2px 0 rgb(var(--v-theme-primary));
}

.owp-row--dim .owp-name {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.owp-handle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: var(--gutter-glyph);
  height: var(--control-h-sm);
  margin-left: calc(-1 * var(--space-2));
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: none;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  cursor: grab;
}

.owp-handle--none {
  visibility: hidden;
}

.owp-check {
  flex: none;
}

.owp-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.owp-name--off {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.owp-badge {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: var(--badge-size);
  padding: 0 var(--space-3);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-cancel-button));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  white-space: nowrap;
}

/* The row's last slot, kept the same width so Fits lines up down the page. */
.owp-act {
  flex: none;
  display: flex;
  justify-content: flex-end;
  width: calc(2 * var(--space-9));
}

.owp-empty {
  margin: 0;
  padding: var(--space-4);
  border: 1px dashed rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
</style>
