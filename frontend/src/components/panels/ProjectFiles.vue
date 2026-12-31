<template>
  <div class="pf-wrapper">
    <!-- Header bar: always visible, also acts as drop target when collapsed.
         Both drop targets attach what is dropped, so they carry
         data-owns-file-drop for the window's importer to leave it alone. -->
    <div
      class="pf-header"
      data-owns-file-drop
      :class="{ 'pf-drag-active': dragOver && !expanded }"
      @click="toggleExpanded"
      @dragover.prevent="onDragOver"
      @dragleave="onDragLeave"
      @drop.prevent="onDrop"
    >
      <v-icon size="16" class="pf-header-icon">mdi-paperclip</v-icon>
      <span class="pf-title">Project Files</span>
      <span v-if="files.length > 0" class="pf-count">{{ files.length }}</span>
      <span class="pf-spacer"></span>
      <v-icon size="16" class="pf-chevron">
        {{ expanded ? "mdi-chevron-down" : "mdi-chevron-right" }}
      </v-icon>
    </div>

    <!-- Expanded panel -->
    <div
      v-if="expanded"
      class="pf-panel"
      data-owns-file-drop
      :class="{ 'pf-drag-active': dragOver }"
      @dragover.prevent="onDragOver"
      @dragleave="onDragLeave"
      @drop.prevent="onDrop"
    >
      <!-- Drag overlay -->
      <div v-if="dragOver" class="pf-drop-overlay">
        <v-icon size="36">mdi-upload-outline</v-icon>
        <span>Drop files or URLs here</span>
      </div>

      <!-- Empty state -->
      <div v-else-if="files.length === 0 && !uploading" class="pf-empty">
        <v-icon size="30" class="pf-empty-icon">mdi-upload-outline</v-icon>
        <span>Drag files or URLs here to add</span>
        <AppButton
          size="sm"
          icon-left="link-plus"
          class="pf-add-url-btn--empty"
          @click.stop="showUrlForm = !showUrlForm"
        >
          Add a URL
        </AppButton>
      </div>

      <!-- Uploading indicator -->
      <div v-else-if="uploading" class="pf-uploading">
        <v-progress-circular indeterminate size="20" width="2" />
        <span>Uploading…</span>
      </div>

      <!-- File grid -->
      <div v-if="files.length > 0 && !dragOver" class="pf-grid">
        <div
          v-for="file in files"
          :key="file.id"
          class="pf-file-card"
          :class="{ 'pf-url-card': file.url }"
          :title="file.url ? undefined : file.original_filename"
          @click="openFile(file)"
        >
          <Tooltip :text="file.url || ''" activator="parent" />
          <button
            class="pf-file-delete"
            aria-label="Remove"
            @click.stop="deleteFile(file)"
          >
            <Tooltip text="Remove" activator="parent" :describe="false" />
            <v-icon size="13">mdi-close</v-icon>
          </button>
          <v-icon size="34" class="pf-file-icon">{{ fileIcon(file) }}</v-icon>
          <div class="pf-file-name">
            {{ file.url ? urlLabel(file) : file.original_filename }}
          </div>
          <div v-if="!file.url" class="pf-file-meta">
            {{ formatBytes(file.file_size) }}<br />{{
              formatDate(file.created_at)
            }}
          </div>
        </div>
      </div>

      <!-- Drop hint + add URL when files already exist -->
      <div v-if="files.length > 0 && !dragOver" class="pf-drop-hint">
        <v-icon size="12">mdi-upload-outline</v-icon>
        Drag more files or URLs here
        <span class="pf-hint-sep">·</span>
        <AppButton
          variant="ghost"
          size="sm"
          icon-left="link-plus"
          @click.stop="showUrlForm = !showUrlForm"
        >
          Add URL
        </AppButton>
      </div>

      <!-- Add URL form -->
      <div v-if="showUrlForm && !dragOver" class="pf-url-form">
        <input
          ref="urlInputEl"
          v-model="urlInput"
          class="pf-url-input"
          placeholder="https://..."
          @keydown.enter="!isImeKey($event) && addUrl()"
          @keydown.escape="!isImeKey($event) && (showUrlForm = false)"
        />
        <input
          v-model="urlTitle"
          class="pf-url-input"
          placeholder="Label (optional)"
          @keydown.enter="!isImeKey($event) && addUrl()"
          @keydown.escape="!isImeKey($event) && (showUrlForm = false)"
        />
        <div class="pf-url-form-actions">
          <AppButton size="sm" @click="showUrlForm = false"> Cancel </AppButton>
          <AppButton
            variant="primary"
            size="sm"
            icon-left="plus"
            :disabled="!urlInput.trim()"
            :loading="addingUrl"
            @click="addUrl"
          >
            Add
          </AppButton>
        </div>
      </div>

      <!-- Error -->
      <div v-if="uploadError" class="pf-error">{{ uploadError }}</div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, nextTick } from "vue";
import { VProgressCircular } from "vuetify/components";
import {
  listProjectAttachments,
  uploadProjectAttachment,
  addProjectAttachmentUrl,
  deleteProjectAttachment,
} from "../../api/projects";
import { useSubmitGuard } from "../../composables/useSubmitGuard";
import { errorDetail } from "../../utils/apiError";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { API_BASE_URL, appendShareToken } from "../../utils/apiClient";
import { isOwnShareCopyDrop } from "../../utils/shareDrag.js";
import { isModelFile } from "../../utils/media.js";
import { isImeKey } from "../../utils/keyboard";
const props = defineProps({
  projectId: { type: Number, required: true },
  backendUrl: { type: String, default: () => API_BASE_URL },
});

const expanded = ref(false);
const files = ref([]);
const dragOver = ref(false);
// The project an upload is running for, so a switch does not carry its
// spinner to the next project.
const uploadingTo = ref(null);
const uploading = computed(() => uploadingTo.value === props.projectId);
const uploadError = ref(null);
const showUrlForm = ref(false);
const urlInput = ref("");
const urlTitle = ref("");
const urlInputEl = ref(null);

let dragLeaveTimer = null;

// Each read, and each scope switch, takes the next number, and only the read
// holding the latest one writes. Comparing project ids is not enough: after a
// switch away and back, an older read for the same project could land last.
let filesRead = 0;

async function fetchFiles() {
  const read = (filesRead += 1);
  try {
    const list = await listProjectAttachments(props.projectId);
    if (read === filesRead) files.value = list;
  } catch (e) {
    // The panel renders empty rather than broken; log so a failing fetch is
    // not indistinguishable from a project with no files.
    console.warn("Failed to load the project's attachments", e);
    if (read === filesRead) files.value = [];
  }
}

function toggleExpanded() {
  expanded.value = !expanded.value;
  if (expanded.value && files.value.length === 0) {
    fetchFiles();
  }
  if (!expanded.value) {
    showUrlForm.value = false;
  }
}

function onDragOver() {
  clearTimeout(dragLeaveTimer);
  dragOver.value = true;
}

function onDragLeave() {
  // Small debounce to avoid flicker when moving between child elements
  dragLeaveTimer = setTimeout(() => {
    dragOver.value = false;
  }, 80);
}

async function onDrop(e) {
  dragOver.value = false;
  // The panel outlives a scope switch, so the project is the one dropped on,
  // read before the first await rather than on each file.
  const projectId = props.projectId;

  // Auto-expand when something is dropped onto the collapsed header
  if (!expanded.value) expanded.value = true;

  // --- URL drop (dragging a tab or link from a browser) ---
  const dt = e.dataTransfer;
  const uriList =
    dt?.getData("text/uri-list") || dt?.getData("text/plain") || "";
  const droppedUrls = uriList
    .split(/\r?\n/)
    .map((u) => u.trim())
    .filter((u) => u && !u.startsWith("#") && /^https?:\/\//.test(u));

  if (droppedUrls.length) {
    uploadError.value = null;
    try {
      for (const url of droppedUrls) {
        const created = await addProjectAttachmentUrl(projectId, url, url);
        if (projectId === props.projectId) files.value.push(created);
      }
    } catch (err) {
      if (projectId === props.projectId) {
        uploadError.value = errorDetail(err) || "Could not save URL.";
      }
    }
    return;
  }

  // --- File drop ---
  // A drag-out dropped back is PixlStash's own copies; the window says so.
  if (isOwnShareCopyDrop(dt)) return;
  // The model shelf takes a model file wherever it is dropped
  // (useWindowFileImport), so it is not attached here as well.
  const droppedFiles = Array.from(dt?.files ?? []).filter(
    (file) => !isModelFile(file),
  );
  if (!droppedFiles.length) return;

  uploadError.value = null;
  uploadingTo.value = projectId;
  try {
    for (const file of droppedFiles) {
      await uploadProjectAttachment(projectId, file);
    }
    await fetchFiles();
  } catch (err) {
    if (projectId === props.projectId) {
      uploadError.value =
        errorDetail(err) || "Upload failed. Please try again.";
    }
  } finally {
    if (uploadingTo.value === projectId) uploadingTo.value = null;
  }
}

function openFile(file) {
  if (file.url) {
    // Links saved before the backend checked the scheme may still hold a
    // javascript: URL, which would run in this viewer's session.
    if (!/^https?:\/\//i.test(file.url)) {
      console.warn("Refusing to open a non-web project link", file.id);
      return;
    }
    window.open(file.url, "_blank", "noopener,noreferrer");
  } else {
    downloadFile(file);
  }
}

function downloadFile(file) {
  const url = `${props.backendUrl}/projects/${props.projectId}/attachments/${file.id}`;
  const a = document.createElement("a");
  a.href = appendShareToken(url);
  a.download = file.original_filename;
  a.click();
}

async function deleteFile(file) {
  if (!window.confirm(`Remove "${file.original_filename}"?`)) return;
  const projectId = props.projectId;
  try {
    await deleteProjectAttachment(projectId, file.id);
    files.value = files.value.filter((f) => f.id !== file.id);
  } catch (e) {
    console.error("Failed to delete the project attachment", e);
    if (projectId === props.projectId) {
      uploadError.value = "Could not delete file. Please try again.";
    }
  }
}

async function submitUrl() {
  const url = urlInput.value.trim();
  if (!url) return;
  const title = urlTitle.value.trim() || url;
  uploadError.value = null;
  const projectId = props.projectId;
  try {
    const created = await addProjectAttachmentUrl(projectId, url, title);
    if (projectId === props.projectId) files.value.push(created);
    urlInput.value = "";
    urlTitle.value = "";
    showUrlForm.value = false;
  } catch (err) {
    if (projectId === props.projectId) {
      uploadError.value = errorDetail(err) || "Could not save URL.";
    }
  }
}

// One attachment per submit (#647). The two inputs both submit on Enter and the
// fields are only cleared after the await, so without this a second Enter or a
// double-click on Add posts the same URL twice.
const { pending: addingUrl, run: addUrl } = useSubmitGuard(submitUrl);

function urlLabel(file) {
  const name = file.original_filename || "";
  // If no custom label was given (original_filename is the raw URL), strip the protocol
  if (name === file.url || /^https?:\/\//.test(name)) {
    return name.replace(/^https?:\/\//, "").replace(/\/$/, "");
  }
  return name;
}

function fileIcon(file) {
  if (file.url) return "mdi-link-variant";
  const mimeType = file.mime_type;
  if (!mimeType) return "mdi-file-outline";
  if (mimeType.startsWith("image/")) return "mdi-file-image-outline";
  if (mimeType.startsWith("video/")) return "mdi-file-video-outline";
  if (mimeType.startsWith("audio/")) return "mdi-file-music-outline";
  if (mimeType === "application/pdf") return "mdi-file-pdf-box";
  if (
    mimeType.startsWith("text/") ||
    mimeType === "application/json" ||
    mimeType === "application/xml"
  )
    return "mdi-file-document-outline";
  if (
    mimeType.includes("zip") ||
    mimeType.includes("tar") ||
    mimeType.includes("rar") ||
    mimeType.includes("7z")
  )
    return "mdi-folder-zip-outline";
  return "mdi-file-outline";
}

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDate(dateStr) {
  if (!dateStr) return "";
  try {
    return new Date(dateStr).toLocaleDateString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
    });
  } catch {
    return dateStr;
  }
}

watch(
  () => showUrlForm.value,
  (val) => {
    if (val) {
      nextTick(() => urlInputEl.value?.focus());
    } else {
      urlInput.value = "";
      urlTitle.value = "";
    }
  },
);

watch(
  () => props.projectId,
  () => {
    filesRead += 1;
    files.value = [];
    uploadError.value = null;
    if (expanded.value) fetchFiles();
  },
);

onMounted(() => {
  fetchFiles();
});
</script>

<style scoped>
.pf-wrapper {
  overflow: visible;
}

.pf-header {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-1) var(--space-4);
  min-height: 38px;
  cursor: pointer;
  user-select: none;
  color: rgb(var(--v-theme-sidebar-text));
  font-size: var(--text-md);
  font-weight: var(--weight-semibold);
  white-space: nowrap;
}

.pf-header:hover {
  color: rgb(var(--v-theme-sidebar-text));
}

.pf-header.pf-drag-active {
  background: var(--active-wash);
}

.pf-header-icon {
  color: rgb(var(--v-theme-sidebar-text)) !important;
  margin-right: var(--space-2);
}

.pf-title {
  flex: 1;
}

.pf-count {
  color: inherit;
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
  padding: 0 var(--space-2);
  border-radius: var(--radius-md);
  min-width: 18px;
  text-align: center;
}

.pf-spacer {
  flex: 1;
}

.pf-chevron {
  opacity: 0.5;
  color: rgb(var(--v-theme-sidebar-text)) !important;
  flex-shrink: 0;
}

/* ---- Panel ---- */
.pf-panel {
  position: relative;
  border-top: 1px solid rgba(var(--v-theme-border), 0.3);
  padding: var(--space-3);
  min-height: 72px;
  background: rgb(var(--v-theme-surface));
  border-radius: 0 0 var(--radius-sm) var(--radius-sm);
  box-shadow: inset 1px 1px 3px rgba(var(--v-theme-shadow), 0.12);
}

.pf-panel.pf-drag-active {
  background: var(--active-wash);
}

.pf-drop-overlay {
  position: absolute;
  inset: 0;
  z-index: var(--z-raised);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--space-3);
  background: var(--active-wash);
  border-radius: 0 0 var(--radius-md) var(--radius-md);
  color: var(--active-text);
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
  border: 2px dashed var(--active-bar);
  pointer-events: none;
}

.pf-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--space-3);
  min-height: 72px;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  font-size: var(--text-sm);
}

.pf-empty-icon {
  color: rgba(var(--v-theme-on-surface), 0.25) !important;
}

.pf-uploading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-3);
  min-height: 72px;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  font-size: var(--text-sm);
}

/* ---- File grid ---- */
.pf-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(72px, 1fr));
  gap: var(--space-1);
}

.pf-file-card {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: var(--space-3) var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  cursor: pointer;
  background: transparent;
  border: 1px solid transparent;
  transition:
    background 0.1s,
    border-color 0.1s;
  overflow: hidden;
  text-align: center;
}

.pf-file-card:hover {
  background: var(--hover-wash);
}

.pf-file-card:hover .pf-file-delete {
  opacity: 0.45;
}

.pf-file-delete {
  position: absolute;
  top: 2px;
  right: 2px;
  background: rgba(var(--v-theme-surface), 0.6);
  border-radius: 50%;
  width: 18px;
  height: 18px;
  display: flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition:
    opacity 0.12s,
    background 0.12s;
  color: rgba(var(--v-theme-on-surface), 0.5);
  padding: 0;
}

.pf-file-delete:hover {
  /* Solid, so the authored `on-error` pair actually applies (4.86:1 / 4.68:1).
     At 80% the fill lightens and the glyph falls to 3.49:1. */
  background: rgb(var(--v-theme-error));
  color: rgb(var(--v-theme-on-error));
  opacity: 1 !important;
}

.pf-file-icon {
  color: rgba(var(--v-theme-on-surface), 0.65) !important;
  margin-bottom: var(--space-2);
}

.pf-file-name {
  font-size: var(--text-xs);
  line-height: 1.2;
  word-break: break-all;
  max-width: 100%;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  color: rgb(var(--v-theme-on-surface));
}

.pf-file-meta {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  margin-top: var(--space-2);
  line-height: 1.3;
}

/* ---- Footer hints ---- */
.pf-drop-hint {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  margin-top: var(--space-3);
}

.pf-error {
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-surface-error));
  text-align: center;
  margin-top: var(--space-3);
  padding: var(--space-2) var(--space-3);
  background: rgba(var(--v-theme-error), 0.08);
  border-radius: var(--radius-sm);
}

/* ---- URL cards ---- */
.pf-url-card .pf-file-icon {
  color: rgba(var(--v-theme-accent), 0.75) !important;
}

.pf-url-meta {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  margin-top: var(--space-2);
  line-height: 1.3;
  word-break: break-all;
  max-width: 100%;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

/* ---- Add URL button (inline hint) ---- */
.pf-hint-sep {
  opacity: 0.4;
}

.pf-add-url-btn--empty {
  margin-top: var(--space-2);
}

/* ---- URL form ---- */
.pf-url-form {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3) var(--space-2) var(--space-1);
}

.pf-url-input {
  width: 100%;
  background: rgba(var(--v-theme-on-surface), 0.06);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.15);
  border-radius: var(--radius-sm);
  padding: var(--space-2) var(--space-3);
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-on-surface));
  box-sizing: border-box;
}

.pf-url-form-actions {
  display: flex;
  gap: var(--space-2);
  justify-content: flex-end;
}
</style>
