<script setup>
/**
 * Shared restore-from-snapshot confirmation dialog.
 *
 * Usage:
 *   <RestoreConfirmDialog
 *     v-model:open="open"
 *     :snapshot-id="id"      // null → show picker step first
 *     :resources="[{type,id}]" // null → full-vault restore
 *     @confirmed="onRestoreConfirmed"
 *     @refused="connectUpdatesSocket" // a full restore that changed nothing
 *   />
 *
 * The dialog fetches a dry-run preview from the server before confirming.
 * After the user clicks "Restore", it calls executeRestore() on the store.
 */
import { computed, ref, watch } from "vue";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";
import { formatUserDate } from "../../utils/utils";
import { kindChipColor, relativeDate } from "../../utils/snapshots";
import { errorDetail } from "../../utils/apiError";
import {
  beginFullRestoreRequest,
  endFullRestoreRequest,
  isFullRestoreSocketClosed,
  keepFullRestoreFailure,
  reloadAfterFullRestore,
} from "../../utils/fullRestoreTransition";
import AppButton from "./AppButton.vue";
import AppDialog from "./AppDialog.vue";
import Tooltip from "./Tooltip.vue";

const props = defineProps({
  open: { type: Boolean, default: false },
  /**
   * The snapshot to restore from.  When null, a picker step is shown so
   * the user can choose one from the store's cached list.
   */
  snapshotId: { type: Number, default: null },
  /**
   * Specific resources to restore.  When null, a full-vault restore is
   * performed.  Each item is ``{type: string, id: number}``.
   */
  resources: { type: Array, default: null },
});

const emit = defineEmits(["update:open", "confirmed", "refused"]);

const store = useSnapshotsStore();

// ── Internal state ─────────────────────────────────────────────────────────
// Which snapshot the user has chosen (may come from props or picker step).
const selectedSnapshotId = ref(null);

// Preview data fetched from the server.
const preview = ref(null);
const previewLoading = ref(false);
const previewError = ref("");
/**
 * Bumped per preview read, so a preview read for a snapshot picked earlier
 * never lands over the one picked since: Restore runs the latest pick.
 */
let previewSeq = 0;

// Restore execution state.
const restoring = ref(false);
const restoreError = ref("");

// Why the server refused a full restore. Nothing changed, so it reads as a
// warning above the preview and Restore can be pressed again.
const refusedMessage = ref("");
/**
 * The refusal the dialog opens again to show, `{snapshotId, message}`. Taken
 * by that open, which otherwise starts from nothing.
 */
let refusal = null;

// Show/hide the per-resource diff table.
const showDiffTable = ref(false);

// Full-vault restore requires an explicit acknowledgement before the
// destructive Restore button enables (`resources === null` is the
// full-vault path). For per-resource restores this is a no-op.
const fullVaultAcknowledged = ref(false);
const isFullVaultRestore = computed(() => props.resources == null);

// Missing-dependencies confirmation gate. When the server returns 409
// {code: missing_dependencies, missing: {...}}, we surface the list and
// ask the user to confirm (YES) before retrying with
// ``confirm_restore_dependencies=true``. NO leaves the live DB untouched.
const missingDependencies = ref(null);

// ── Computed ──────────────────────────────────────────────────────────────
const dialogOpen = computed({
  get: () => props.open,
  set: (val) => emit("update:open", val),
});

const isPickerStep = computed(
  () => selectedSnapshotId.value == null && props.snapshotId == null,
);

const effectiveSnapshotId = computed(
  () => selectedSnapshotId.value ?? props.snapshotId,
);

const snapshots = computed(() => store.snapshots);

function summaryLabel(key) {
  const labels = {
    pictures_to_revert: "Pictures to revert",
    pictures_to_recreate: "Pictures to recreate",
    pictures_to_delete: "Pictures to delete",
    pictures_unchanged: "Unchanged",
    missing_files: "Missing files",
    picture_sets_to_revert: "Sets to revert",
    projects_to_revert: "Projects to revert",
    characters_to_revert: "Characters to revert",
  };
  return labels[key] ?? key;
}

// ── Lifecycle ──────────────────────────────────────────────────────────────
watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      // Reset to initial state each time the dialog opens.
      const refused = refusal;
      refusal = null;
      refusedMessage.value = refused?.message ?? "";
      selectedSnapshotId.value = refused?.snapshotId ?? null;
      preview.value = null;
      previewLoading.value = false;
      previewError.value = "";
      restoring.value = false;
      restoreError.value = "";
      showDiffTable.value = false;
      fullVaultAcknowledged.value = false;
      missingDependencies.value = null;
      // If a snapshot is already known, go straight to the preview.
      if (effectiveSnapshotId.value != null) {
        fetchPreview(effectiveSnapshotId.value);
      } else {
        // Load snapshot list for the picker.
        if (!store.snapshots.length) store.fetchSnapshots();
      }
    }
  },
);

async function fetchPreview(cpId) {
  previewSeq += 1;
  const seq = previewSeq;
  previewLoading.value = true;
  previewError.value = "";
  preview.value = null;
  try {
    const answer = await store.previewRestore(cpId, props.resources);
    // A later pick asked for its own preview, so this one describes a restore
    // the Restore button would not run.
    if (seq !== previewSeq) return;
    preview.value = answer;
  } catch (err) {
    if (seq !== previewSeq) {
      console.warn(
        "Dropped a failed restore preview that was superseded:",
        err,
      );
      return;
    }
    previewError.value =
      errorDetail(err) || err?.message || "Failed to load preview.";
  } finally {
    if (seq === previewSeq) previewLoading.value = false;
  }
}

// ── Picker step ────────────────────────────────────────────────────────────
function selectSnapshot(cp) {
  if (!cp.is_compatible) return;
  selectedSnapshotId.value = cp.id;
  fullVaultAcknowledged.value = false;
  missingDependencies.value = null;
  fetchPreview(cp.id);
}

function backToPicker() {
  selectedSnapshotId.value = null;
  preview.value = null;
  previewError.value = "";
  fullVaultAcknowledged.value = false;
  missingDependencies.value = null;
}

// ── Restore ────────────────────────────────────────────────────────────────
/** Show a refused full restore in this dialog, on the snapshot it was for. */
function showRefusal(snapshotId, message) {
  if (props.open) {
    // Opened again during the wait: leave what it shows alone.
    refusedMessage.value = message;
    return;
  }
  refusal = { snapshotId, message };
  dialogOpen.value = true;
}

async function handleRestore(opts = {}) {
  const { confirmRestoreDependencies = false } = opts;
  restoring.value = true;
  restoreError.value = "";
  if (!confirmRestoreDependencies) {
    // Fresh attempt - clear any stale missing-deps prompt.
    missingDependencies.value = null;
  }

  // A full-vault restore is the long-running, progress-tracked path, and the
  // POST stays open for the whole swap (the backend route is synchronous).
  // It can never surface a missing-dependencies re-prompt - only per-resource
  // / batch restores do. So close the dialog the moment the request is
  // dispatched, otherwise the "Restore in progress…" banner renders behind a
  // dialog that only closes once the restore has already finished. Any
  // synchronous failure is routed to the store-level error banner (rendered in
  // the snapshots settings panel, where every full-vault restore is launched).
  // A refusal (409) opens it again with the reason.
  const closeOnDispatch = isFullVaultRestore.value;
  const snapshotId = effectiveSnapshotId.value;
  if (closeOnDispatch) {
    dialogOpen.value = false;
    // Lets the updates socket preserve this tab's request/response-driven
    // transition while every other tab reloads from the pre-drain STARTED
    // event. Cleared in finally for failures where the page stays alive.
    beginFullRestoreRequest();
  }

  try {
    const report = await store.executeRestore(snapshotId, props.resources, {
      confirmRestoreDependencies,
    });
    if (closeOnDispatch) {
      // A full restore replaces credentials and invalidates every pre-swap
      // read. Bootstrap from a hard reload; never ask the old app instance to
      // incrementally reconcile the new vault.
      reloadAfterFullRestore();
      return;
    }
    emit("confirmed", report);
    dialogOpen.value = false;
  } catch (err) {
    const detail = err?.response?.data?.detail;
    // 409 with code=missing_dependencies - switch to the confirm prompt
    // instead of treating it as a failure. Only reachable on the
    // per-resource / batch path, where the dialog is still open.
    if (
      err?.response?.status === 409 &&
      detail &&
      typeof detail === "object" &&
      detail.code === "missing_dependencies"
    ) {
      missingDependencies.value = detail.missing || {};
      return;
    }
    const message =
      (typeof detail === "string" ? detail : null) ||
      err?.message ||
      "Restore failed.";
    if (closeOnDispatch && err?.response?.status === 409) {
      // Refused before the swap: this tab still shows the right library, so
      // it stays. The drain may have closed its updates socket for good, which
      // `refused` opens again.
      showRefusal(snapshotId, message);
      emit("refused");
      return;
    }
    if (closeOnDispatch && err?.response?.status === 503) {
      // A 503 means the restore gate is still closed. Reloading re-runs
      // authentication once the backend is available instead of issuing
      // stale incremental reads from this app instance.
      reloadAfterFullRestore();
      return;
    }
    if (closeOnDispatch && isFullRestoreSocketClosed()) {
      // A socket closed during the request left this tab with no live
      // updates to recover. The reload alone would look like a success, so
      // the reloaded tab shows the message. With no answer from the server
      // (a timeout, a dropped connection) the restore may have succeeded,
      // so nothing is kept.
      if (err?.response) keepFullRestoreFailure(message);
      reloadAfterFullRestore();
      return;
    }
    if (closeOnDispatch) {
      // The dialog is already gone - surface the failure on the store banner.
      store.error = message;
    } else {
      restoreError.value = message;
    }
  } finally {
    if (closeOnDispatch) endFullRestoreRequest();
    restoring.value = false;
  }
}

function confirmRestoreDependencies() {
  handleRestore({ confirmRestoreDependencies: true });
}

function declineRestoreDependencies() {
  // User refused - leave the live DB untouched. Drop back to the
  // preview screen so they can either cancel or pick a different
  // snapshot.
  missingDependencies.value = null;
}

function humanKind(kind, count) {
  const map = {
    characters: count > 1 ? "characters" : "character",
    picture_sets: count > 1 ? "picture sets" : "picture set",
    projects: count > 1 ? "projects" : "project",
  };
  return map[kind] ?? kind;
}

const canRestore = computed(
  () =>
    !previewLoading.value &&
    !restoring.value &&
    preview.value != null &&
    preview.value?.snapshot?.is_compatible !== false &&
    // Full-vault restore is irreversible-grade destructive - require an
    // explicit acknowledgement that this overwrites the entire DB.
    (!isFullVaultRestore.value || fullVaultAcknowledged.value),
);
</script>

<template>
  <!-- Destructive: no @accept, Enter never restores. -->
  <AppDialog
    :open="dialogOpen"
    title="Restore from snapshot"
    size="lg"
    @close="dialogOpen = false"
  >
    <!-- First in the body: why the last try did not start. -->
    <v-alert
      v-if="refusedMessage"
      class="restore-refused"
      type="warning"
      color="surface-warning"
      density="compact"
      variant="tonal"
    >
      {{ refusedMessage }}
    </v-alert>

    <!-- ── Step 1: Snapshot picker ──────────────────────────────── -->
    <template v-if="isPickerStep">
      <p class="restore-picker-hint">Select a snapshot to restore from:</p>
      <div v-if="store.loading && !snapshots.length" class="restore-loading">
        <v-progress-circular indeterminate size="20" class="mr-2" />
        Loading snapshots…
      </div>
      <div v-else-if="!snapshots.length" class="restore-empty">
        No snapshots found.
      </div>
      <div v-else class="restore-picker-list">
        <div
          v-for="cp in snapshots"
          :key="cp.id"
          class="restore-picker-row"
          :class="{
            'restore-picker-row--disabled': !cp.is_compatible,
          }"
          @click="selectSnapshot(cp)"
        >
          <v-chip
            :color="kindChipColor(cp.kind)"
            size="x-small"
            variant="tonal"
            class="mr-2"
          >
            {{ cp.kind }}
          </v-chip>
          <span class="restore-picker-label">
            {{ cp.label || "—" }}
          </span>
          <span class="restore-picker-date">
            <Tooltip
              :text="formatUserDate(cp.created_at, 'iso')"
              activator="parent"
            />
            {{ relativeDate(cp.created_at) }}
          </span>
          <Tooltip
            v-if="!cp.is_compatible"
            text="Schema version newer than live DB; restore not available."
          >
            <template #activator="{ props: tipProps }">
              <v-chip
                v-bind="tipProps"
                color="surface-error"
                size="x-small"
                variant="tonal"
                class="ml-2"
              >
                incompatible
              </v-chip>
            </template>
          </Tooltip>
        </div>
      </div>
    </template>

    <!-- ── Step 2: Preview ────────────────────────────────────────── -->
    <template v-else>
      <!-- ── Missing-dependencies prompt ──────────────────────────────────
           Server returned 409 missing_dependencies - ask the user whether
           to also restore the listed parents from the snapshot. First in the
           body, so the question is in view beside the YES / NO footer. -->
      <div v-if="missingDependencies" class="missing-deps-prompt">
        <div class="missing-deps-title">
          <v-icon size="18" color="surface-warning" class="mr-1"
            >mdi-alert-circle-outline</v-icon
          >
          This restore needs to bring back some missing parents
        </div>
        <div class="missing-deps-body">
          The snapshot references resources that have been deleted from your
          vault since it was taken:
          <ul class="missing-deps-list">
            <li v-for="(ids, kind) in missingDependencies" :key="kind">
              <strong>{{ ids.length }}</strong>
              {{ humanKind(kind, ids.length) }}
              (id{{ ids.length > 1 ? "s" : "" }}: {{ ids.join(", ") }})
            </li>
          </ul>
          Restore them too, or cancel and pick a different snapshot?
        </div>
      </div>

      <!-- Back button (only when we came through the picker) -->
      <AppButton
        v-if="!props.snapshotId"
        variant="ghost"
        size="sm"
        icon-left="arrow-left"
        class="restore-back"
        @click="backToPicker"
      >
        Back
      </AppButton>

      <!-- Snapshot header -->
      <div v-if="preview" class="restore-preview-header">
        <v-chip
          :color="kindChipColor(preview.snapshot?.kind)"
          size="small"
          variant="tonal"
          class="mr-2"
        >
          {{ preview.snapshot?.kind }}
        </v-chip>
        <span class="restore-preview-cp-label">
          {{ preview.snapshot?.label || "—" }}
        </span>
        <span class="restore-preview-cp-date">
          <Tooltip
            :text="formatUserDate(preview.snapshot?.created_at, 'iso')"
            activator="parent"
          />
          {{ relativeDate(preview.snapshot?.created_at) }}
        </span>
      </div>

      <!-- Loading skeleton -->
      <div v-if="previewLoading" class="restore-loading">
        <v-progress-circular indeterminate size="20" class="mr-2" />
        Loading preview…
      </div>

      <div v-else-if="previewError" class="restore-inline-error">
        {{ previewError }}
      </div>

      <template v-else-if="preview">
        <!-- Warnings -->
        <div v-if="preview.warnings?.length" class="restore-warnings">
          <v-alert
            v-for="(warn, i) in preview.warnings"
            :key="i"
            type="warning"
            color="surface-warning"
            density="compact"
            variant="tonal"
          >
            {{ warn }}
          </v-alert>
        </div>

        <!-- Summary blocks -->
        <div class="restore-summary-grid">
          <template v-for="(val, key) in preview.summary" :key="key">
            <div
              v-if="val > 0"
              class="restore-summary-card"
              :class="{
                'restore-summary-card--danger':
                  key === 'pictures_to_delete' || key === 'missing_files',
              }"
            >
              <span class="restore-summary-value">{{ val }}</span>
              <span class="restore-summary-label">{{ summaryLabel(key) }}</span>
            </div>
          </template>
        </div>

        <!-- Per-resource diff table -->
        <div v-if="preview.resources?.length" class="restore-diff-section">
          <button
            class="restore-diff-toggle"
            @click="showDiffTable = !showDiffTable"
          >
            <v-icon size="14" class="mr-1">
              {{ showDiffTable ? "mdi-chevron-up" : "mdi-chevron-down" }}
            </v-icon>
            {{ showDiffTable ? "Hide" : "Show" }} details ({{
              preview.resources.length
            }}
            resources)
          </button>
          <div v-if="showDiffTable" class="restore-diff-table">
            <div
              v-for="r in preview.resources"
              :key="`${r.type}-${r.id}`"
              class="restore-diff-row"
              :class="{
                'restore-diff-row--missing': !r.file_on_disk,
                'restore-diff-row--delete': !r.exists_in_snapshot,
              }"
            >
              <span class="diff-type">{{ r.type }}</span>
              <span class="diff-id">#{{ r.id }}</span>
              <span class="diff-fields">
                <template v-if="!r.file_on_disk">
                  <em>file missing</em>
                </template>
                <template v-else-if="!r.exists_in_snapshot">
                  <em>will be deleted</em>
                </template>
                <template v-else-if="r.changed_fields?.length">
                  {{ r.changed_fields.join(", ") }}
                </template>
                <template v-else>no changes</template>
              </span>
              <span
                v-if="
                  r.dependent_counts && Object.keys(r.dependent_counts).length
                "
                class="diff-deps"
              >
                <span v-for="(cnt, depKey) in r.dependent_counts" :key="depKey"
                  >{{ depKey }}: {{ cnt }}</span
                >
              </span>
            </div>
          </div>
        </div>
      </template>

      <!-- Full-vault acknowledgement (irreversible destructive action) -->
      <div
        v-if="isFullVaultRestore && preview != null && !missingDependencies"
        class="full-vault-ack"
      >
        <v-checkbox
          v-model="fullVaultAcknowledged"
          density="compact"
          hide-details
          color="error"
          :disabled="restoring"
        >
          <template #label>
            <span class="full-vault-ack-label">
              I understand this will <strong>overwrite the entire vault</strong>
              with the selected snapshot. All metadata changes since the
              snapshot will be lost.
            </span>
          </template>
        </v-checkbox>
      </div>
    </template>

    <!-- ── Footer: none on the picker step ─────────────────────────────── -->
    <template v-if="!isPickerStep" #footer>
      <!-- Replaces the normal actions until the user picks YES or NO. -->
      <template v-if="missingDependencies">
        <AppButton
          variant="secondary"
          :disabled="restoring"
          @click="declineRestoreDependencies"
        >
          No, cancel
        </AppButton>
        <AppButton
          variant="danger"
          icon-left="restore"
          :loading="restoring"
          @click="confirmRestoreDependencies"
        >
          Yes, restore everything
        </AppButton>
      </template>
      <template v-else>
        <div
          v-if="restoreError"
          class="restore-inline-error restore-footer-error"
        >
          {{ restoreError }}
        </div>
        <AppButton variant="secondary" @click="dialogOpen = false">
          Cancel
        </AppButton>
        <AppButton
          variant="danger"
          icon-left="restore"
          :loading="restoring"
          :disabled="!canRestore"
          @click="handleRestore"
        >
          Restore
        </AppButton>
      </template>
    </template>
  </AppDialog>
</template>

<style scoped>
/* Picker step */
.restore-picker-hint {
  font-size: var(--text-sm);
  margin: 0;
  opacity: 0.75;
}

.restore-picker-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.restore-picker-row {
  display: flex;
  align-items: center;
  padding: var(--space-3) var(--space-3);
  border-radius: var(--radius-sm);
  cursor: pointer;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  transition: background 0.1s;
}

.restore-picker-row:hover {
  background: var(--hover-wash);
}

.restore-picker-row--disabled {
  opacity: 0.45;
  cursor: default;
  pointer-events: none;
}

.restore-picker-label {
  flex: 1;
  font-size: var(--text-sm);
  font-style: italic;
  margin-right: var(--space-3);
}

.restore-picker-date {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
  white-space: nowrap;
}

/* Preview step */
/* A column-flex body stretches its children; the back button keeps its width. */
.restore-back {
  align-self: flex-start;
}

.restore-warnings {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.restore-refused {
  font-size: var(--text-sm);
}

.restore-warnings :deep(.v-alert) {
  font-size: var(--text-xs);
}

.restore-preview-header {
  display: flex;
  align-items: center;
}

.restore-preview-cp-label {
  font-size: var(--text-sm);
  font-style: italic;
  flex: 1;
}

.restore-preview-cp-date {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
  margin-left: var(--space-3);
  white-space: nowrap;
}

.restore-summary-grid {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3);
}

.restore-summary-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  background: rgba(var(--v-theme-on-surface), 0.06);
  border-radius: var(--radius-sm);
  padding: var(--space-3) var(--space-5);
  min-width: 80px;
}

.restore-summary-card--danger {
  background: rgba(var(--v-theme-error), 0.12);
  border: 1px solid rgba(var(--v-theme-surface-error), 0.3);
}

.restore-summary-value {
  font-size: var(--text-xl);
  font-weight: 700;
  line-height: 1.2;
}

.restore-summary-label {
  font-size: var(--text-2xs);
  opacity: 0.7;
  text-align: center;
  margin-top: var(--space-1);
}

/* Diff table */
.restore-diff-toggle {
  font-size: var(--text-xs);
  display: flex;
  align-items: center;
  opacity: 0.7;
  color: inherit;
  padding: 0;
  margin-bottom: var(--space-2);
}

.restore-diff-toggle:hover {
  opacity: 1;
}

.restore-diff-table {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  border-radius: var(--radius-sm);
  overflow: hidden;
  font-size: var(--text-xs);
  max-height: 220px;
  overflow-y: auto;
}

.restore-diff-row {
  display: grid;
  grid-template-columns: 80px 60px 1fr auto;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.06);
  align-items: center;
}

.restore-diff-row:last-child {
  border-bottom: none;
}

.restore-diff-row--missing {
  opacity: 0.5;
}

.restore-diff-row--delete {
  color: rgb(var(--v-theme-surface-error));
}

.diff-type {
  font-weight: var(--weight-medium);
  text-transform: capitalize;
}

.diff-id {
  opacity: 0.55;
}

.diff-fields {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.diff-deps {
  display: flex;
  gap: var(--space-3);
  opacity: 0.55;
  flex-shrink: 0;
}

/* Shared */
.restore-loading {
  display: flex;
  align-items: center;
  padding: var(--space-5) 0;
  font-size: var(--text-sm);
  opacity: 0.7;
}

.restore-empty {
  padding: var(--space-5) 0;
  font-size: var(--text-sm);
  opacity: var(--opacity-text-secondary);
  text-align: center;
}

.restore-inline-error {
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-surface-error));
}

.restore-footer-error {
  margin-right: auto;
}

.full-vault-ack {
  padding-top: var(--space-3);
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}

.full-vault-ack-label {
  font-size: var(--text-xs);
  line-height: 1.35;
  color: rgb(var(--v-theme-on-surface));
}

.missing-deps-prompt {
  padding-bottom: var(--space-4);
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.08);
}

.missing-deps-title {
  display: flex;
  align-items: center;
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
  color: rgb(var(--v-theme-surface-warning));
  margin-bottom: var(--space-2);
}

.missing-deps-body {
  font-size: var(--text-xs);
  line-height: 1.4;
  color: rgb(var(--v-theme-on-surface));
}

.missing-deps-list {
  margin: var(--space-2) 0 var(--space-3);
  padding-left: var(--space-5);
}

.missing-deps-list li {
  margin-bottom: var(--space-1);
}
</style>
