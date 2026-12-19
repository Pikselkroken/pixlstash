<template>
  <div class="tbm tb-export-panel">
    <span class="tbm-caret tbm-caret--icon-center-end"></span>
    <div class="tbm-header">
      <v-icon size="18" class="tbm-header-icon">mdi-tray-arrow-down</v-icon>
      <span class="tbm-title"
        >Export
        <span class="tbm-mono">{{ exportStore.exportCount ?? 0 }}</span>
        picture{{ (exportStore.exportCount ?? 0) === 1 ? "" : "s" }}</span
      >
    </div>

    <div class="tbm-section">
      <div class="tbm-grid-2">
        <label class="tbm-field">
          <span class="tbm-label">Export type</span>
          <div class="tbm-select-wrap">
            <select v-model="tbExportTypeModel" class="tbm-select">
              <option
                v-for="o in exportStore.exportTypeOptions ?? []"
                :key="o.value"
                :value="o.value"
              >
                {{ o.title }}
              </option>
            </select>
            <v-icon size="18" class="tbm-select-chevron"
              >mdi-chevron-down</v-icon
            >
          </div>
        </label>
        <label class="tbm-field">
          <span class="tbm-label">Captions</span>
          <div class="tbm-select-wrap">
            <select
              v-model="tbExportCaptionModeModel"
              class="tbm-select"
              :disabled="exportStore.exportTypeLocksCaptions"
            >
              <option
                v-for="o in exportStore.exportCaptionOptions ?? []"
                :key="o.value"
                :value="o.value"
              >
                {{ o.title }}
              </option>
            </select>
            <v-icon size="18" class="tbm-select-chevron"
              >mdi-chevron-down</v-icon
            >
          </div>
        </label>
        <label class="tbm-field">
          <span class="tbm-label">Resolution</span>
          <div class="tbm-select-wrap">
            <select v-model="tbExportResolutionModel" class="tbm-select">
              <option
                v-for="o in exportStore.exportResolutionOptions ?? []"
                :key="o.value"
                :value="o.value"
              >
                {{ o.title }}
              </option>
            </select>
            <v-icon size="18" class="tbm-select-chevron"
              >mdi-chevron-down</v-icon
            >
          </div>
        </label>
        <label class="tbm-field">
          <span class="tbm-label" data-guide="export.bounding-boxes">Bounding boxes</span>
          <div class="tbm-select-wrap">
            <select
              v-model="tbExportBboxModeModel"
              class="tbm-select"
              :disabled="exportStore.exportTypeLocksCaptions"
            >
              <option
                v-for="o in exportStore.exportBboxOptions ?? []"
                :key="o.value"
                :value="o.value"
              >
                {{ o.title }}
              </option>
            </select>
            <v-icon size="18" class="tbm-select-chevron"
              >mdi-chevron-down</v-icon
            >
          </div>
        </label>
      </div>
      <p v-if="exportStore.exportTypeLocksCaptions" class="tb-export-hint">
        Face crops save only the cropped faces. Captions, boxes, original
        names and the workflow are not saved.
      </p>
      <label
        v-if="tbExportCaptionModeModel === 'tags'"
        class="tbm-field tb-export-tagformat"
      >
        <span class="tbm-label">Tag format</span>
        <div class="tbm-select-wrap">
          <select v-model="tbExportTagFormatModel" class="tbm-select">
            <option
              v-for="o in exportStore.exportTagFormatOptions ?? []"
              :key="o.value"
              :value="o.value"
            >
              {{ o.title }}
            </option>
          </select>
          <v-icon size="18" class="tbm-select-chevron">mdi-chevron-down</v-icon>
        </div>
      </label>
    </div>

    <div class="tbm-section">
      <div class="tbm-grid-2 tb-export-switches">
        <v-switch
          v-model="tbExportIncludeCharacterNameModel"
          label="Character name"
          color="primary"
          density="compact"
          hide-details
          :disabled="
            tbExportCaptionModeModel === 'none' ||
            exportStore.exportTypeLocksCaptions
          "
        />
        <v-switch
          v-model="tbExportUseOriginalFileNamesModel"
          label="Original file names"
          color="primary"
          density="compact"
          hide-details
          :disabled="exportStore.exportTypeLocksCaptions"
        />
        <!-- Off: a stack exports its cover alone. -->
        <v-switch
          v-model="exportStore.exportIncludeStackMembers"
          class="tb-export-whole-stacks"
          label="Whole stacks"
          color="primary"
          density="compact"
          hide-details
        />
        <!-- Starts from, and writes, Settings › Privacy & sharing (#2417). -->
        <v-switch
          class="tb-export-keep-workflow"
          :model-value="
            !exportStore.exportTypeLocksCaptions && prefs.keepWorkflowOnExport
          "
          label="Keep the workflow"
          color="primary"
          density="compact"
          hide-details
          aria-describedby="tb-export-keep-workflow-hint"
          :disabled="isReadOnly || exportStore.exportTypeLocksCaptions"
          @update:model-value="(v) => prefs.saveKeepWorkflowOnExport(v)"
        />
      </div>
      <p id="tb-export-keep-workflow-hint" class="tb-export-hint">
        Keep the workflow starts from Settings › Privacy & sharing.
      </p>
    </div>

    <div class="tbm-section">
      <AppButton
        variant="primary"
        icon-left="tray-arrow-down"
        block
        @click="onExport"
      >
        Export
      </AppButton>
      <AppButton
        class="tb-export-folder-btn"
        icon-left="folder-download-outline"
        block
        data-guide="export.export-to-folder"
        tooltip="Write straight into a folder on this machine, then open it - no ZIP or download step"
        @click="folderBrowserOpen = true"
      >
        Export to Folder…
      </AppButton>
    </div>

    <FolderBrowser
      :open="folderBrowserOpen"
      allow-create-folder
      @select="onFolderSelected"
      @close="folderBrowserOpen = false"
    />
  </div>
</template>

<script setup>
import { computed, ref } from "vue";
import { useExportStore } from "../../stores/useExportStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import { isReadOnly } from "../../utils/apiClient";
import FolderBrowser from "../editors/FolderBrowser.vue";
import AppButton from "../widgets/AppButton.vue";

const emit = defineEmits(["confirm-export", "confirm-export-folder"]);

const folderBrowserOpen = ref(false);

const exportStore = useExportStore();
const prefs = useUserPrefsStore();

const tbExportTypeModel = computed({
  get: () => exportStore.exportType,
  set: (v) => {
    exportStore.exportType = v;
  },
});
// While the type ignores an option it reads as off, and the person's choice
// waits in the store for Full images.
const tbExportCaptionModeModel = computed({
  get: () =>
    exportStore.exportTypeLocksCaptions ? "none" : exportStore.exportCaptionMode,
  set: (v) => {
    exportStore.exportCaptionMode = v;
  },
});
const tbExportTagFormatModel = computed({
  get: () => exportStore.exportTagFormat,
  set: (v) => {
    exportStore.exportTagFormat = v;
  },
});
const tbExportResolutionModel = computed({
  get: () => exportStore.exportResolution,
  set: (v) => {
    exportStore.exportResolution = v;
  },
});
const tbExportBboxModeModel = computed({
  get: () =>
    exportStore.exportTypeLocksCaptions ? "none" : exportStore.exportBboxMode,
  set: (v) => {
    exportStore.exportBboxMode = v;
  },
});
const tbExportIncludeCharacterNameModel = computed({
  get: () =>
    !exportStore.exportTypeLocksCaptions &&
    exportStore.exportIncludeCharacterName,
  set: (v) => {
    exportStore.exportIncludeCharacterName = v;
  },
});
const tbExportUseOriginalFileNamesModel = computed({
  get: () =>
    !exportStore.exportTypeLocksCaptions &&
    exportStore.exportUseOriginalFileNames,
  set: (v) => {
    exportStore.exportUseOriginalFileNames = v;
  },
});

function onExport() {
  exportStore.exportMenuOpen = false;
  emit("confirm-export");
}

function onFolderSelected(path) {
  folderBrowserOpen.value = false;
  exportStore.exportMenuOpen = false;
  emit("confirm-export-folder", path);
}
</script>

<style scoped>
.tb-export-panel {
  width: 392px;
  max-width: 92vw;
}

.tb-export-tagformat {
  margin-top: var(--space-4);
}

/* Vuetify's switch label is 1rem at 0.6 opacity; take the UI ramp, as the
   settings panes do, so two switches fit side by side. */
.tb-export-switches :deep(.v-label) {
  font-size: var(--text-sm);
  opacity: 1;
  color: rgb(var(--v-theme-on-panel));
}
.tb-export-switches :deep(.v-switch) {
  --v-input-control-height: 32px;
}

.tb-export-hint {
  margin: var(--space-1) 0 0;
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.tb-export-folder-btn {
  margin-top: var(--space-2);
}
</style>
