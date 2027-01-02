<template>
  <AppDialog
    :open="open"
    size="xl"
    :title="pickModelFile ? 'Choose a model file' : 'Browse for folder'"
    :pad-body="false"
    @close="emit('close')"
    @accept="onAccept"
  >
    <!-- Flush body: the rail and the path bar and rows run edge to edge with
         their own padding. The rail lists every drive, so another drive is one
         click away from any folder (#3665). -->
    <div class="browse-split">
      <nav
        v-if="railGroups.length"
        class="browse-rail"
        aria-label="Drives and places"
      >
        <template v-for="group in railGroups" :key="group.label">
          <div class="section-label browse-rail-label">{{ group.label }}</div>
          <button
            v-for="item in group.items"
            :key="item.path"
            type="button"
            class="browse-rail-item"
            :class="{
              'browse-rail-item--current': item.path === railCurrentPath,
              'browse-rail-item--disabled': !item.ready,
            }"
            :aria-current="item.path === railCurrentPath ? 'location' : undefined"
            :aria-disabled="item.ready ? undefined : 'true'"
            @click="openRailItem(item)"
          >
            <Tooltip
              :text="item.ready ? item.path : 'Not ready'"
              activator="parent"
            />
            <v-icon size="16">{{ RAIL_ICONS[item.kind] || "mdi-harddisk" }}</v-icon>
            <span class="browse-rail-name">{{ item.name }}</span>
            <span v-if="driveMark(item)" class="browse-rail-mark">{{
              driveMark(item)
            }}</span>
          </button>
        </template>
      </nav>
      <div class="browse-body">
        <div class="browse-path-bar">
          <v-icon size="16" class="browse-path-icon">mdi-folder</v-icon>
          <span class="browse-path-text">{{ browsePath }}</span>
          <!-- Every folder picker can make a folder; the file picker picks a
               file, so it has nothing to make. -->
          <template v-if="!pickModelFile">
            <AppBarButton
              ref="newFolderButtonRef"
              icon="folder-plus-outline"
              :disabled="!browsePath || creatingFolder"
              @click="startCreateFolder"
            >
              New folder
            </AppBarButton>
            <span class="browse-path-sep" aria-hidden="true"></span>
          </template>
          <v-checkbox
            v-model="browseShowHidden"
            label="Show hidden"
            density="compact"
            hide-details
            class="browse-hidden-toggle"
          />
        </div>
        <div ref="entriesRef" class="browse-entries" tabindex="-1">
          <div v-if="browseLoading" class="browse-loading">
            <v-progress-circular indeterminate size="24" />
          </div>
          <div v-else-if="browseError" class="browse-error">
            {{ browseError }}
          </div>
          <template v-else>
            <!-- Rows are buttons, like the rail's: Tab reaches them, and Enter
                 or Space opens one (AppDialog leaves Enter on a button to the
                 button). A row that cannot be picked stays focusable so its
                 reason is still read out; the click handler refuses it. -->
            <button
              v-if="browseParent"
              type="button"
              class="browse-entry browse-entry--up"
              aria-label="Up one folder"
              @click="browseUp"
            >
              <v-icon size="16">mdi-arrow-up</v-icon>
              <span class="browse-entry-name">..</span>
            </button>
            <!-- The new folder is named where it will appear, under the up row. -->
            <div
              v-if="creatingFolder"
              class="browse-entry browse-entry--picked browse-entry--naming"
            >
              <v-icon size="16">mdi-folder</v-icon>
              <AppInput
                ref="createFolderInputRef"
                v-model="newFolderName"
                aria-label="New folder name"
                mono
                class="browse-create-input"
                :error="createFolderError || false"
                @enter="createFolder"
                @keydown.esc.stop="!isImeKey($event) && escapeCreateFolder()"
              />
              <span class="browse-create-hint" aria-hidden="true">
                <KeyCap k="Enter" class="fm-kbd" />create
                <KeyCap k="Esc" class="fm-kbd" />cancel
              </span>
            </div>
            <button
              v-for="entry in browseEntries"
              :key="entry.path"
              type="button"
              class="browse-entry"
              :class="{
                'browse-entry--disabled': !!entryDisabledReason(entry.path),
                'browse-entry--picked': entry.path === pickedPath,
              }"
              :data-path="entry.path"
              :aria-disabled="entryDisabledReason(entry.path) ? 'true' : undefined"
              @click="entryClick(entry)"
            >
              <Tooltip
                :text="entryDisabledReason(entry.path) || entry.path"
                activator="parent"
              />
              <v-icon size="16">{{
                entry.is_file ? "mdi-file-outline" : "mdi-folder"
              }}</v-icon>
              <span class="browse-entry-name">{{ entry.name }}</span>
              <span
                v-if="!pickModelFile && entry.path === pickedPath"
                class="browse-entry-new"
                >New</span
              >
              <span
                v-if="entryDisabledReason(entry.path)"
                class="browse-entry-reason"
              >
                {{ entryDisabledReason(entry.path) }}
              </span>
            </button>
          </template>
        </div>
      </div>
    </div>
    <template #footer>
      <AppButton variant="secondary" @click="emit('close')">Cancel</AppButton>
      <AppButton
        variant="primary"
        :disabled="creatingFolder || !chosenPath"
        @click="selectPath"
      >
        {{ selectedName ? `Select "${selectedName}"` : "Select" }}
      </AppButton>
    </template>
  </AppDialog>
</template>

<script setup>
import { computed, nextTick, ref, watch } from "vue";
import {
  browseFilesystem,
  createFilesystemFolder,
  fetchFilesystemPlaces,
} from "../../api/folders";
import Tooltip from "../widgets/Tooltip.vue";
import { useSubmitGuard } from "../../composables/useSubmitGuard";
import { errorDetail } from "../../utils/apiError";
import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";
import KeyCap from "../widgets/KeyCap.vue";
import { isImeKey } from "../../utils/keyboard";

const props = defineProps({
  open: { type: Boolean, default: false },
  registeredPaths: { type: Array, default: () => [] },
  imageRoot: { type: String, default: null },
  alreadyRegisteredLabel: { type: String, default: "Already registered" },
  initialPath: { type: String, default: null },
  // Pick a model FILE rather than the directory being browsed (the shelf's
  // `Add file`). The same dialog rather than a second one: navigating the host
  // filesystem is the whole interaction either way, and only what a click on a
  // row means and what the footer selects differ.
  pickModelFile: { type: Boolean, default: false },
});

const emit = defineEmits(["select", "close"]);

const browsePath = ref("");
/** Where the up row goes; empty at the top of a drive or a configured root. */
const browseParent = ref("");
const drives = ref([]);
const places = ref([]);
/**
 * The row the footer selects instead of the open folder: the file a click
 * chose in file mode, or the folder just made in folder mode. Cleared by
 * navigating.
 */
const pickedPath = ref("");
const browseEntries = ref([]);
const browseLoading = ref(false);
const browseError = ref("");
const browseShowHidden = ref(false);
const creatingFolder = ref(false);
const newFolderName = ref("");
const createFolderError = ref("");
const createFolderInputRef = ref(null);
const newFolderButtonRef = ref(null);
const entriesRef = ref(null);

const chosenPath = computed(
  () => pickedPath.value || (props.pickModelFile ? "" : browsePath.value),
);

function lastSegment(path) {
  if (!path) return "";
  const parts = path.replace(/[\\/]+$/, "").split(/[\\/]/);
  return parts[parts.length - 1] || "/";
}

const selectedName = computed(() => lastSegment(chosenPath.value));

const RAIL_ICONS = {
  drive: "mdi-harddisk",
  usb: "mdi-usb-flash-drive",
  network: "mdi-server-network",
  disc: "mdi-disc",
  home: "mdi-home",
  pictures: "mdi-image",
  downloads: "mdi-download",
};

const railGroups = computed(() =>
  [
    { label: "Drives", items: drives.value },
    { label: "Places", items: places.value },
  ].filter((group) => group.items.length),
);

function trimSeparators(path) {
  return String(path || "").replace(/[\\/]+$/, "");
}

/**
 * The rail item for where the dialog is: a place while the open folder is
 * exactly that place, otherwise the drive the open folder is on.
 */
const railCurrentPath = computed(() => {
  const here = trimSeparators(browsePath.value);
  if (!browsePath.value) return null;
  const place = places.value.find((item) => trimSeparators(item.path) === here);
  if (place) return place.path;
  let current = null;
  for (const drive of drives.value) {
    const root = trimSeparators(drive.path);
    const within =
      here === root || here.startsWith(root + pathSeparator(drive.path));
    if (within && (!current || drive.path.length > current.length)) {
      current = drive.path;
    }
  }
  return current;
});

/** The letter after a Windows drive's name, or `/` after the root's. */
function driveMark(item) {
  return item.letter || (item.path === "/" ? "/" : "");
}

function openRailItem(item) {
  if (!item.ready) return;
  browseDir(item.path);
}

async function loadPlaces() {
  try {
    const listing = await fetchFilesystemPlaces();
    drives.value = listing?.drives ?? [];
    places.value = listing?.places ?? [];
  } catch (error) {
    // The dialog still browses without the rail; only switching drives by
    // click is lost, so say why in the console rather than over the listing.
    console.warn("Folder picker: could not list drives and places", error);
    drives.value = [];
    places.value = [];
  }
}

function pathSeparator(path) {
  return String(path || "").includes("\\") ? "\\" : "/";
}

function joinChildPath(parent, child) {
  const sep = pathSeparator(parent);
  const base = String(parent || "").replace(/[\\/]+$/, "");
  if (!base) return `${sep}${child}`;
  if (/^[A-Za-z]:$/.test(base)) return `${base}\\${child}`;
  return `${base}${sep}${child}`;
}

function entryDisabledReason(entryPath) {
  const norm = entryPath.replace(/[\\/]+$/, "");
  if (props.imageRoot) {
    const root = props.imageRoot.replace(/[\\/]+$/, "");
    if (norm === root) return "PixlStash data folder";
  }
  for (const registered of props.registeredPaths) {
    if (norm === registered.replace(/[\\/]+$/, ""))
      return props.alreadyRegisteredLabel;
  }
  return null;
}

/**
 * Browse to `path`. Opening a row removes that row, and the browser drops focus
 * to <body>, so a keyboard user would start again from the top of the page.
 * When focus was in the listing, it moves to the row for `focusPath` in the new
 * one (the folder just left, after going up), else to its first row.
 */
async function browseDir(path, { focusPath = "" } = {}) {
  const focusInListing = Boolean(
    entriesRef.value?.contains(document.activeElement),
  );
  browseLoading.value = true;
  browseError.value = "";
  // A choice belongs to the directory it was made in: keeping it across a
  // navigation would leave the footer offering a file the list no longer shows.
  pickedPath.value = "";
  // A name typed here belongs to the folder it was typed in.
  cancelCreateFolder();
  try {
    const listing = await browseFilesystem(path, {
      showHidden: browseShowHidden.value,
      includeModelFiles: props.pickModelFile,
    });
    browseEntries.value = listing?.entries ?? [];
    browsePath.value = listing?.path ?? path ?? "/";
    browseParent.value = listing?.parent ?? "";
  } catch (error) {
    browseError.value = errorDetail(error) || "Cannot browse this directory.";
    browseEntries.value = [];
    browseParent.value = "";
  } finally {
    browseLoading.value = false;
  }
  if (focusInListing) {
    await nextTick();
    focusListingRow(focusPath);
  }
}

/**
 * Start where the caller asks, or at the usual folder when that one cannot be
 * listed: a default folder may not exist before its first use, and a typed path
 * may hold a typo.
 */
async function openStartFolder() {
  await browseDir(props.initialPath || null);
  if (props.initialPath && browseError.value) await browseDir(null);
}

function focusListingRow(path) {
  const listing = entriesRef.value;
  if (!listing) return;
  // Only put back the focus the listing lost. If the user moved to another
  // control while the folder loaded, they chose it: taking it back would make
  // their next Enter open a folder instead.
  const active = document.activeElement;
  if (active && active !== document.body && !listing.contains(active)) return;
  const rows = [...listing.querySelectorAll(".browse-entry")];
  const wanted = trimSeparators(path);
  const row =
    (wanted && rows.find((el) => trimSeparators(el.dataset.path) === wanted)) ||
    rows[0];
  // An empty or failed listing has no row; the list itself keeps focus in the
  // dialog, next to the rows that will appear.
  (row || listing).focus();
}

watch(browseShowHidden, () => {
  if (props.open) browseDir(browsePath.value || null);
});

watch(
  () => props.open,
  (isOpen) => {
    if (!isOpen) return;
    browseError.value = "";
    browseEntries.value = [];
    browsePath.value = "";
    browseParent.value = "";
    pickedPath.value = "";
    browseShowHidden.value = false;
    creatingFolder.value = false;
    newFolderName.value = "";
    createFolderError.value = "";
    openStartFolder();
    loadPlaces();
  },
);

function entryClick(entry) {
  if (entry.is_file) {
    // Selecting rather than confirming: a double-click is not the only way in
    // (the footer button is), and a single click that started a copy would be
    // one slip of the pointer away from writing a file nobody chose.
    if (props.pickModelFile) pickedPath.value = entry.path;
    return;
  }
  if (entryDisabledReason(entry.path)) return;
  browseDir(entry.path);
}

function browseUp() {
  if (browseParent.value) {
    browseDir(browseParent.value, { focusPath: browsePath.value });
  }
}

function selectPath() {
  const chosen = chosenPath.value;
  if (!chosen) return;
  emit("select", chosen);
  emit("close");
}

// Plain Enter selects, except while naming a new folder: that field's own
// Enter creates the folder, and must not also confirm the dialog.
function onAccept() {
  if (creatingFolder.value) return;
  selectPath();
}

function startCreateFolder() {
  creatingFolder.value = true;
  newFolderName.value = "";
  createFolderError.value = "";
  requestAnimationFrame(() => {
    createFolderInputRef.value?.$el?.querySelector("input")?.focus();
  });
}

function cancelCreateFolder() {
  creatingFolder.value = false;
  newFolderName.value = "";
  createFolderError.value = "";
}

// The row that had focus goes with Esc; give it back to the button that made it.
async function escapeCreateFolder() {
  cancelCreateFolder();
  await nextTick();
  newFolderButtonRef.value?.focus();
}

async function submitNewFolder() {
  const name = newFolderName.value.trim();
  if (!name) return;
  if (name === "." || name === ".." || /[\\/]/.test(name)) {
    createFolderError.value = "Use a plain folder name.";
    return;
  }
  createFolderError.value = "";
  const here = browsePath.value;
  try {
    const target = joinChildPath(here, name);
    const created = await createFilesystemFolder(target);
    // The user opened another folder meanwhile: the folder is made, but picking
    // it would offer a path that list does not show.
    if (browsePath.value !== here || browseLoading.value) return;
    const path = created?.path || target;
    cancelCreateFolder();
    // Stay here with the new folder picked at the top, where it was named, so
    // the footer selects it without opening it. The name is the server's, in
    // case it resolved the path to another spelling.
    browseEntries.value = [
      { name: lastSegment(path), path, is_dir: true, is_file: false },
      ...browseEntries.value,
    ];
    pickedPath.value = path;
    // Focus on the list, not the row: plain Enter then selects the new folder,
    // where on the row it would open it.
    await nextTick();
    entriesRef.value?.focus();
  } catch (error) {
    if (browsePath.value !== here) return;
    createFolderError.value = errorDetail(error) || "Could not create folder.";
  }
}

// The name field submits on Enter and stays enabled mid-flight (disabling it
// would drop its focus), so a held Enter could ask the filesystem for the same
// directory twice (#647).
const { run: createFolder } = useSubmitGuard(submitNewFolder);
</script>

<style scoped>
.browse-split {
  display: flex;
  flex: 1;
  min-width: 0;
}

/* The rail sits on the page background so it reads as its own area inside
   the dialog, as the app's sidebar sits apart from the grid. */
.browse-rail {
  flex: 0 0 208px;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2) var(--space-3) var(--space-4);
  background: rgb(var(--v-theme-background));
  border-right: 1px solid rgba(var(--v-theme-border), 0.2);
  max-height: 480px;
  overflow-y: auto;
}

.browse-rail-label {
  padding: var(--space-4) var(--space-3) var(--space-2);
}

.browse-rail-item {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: var(--control-h);
  padding: 0 var(--space-3);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--text-sm);
  text-align: left;
  transition: background var(--dur-1) var(--ease-standard);
}

.browse-rail-item:hover:not(.browse-rail-item--disabled) {
  background: var(--hover-wash);
}

.browse-rail-item--current {
  background: var(--active-wash);
  box-shadow: var(--selection-edge);
}

.browse-rail-item--current:hover {
  background:
    linear-gradient(var(--hover-wash), var(--hover-wash)),
    linear-gradient(var(--active-wash), var(--active-wash));
}

.browse-rail-item--disabled {
  opacity: var(--opacity-disabled);
  cursor: not-allowed;
}

.browse-rail-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.browse-rail-mark {
  font-family: var(--font-mono);
  opacity: var(--opacity-text-secondary);
}

.browse-body {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
}

.browse-path-icon {
  opacity: 0.6;
}

.browse-path-bar {
  display: flex;
  align-items: center;
  padding: var(--space-3) var(--space-5);
  border-bottom: 1px solid rgba(var(--v-theme-border), 0.2);
  gap: var(--space-2);
  font-size: var(--text-sm);
}

.browse-path-text {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  opacity: 0.9;
}

.browse-hidden-toggle {
  flex-shrink: 0;
  font-size: var(--text-xs);
}

.browse-path-sep {
  align-self: stretch;
  border-left: 1px solid rgba(var(--v-theme-border), 0.2);
}

/* The naming row is a row, not a button: the field inside takes the clicks. */
.browse-entry--naming {
  cursor: default;
}

.browse-create-input {
  flex: 1;
  min-width: 0;
}

.browse-create-hint {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-shrink: 0;
  font-size: var(--text-2xs);
  opacity: var(--opacity-text-secondary);
}

.browse-entries {
  max-height: 360px;
  overflow-y: auto;
  padding: var(--space-2) 0;
}

.browse-loading {
  display: flex;
  justify-content: center;
  padding: var(--space-6);
}

.browse-error {
  color: rgb(var(--v-theme-surface-error));
  padding: var(--space-4) var(--space-5);
  font-size: var(--text-sm);
}

.browse-entry {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  padding: var(--space-3) var(--space-5);
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  font-size: var(--text-base);
  transition: background 0.15s;
}

.browse-entry:hover:not(.browse-entry--disabled) {
  background: var(--hover-wash);
}

.browse-entry--up {
  opacity: 0.7;
  font-style: italic;
}

.browse-entry--disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

/* The picked file in file mode. A wash plus a left bar, the same pair the shelf
   marks a selected row with, so selection reads the same way in both places. */
.browse-entry--picked {
  background: var(--active-wash);
  box-shadow: var(--selection-edge);
}

.browse-entry-name {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* The subtle Badge on the folder just made. */
.browse-entry-new {
  flex-shrink: 0;
  padding: 0 var(--space-3);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-pill);
  font-size: var(--text-2xs);
  opacity: var(--opacity-text-secondary);
}

.browse-entry-reason {
  font-size: var(--text-2xs);
  opacity: var(--opacity-text-secondary);
  font-style: italic;
  flex-shrink: 0;
}
</style>
