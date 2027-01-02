<script setup>
import {
  computed,
  defineAsyncComponent,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from "vue";
import { useTheme } from "vuetify";
import { rememberTheme } from "./utils/themeMemory";
import { storeToRefs } from "pinia";
import { useRoute, useRouter } from "vue-router";
import { useReviewRoute } from "./composables/useReviewRoute";
import { isReadOnly, sessionContext } from "./utils/apiClient";
import { getInstallId } from "./api/telemetry";
import { defaultInstallType } from "./utils/telemetryPayload";
import { useSelectionStore } from "./stores/useSelectionStore";
import { useFilterStore } from "./stores/useFilterStore";
import { useGridStore } from "./stores/useGridStore";
import { useSidebarStore } from "./stores/useSidebarStore";
import { useWorkflowTemplatesStore } from "./stores/useWorkflowTemplatesStore";
import { useWorkflowOperationsStore } from "./stores/useWorkflowOperationsStore";
import { useStudioStore } from "./stores/useStudioStore";
import { useLocationDrawStore } from "./stores/useLocationDrawStore";
import { useTrainingStore } from "./stores/useTrainingStore";
import { useUserPrefsStore } from "./stores/useUserPrefsStore";
import { useRunDialogStore } from "./stores/useRunDialogStore";
import { useUpscaleStore } from "./stores/useUpscaleStore";
import { useFolderMappingStore } from "./stores/useFolderMappingStore";
import { useProjectStore } from "./stores/useProjectStore";
import { useWsStore } from "./stores/useWsStore";
import { useReviewSessionsStore } from "./stores/useReviewSessionsStore";
import { useSnapshotsStore } from "./stores/useSnapshotsStore";
import { useTasksStore } from "./stores/useTasksStore";
import { useOperationStore } from "./stores/useOperationStore";
import { useEntityListsStore } from "./stores/useEntityListsStore";
import { useLightboxWindowStore } from "./stores/useLightboxWindowStore";
import { createPictureSet } from "./api/pictureSets";
import { errorDetail } from "./utils/apiError";
import { buildingSetOf, freeTrainingSetName } from "./utils/trainingSetBuild";
import { DEFAULT_TIMEOUTS, useNoticeStore } from "./stores/useNoticeStore";
import { useGuideStore } from "./stores/useGuideStore";
import {
  useLibrariesStore,
  useLibrarySwitchStore,
} from "./stores/useLibrariesStore";
import {
  ALL_PICTURES_ID,
  SCRAPHEAP_PICTURES_ID,
  UNASSIGNED_PICTURES_ID,
  useViewStore,
} from "./stores/useViewStore";
import { useAppConfig } from "./composables/useAppConfig";
import { useAppNavigation } from "./composables/useAppNavigation";
import { useGlobalKeydown } from "./composables/useGlobalKeydown";
import { useWindowFileImport } from "./composables/useWindowFileImport";
import { useAppSettingsHandlers } from "./composables/useAppSettingsHandlers";
import { useUpdatesSocket } from "./composables/useUpdatesSocket";
import { useSidebarRefresh } from "./composables/useSidebarRefresh";
import { useViewportLayout } from "./composables/useViewportLayout";
import { useAppEntityActions } from "./composables/useAppEntityActions";
import { useSearchBarSync } from "./composables/useSearchBarSync";
import { libraryDocumentTitle } from "./utils/libraryChrome";
import { markEnd, markStart } from "./utils/perfMarks";
import { isEditableElement, LIGHTBOX_HOST_ID } from "./utils/dom";
import { takeFullRestoreFailure } from "./utils/fullRestoreTransition";
import { isLightboxStep } from "./utils/lightboxRoute";

import SideBar from "./components/panels/SideBar.vue";
import WorkflowsSidebar from "./components/panels/WorkflowsSidebar.vue";
import TitleBar from "./components/TitleBar.vue";
import PhotosImportDialog from "./components/io/PhotosImportDialog.vue";
import RestoreConfirmDialog from "./components/widgets/RestoreConfirmDialog.vue";
import TelemetryConsentDialog from "./components/dialogs/TelemetryConsentDialog.vue";
import ImageGrid from "./components/views/ImageGrid.vue";
import StatsSidebar from "./components/panels/StatsSidebar.vue";
import GuideWelcome from "./components/guide/GuideWelcome.vue";
import GuideWizard from "./components/guide/GuideWizard.vue";
import InspectorEdgeTab from "./components/widgets/InspectorEdgeTab.vue";
import NoticeHost from "./components/widgets/NoticeHost.vue";
import ShortcutsDialog from "./components/widgets/ShortcutsDialog.vue";
import ConfirmDialog from "./components/widgets/ConfirmDialog.vue";
import ModelDropFolderDialog from "./components/dialogs/ModelDropFolderDialog.vue";
import TrainLoraDialog from "./components/io/TrainLoraDialog.vue";
import VastSettingsDialog from "./components/dialogs/VastSettingsDialog.vue";
import TrainingSetBuild from "./components/views/TrainingSetBuild.vue";
import CharacterSheetsDialog from "./components/io/CharacterSheetsDialog.vue";
import LocationAnglesDialog from "./components/io/LocationAnglesDialog.vue";
import FaceClustersDialog from "./components/io/FaceClustersDialog.vue";
import LibrarySwitchOverlay from "./components/settings/LibrarySwitchOverlay.vue";
import Tooltip from "./components/widgets/Tooltip.vue";
import { useFloatingBottomInset } from "./composables/useBottomAnchor";
import { toPx } from "./utils/floatingBottom.js";

// These surfaces are mutually exclusive with the primary grid (or explicitly
// opened on demand), so keep their heavier feature code out of app startup.
const DuplicateQueue = defineAsyncComponent(
  () => import("./components/views/DuplicateQueue.vue"),
);
const ModelShelf = defineAsyncComponent(
  () => import("./components/views/ModelShelf.vue"),
);
const LibraryInsights = defineAsyncComponent(
  () => import("./components/views/LibraryInsights.vue"),
);
const MovesReview = defineAsyncComponent(
  () => import("./components/views/MovesReview.vue"),
);
const ReviewSessionsOverlay = defineAsyncComponent(
  () => import("./components/views/ReviewSessionsOverlay.vue"),
);
const ReviewsInspector = defineAsyncComponent(
  () => import("./components/reviews/ReviewsInspector.vue"),
);
// The Workflows grid, on `/workflows` since F1b. Async like every other
// destination, and for the same reason — nothing that is not on screen
// belongs in the first chunk.
const WorkflowsView = defineAsyncComponent(
  () => import("./components/views/WorkflowsView.vue"),
);
// Its right rail (v1.12 F3), a component of its own rather than a branch
// inside StatsSidebar: that panel fetches on watchers, so a
// hidden-but-mounted copy would keep asking for numbers nobody is looking at.
// The Studio (#2819): its sidebar and its screen, loaded when it is opened.
// The screen draws its own inspector in a lightbox, so the rail stays empty.
const StudioSidebar = defineAsyncComponent(
  () => import("./components/panels/StudioSidebar.vue"),
);
// The Guide (#2825), async like the other places of its own.
const GuideSidebar = defineAsyncComponent(
  () => import("./components/guide/GuideSidebar.vue"),
);
const GuideView = defineAsyncComponent(
  () => import("./components/guide/GuideView.vue"),
);
const StudioView = defineAsyncComponent(
  () => import("./components/views/StudioView.vue"),
);
const OperationInspector = defineAsyncComponent(
  () => import("./components/panels/OperationInspector.vue"),
);
const TemplateInspector = defineAsyncComponent(
  () => import("./components/panels/TemplateInspector.vue"),
);
const WorkflowTab = defineAsyncComponent(
  () => import("./components/panels/WorkflowTab.vue"),
);
// The Models workspace's sidebar (#2168), loaded with the screen it serves.
const ModelsSideBar = defineAsyncComponent(
  () => import("./components/panels/ModelsSideBar.vue"),
);
// The Models screen's rail (Models | Tasks), for the same reason: the stats it
// replaces there describe the library, and a hidden copy would keep fetching.
const ModelsRail = defineAsyncComponent(
  () => import("./components/panels/ModelsRail.vue"),
);
// The two Run popups (v1.12 F5). Mounted here rather than in the grid: they
// are opened from the grid's menus, from the lightbox and from the Workflows
// view's Workflow tab, and this is the only parent all three share.
const RunDialog = defineAsyncComponent(
  () => import("./components/io/RunDialog.vue"),
);
const MakeMoreDialog = defineAsyncComponent(
  () => import("./components/io/MakeMoreDialog.vue"),
);
// Upscale… (#1868), opened from the selection pill and the lightbox.
const UpscaleDialog = defineAsyncComponent(
  () => import("./components/io/UpscaleDialog.vue"),
);

// --- Stores ---
const selectionStore = useSelectionStore();
const filterStore = useFilterStore();
const gridStore = useGridStore();
const sidebarStore = useSidebarStore();
const workflowTemplatesStore = useWorkflowTemplatesStore();
const workflowOperationsStore = useWorkflowOperationsStore();
const studioStore = useStudioStore();
const trainingStore = useTrainingStore();
const userPrefsStore = useUserPrefsStore();
const runDialogStore = useRunDialogStore();
const upscaleStore = useUpscaleStore();
const projectStore = useProjectStore();
const wsStore = useWsStore();
const reviewSessionsStore = useReviewSessionsStore();
const snapshotsStore = useSnapshotsStore();
const tasksStore = useTasksStore();
const entityLists = useEntityListsStore();
const operationStore = useOperationStore();
const librariesStore = useLibrariesStore();
const librarySwitchStore = useLibrarySwitchStore();
const { activeLibrary, importingName } = storeToRefs(librariesStore);
const { overlayOpen: librarySwitchOverlayOpen } =
  storeToRefs(librarySwitchStore);
const noticeStore = useNoticeStore();
const guide = useGuideStore();
const guideViewRef = ref(null);
// Owns route → view resolution (the app's single route watcher). Route pushing
// stays here in App.vue; see stores/useViewStore.js.
// Keycap labels for the shortcuts dialog. The binding accepts Ctrl and Meta
// everywhere; only the hint is platform-specific.

// --- Router ---
const route = useRoute();
const router = useRouter();

// Keeps the tag-review overlay in the URL (?review=…), the same way ImageGrid
// keeps the image lightbox in ?overlay=<id>. See useReviewRoute.js.
useReviewRoute(route, router, reviewSessionsStore, { watch });

// The multi-select (union/overlap) bar is shown at the grid's bottom edge
// whenever more than one character or set is selected (mirrors ImageGrid's
// isMultiCharacterView / isSetOverlapView). Used to lift the F1 shortcuts FAB
// above that bar so it overlaps the visible grid, not the bar.
const multiSelectBarShown = computed(
  () =>
    (selectionStore.selectedCharacterIds?.length ?? 0) > 1 ||
    (selectionStore.selectedSetIds?.length ?? 0) > 1,
);

// --- Theme ---
const theme = useTheme();

// --- Component & DOM refs ---
const gridContainer = ref(null);
const sidebarRef = ref(null);
const sidebarShellRef = ref(null);
const mainAreaRef = ref(null);
const gridWrapperRef = ref(null);
const statsSidebarRef = ref(null);

// --- Local UI state ---
const shortcutsDialogOpen = ref(false);
const telemetryConsentOpen = ref(false);
const telemetryConsentIsUpgrade = ref(false);
// Initial setup comes first: the telemetry question waits until the library
// has been counted and any folder-mapping wizard (a pending mapping, or the
// first-run offer to import the pictures already in the folder) is closed.
//
// It waits on the wizard being OPEN, never on `mappingStore.pending`. That
// entry is localStorage-backed and unbounded: a `local_import` saved against a
// library that was since detached, or a legacy `reference` entry, is one the
// sidebar's auto-open deliberately refuses - so gating on it suppressed the
// question for the life of the install. It fails closed
// (`telemetry_send_install_id` defaults false), so the cost was a prompt the
// owner never saw rather than a choice made for them. `librarySettled` is what
// carries the ordering now; see `onLibraryLoaded`.
const librarySettled = ref(false);
const mappingStore = useFolderMappingStore();
const telemetryConsentVisible = computed(
  () =>
    telemetryConsentOpen.value &&
    librarySettled.value &&
    !mappingStore.wizardOpen,
);
const telemetryInstallIsNew = ref(false);
const photosDialogOpen = ref(false);
// Seeded from the marker the server substituted into the document, not from
// "pip" -- see `defaultInstallType` for why the value held here before
// `/version` answers is the one that actually gets reported. The fetch below
// still refreshes it for everything else that reads this ref.
const installType = ref(defaultInstallType());
const appVersion = ref("");
const dockerVariant = ref("gpu");
const loading = ref(null);
const error = ref(null);

// --- Config tracking ---
// Loading the user's config and persisting UI options back lives in
// useAppConfig; App.vue only supplies the layout re-measure that a
// thumbnail-size change needs.
// Sidebar entry clicks and the route pushes that follow them. Reading the
// route back into the stores is useViewStore's job, not this one's.
const {
  isDuplicatesView,
  isModelsView,
  isInsightsView,
  isMovesView,
  isInboxView,
  isWorkflowsView,
  isStudioView,
  isGuideView,
  handleSelectInsights,
  handleSelectMoves,
  handleSelectInbox,
  handleInsightAction,
  handleSelectCharacter,
  handleSelectSet,
  handleSelectFolder,
  handleSearchAllPictures,
  handleSelectDuplicates,
  pushAppRoute,
} = useAppNavigation({
  onClearSearch: () => handleClearSearch(),
  onNavigated: () => closeSidebarIfMobile(),
});

const {
  refreshSidebar,
  refreshSidebarDebounced,
  refreshSidebarPicturesDebounced,
} = useSidebarRefresh({ sidebarRef });

const { updateIsMobile, updateMaxColumns, closeSidebarIfMobile } =
  useViewportLayout({ mainAreaRef });

// The live-updates channel. App.vue owns its lifecycle - it connects on
// mount and disconnects on unmount - but the socket, its filter handshake and
// the realtime-sync wiring live in the composable.
const {
  connectUpdatesSocket,
  disconnectUpdatesSocket,
  loadPendingExternalImports,
  loadSortChangedExternal,
  onFlagSortChanged,
} = useUpdatesSocket({
  gridContainer,
  refreshSidebar: (options) => refreshSidebar(options),
  refreshSidebarDebounced: () => refreshSidebarDebounced(),
  refreshSidebarPicturesDebounced: (flash) =>
    refreshSidebarPicturesDebounced(flash),
  onCharactersChanged: () => {
    if (isStudioView.value) studioStore.refreshSoon();
  },
  // `?model=` scrolls the shelf to that row and selects it.
  openModel: (modelId) =>
    router.push({ name: "models", query: { model: String(modelId) } }),
});

const {
  handleImagesAssignedToCharacter,
  handleImagesMoved,
  handleFacesAssignedToCharacter,
  confirmExportZip,
  confirmExportFolder,
  handleClearSearch,
  handleResetToAll,
} = useAppEntityActions({
  gridContainer,
  refreshSidebar,
  onNavigated: () => closeSidebarIfMobile(),
  onTagFilterChanged: () => refreshSidebarDebounced(),
});

useSearchBarSync();

useGlobalKeydown({
  gridContainer,
  sidebarRef,
  shortcutsDialogOpen,
  openGuide: () =>
    isGuideView.value
      ? guideViewRef.value?.focusSearch?.()
      : router.push("/guide"),
});
useWindowFileImport({ sidebarRef });

const {
  handleViewProject,
  handleStackStatsUpdate,
  handleEmptyScrapheapFromSidebar,
  handleSuggestPicturesForCharacter,
  handleSuggestPicturesForSet,
} = useAppSettingsHandlers({
  gridContainer,
  pushAppRoute,
});

async function handleTelemetryDecision(patch) {
  const saved = await userPrefsStore.saveTelemetry(patch);
  if (saved) {
    telemetryConsentOpen.value = false;
    return;
  }
  noticeStore.error(
    "Couldn’t save your privacy choices. The dialog is still open so you can retry.",
    { key: "telemetry-consent-save" },
  );
}

const { fetchConfig } = useAppConfig({
  onThumbnailSizeChanged: () => updateMaxColumns(),
  onTelemetryConsentRequired: async ({ isUpgrade }) => {
    telemetryConsentIsUpgrade.value = isUpgrade;
    try {
      const identity = await getInstallId();
      telemetryInstallIsNew.value = identity?.is_new_install === true;
    } catch (e) {
      telemetryInstallIsNew.value = false;
      console.error("Failed to read install classification:", e);
    }
    nextTick(() => {
      telemetryConsentOpen.value = true;
    });
  },
});

// --- Non-reactive internals ---
let mainAreaResizeObserver = null;
// Unsubscribe handle for the desktop tray's "Settings" event (desktop only).
let stopOpenSettings = null;

// Observed when the element arrives, not in onMounted. `<v-app>` renders its
// content inside a Suspense boundary, so on a route whose view is an async
// component the main area's ref is assigned after this component's mounted hook
// has run; an observer created there was never created at all on those routes,
// and the column count then tracked the window instead of the main area for the
// life of the page.
watch(mainAreaRef, (mainArea) => {
  if (mainAreaResizeObserver) {
    mainAreaResizeObserver.disconnect();
    mainAreaResizeObserver = null;
  }
  if (!mainArea || typeof ResizeObserver === "undefined") return;
  mainAreaResizeObserver = new ResizeObserver(() => {
    updateMaxColumns();
    updateIsMobile();
  });
  mainAreaResizeObserver.observe(mainArea);
  if (gridWrapperRef.value) {
    mainAreaResizeObserver.observe(gridWrapperRef.value);
  }
});

// --- Computed ---
// Maps the current route to a sidebar folder key ('rf-{id}') so
// the sidebar can highlight the correct folder on deep-link or back-navigation.
// Parsed once, by useViewStore.

// The grid's cards for its selection, for the rail (#2161). The selection is
// the store's; the cards are the grid's, read afresh because rating and
// favouriting replace a card rather than change it.
const railPictures = computed(
  () =>
    gridContainer.value?.cardsByIds?.(selectionStore.selectedImageIds) ?? [],
);

const activeCategoryLabel = computed(() => {
  if (selectionStore.selectedFolderFilter) {
    const folder = selectionStore.selectedFolderFilter.label || "Folder";
    // A folder filter and the unassigned view together are ONE destination:
    // "About your library" opens its unsorted-pile finding on exactly that
    // pair. Naming only the folder would head a grid holding 900 of a
    // folder's 1,000 pictures with the folder's own name, which reads as the
    // whole of it.
    return selectionStore.selectedCharacter === UNASSIGNED_PICTURES_ID
      ? `Unassigned in ${folder}`
      : folder;
  }
  if (selectionStore.selectedSetIds.length > 1) {
    const modeLabel =
      { union: "Union", intersection: "Overlap", difference: "Difference" }[
        selectionStore.setMultiMode
      ] || "Multi";
    return `Sets – ${modeLabel} (${selectionStore.selectedSetIds.length})`;
  }
  if (selectionStore.selectedSet) {
    return selectionStore.lastSelectedSetLabel || "Picture Set";
  }
  if (selectionStore.selectedCharacterIds.length > 1) {
    const modeLabel =
      { union: "Union", intersection: "Overlap", difference: "Difference" }[
        selectionStore.characterMultiMode
      ] || "Multi";
    return `People – ${modeLabel} (${selectionStore.selectedCharacterIds.length})`;
  }
  if (selectionStore.selectedCharacter === ALL_PICTURES_ID)
    return "All Pictures";
  if (selectionStore.selectedCharacter === UNASSIGNED_PICTURES_ID)
    return "Unassigned Pictures";
  if (selectionStore.selectedCharacter === SCRAPHEAP_PICTURES_ID)
    return "Scrapheap";
  if (selectionStore.selectedCharacter) {
    return selectionStore.lastSelectedCharacterLabel || "Category";
  }
  return "All Pictures";
});

// Where Tags to review's back button and Esc go from the board: the view it was
// opened over, named as that view names itself.
const tagReviewBackLabel = computed(() => {
  if (isDuplicatesView.value) return "Duplicates";
  if (isMovesView.value) return "Moves";
  if (isInsightsView.value) return "About your library";
  if (isInboxView.value) return "Inbox";
  if (isWorkflowsView.value) return "Workflows";
  if (isModelsView.value) return "Models";
  if (isStudioView.value) return "Studio";
  if (isGuideView.value) return "Guide";
  return activeCategoryLabel.value;
});

// A library being imported for the first time is not in the registry listing
// and has no active row: it is not a library until the import finishes. Naming
// it here is what stops the shell showing a blank where a name belongs on the
// one occasion the machine has nothing else to show.
const activeLibraryName = computed(() => {
  if (isReadOnly.value) return "";
  const active = activeLibrary.value?.name;
  if (active) return active;
  return importingName.value ? `Importing ${importingName.value}` : "";
});

watch(
  activeLibraryName,
  (name) => {
    document.title = libraryDocumentTitle(name, isReadOnly.value);
  },
  { immediate: true },
);

function onRestoreConfirmed() {
  gridStore.wsUpdateKey = Date.now();
  gridStore.refreshGridVersion();
  refreshSidebar();
}

/**
 * A Run popup queued something. The backend follows the runs and the Tasks
 * tab shows them from its next poll, which is asked for now; the toast says
 * that is where they are followed.
 */
function onRunStarted({ prompts = [], pictureIds = [], error = "" } = {}) {
  tasksStore.nudge();
  // ComfyUI took some of the batch and refused the next: the ones it took are
  // followed as usual, and the rest must not vanish without a word. Ahead of
  // the Edit tab's return on purpose: that tab tells the runs that were
  // queued, and nothing but this says some were not.
  if (error) {
    noticeStore.error(
      `ComfyUI stopped taking runs after ${prompts.length}: ${error}`,
      { key: `comfyui-run-partial-${error}` },
    );
  }
  // From the lightbox's Edit tab: no picture ids, so the grid leaves the
  // lightbox on the original, and no "started" toast, because the tab tells
  // the run.
  if (runDialogStore.source?.fromEditTab) {
    runDialogStore.started(prompts, []);
    return;
  }
  runDialogStore.started(prompts, pictureIds);
  noticeStore.push({
    level: "success",
    text:
      prompts.length === 1
        ? "Started 1 run in ComfyUI."
        : `Started ${prompts.length} runs in ComfyUI.`,
    action: { label: "Show", handler: () => sidebarStore.showTasksTab() },
    // A confirmation, not an Undo: it expires rather than piling up, and an
    // identical repeat collapses into one card with a ×N count. "Show" is a
    // shortcut; the title bar's Tasks pill is reachable without it.
    timeout: DEFAULT_TIMEOUTS.success,
    key: `comfyui-run-started-${prompts.length}`,
  });
}

// How a run ended, heard on whatever view is up. A failure is raised here,
// once, as a notice; no view draws a banner for it. (The lightbox's Edit tab
// also keeps the line of its own last run.)
watch(
  () => wsStore.wsPluginProgress,
  (wrapped) => {
    if (String(wrapped?.payload?.plugin || "").toLowerCase() === "comfyui") {
      // The run has left the runs in flight: its row goes now, not at the
      // next poll.
      tasksStore.nudge();
    }
    // On the workflow that ran, whatever view is up: its card and the
    // Workflow tab keep saying so until it is dismissed or run again.
    const failure = runDialogStore.runEvent(wrapped?.payload);
    if (!failure) return;
    // Keyed by the message, not the run: a batch whose every prompt failed
    // the same way is one card with a count, not one card per prompt. A run
    // somebody stopped is news, not an error, so it does not stay up.
    noticeStore.push({
      level: failure.stopped ? "info" : "error",
      text: failure.message,
      key: `comfyui-failed-${failure.message}`,
    });
  },
);

// A run that ended well and still owes a word: every picture it made was one
// the library already has, so nothing arrived in the grid.
watch(
  () => wsStore.wsPluginProgress,
  (wrapped) => {
    const payload = wrapped?.payload;
    const notice = String(payload?.notice || "").trim();
    if (String(payload?.plugin || "").toLowerCase() !== "comfyui") return;
    if (payload.status !== "completed" || !notice) return;
    noticeStore.push({ level: "info", text: notice, key: `comfyui-notice-${notice}` });
  },
);

/**
 * Open the settings dialog. `tab` deep-links to a nav entry (e.g. "scrapheap"
 * from the scrapheap header's "change" link); omitted callers land on Appearance.
 * @param {string} [tab]
 */
function openSettingsDialog(tab = "") {
  sidebarRef.value?.openSettingsDialog?.(typeof tab === "string" ? tab : "");
}

// SideBar context-menu "Train LoRA": navigate to the set/character so the view
// scope matches, then open the Train a LoRA dialog on it.
async function handleTrainLora(scope) {
  if (!scope || scope.id == null) return;
  if (scope.type === "character") {
    await handleSelectCharacter({ id: scope.id, label: scope.name });
  } else if (scope.type === "set") {
    await handleSelectSet({ id: scope.id, label: scope.name });
  } else {
    return;
  }
  trainingStore.openForScope({
    type: scope.type,
    id: scope.id,
    name: scope.name,
  });
}

// SideBar context-menu "Faces and reference cluster…".
const faceClustersCharacter = ref(null);

// SideBar context-menu "Generate character sheets…", and the outfit,
// location and prop sheets drawn in the same dialog.
const sheetsCharacter = ref(null);
const sheetsKind = ref("character");

const sheetsOpen = ref(false);
const sheetsLocationDraft = ref(null);
const sheetsReturnFocus = ref(null);
// The Studio's "Generate new person": the dialog makes the person first.
const sheetsNewPerson = ref(false);
const sheetsProjectId = ref(null);

// The one location draw (LocationAnglesDialog): New location, from a video of
// one wide picture, and More angles of a location. Mounted here, not where it
// is opened, so a draw goes on when it closes and the Studio moves on; the
// store opens it and shows how far it has got. Its "Draw a 2×2 sheet
// instead" opens the sheet dialog.
const locationDraw = useLocationDrawStore();
// Opened from code, so focus goes back to what opened it by hand: Vuetify
// restores only to an activator (#overlays-drop-focus).
let newLocationTrigger = null;
watch(
  () => locationDraw.dialogOpen,
  (open) => {
    // Opened from a menu, the item that had focus is gone by now: body is no trigger.
    const active = document.activeElement;
    if (open && !newLocationTrigger && active && active !== document.body) {
      newLocationTrigger = active;
    }
    // However it closed, the trigger is spent: none is left stale for the next open.
    if (!open) newLocationTrigger = null;
  },
);

function closeNewLocation() {
  const location = locationDraw.dialogLocation;
  locationDraw.closeDialog();
  const trigger = newLocationTrigger;
  newLocationTrigger = null;
  nextTick(() => {
    // Focus never falls to body: back to what opened the dialog, else to the
    // Studio's row for the location it drew for, else (a new location has no
    // row yet) to the Locations row its draw shows under.
    const row =
      (location &&
        document.querySelector(`[data-testid="studio-item-location-${location.id}"]`)) ||
      document.querySelector(
        '[data-testid="studio-row-locations"], [data-testid="studio-all-locations"]',
      );
    (trigger?.isConnected ? trigger : row)?.focus?.();
  });
}

function newLocationToSheet(locationDraft) {
  const trigger = newLocationTrigger;
  newLocationTrigger = null;
  locationDraw.closeDialog();
  openSheets({ kind: "location", sheet: true, locationDraft, returnFocusTo: trigger });
}

function onLocationDrawn(n, set, ids) {
  if (set) onSheetsCut({ kind: "location", pictureIds: ids, set });
  else studioStore.refresh();
}

function openSheets({
  kind = "character",
  character = null,
  returnFocusTo = null,
  sheet = false,
  locationDraft = null,
  newPerson = false,
  projectId = null,
}) {
  if (kind === "location" && !sheet) {
    newLocationTrigger = returnFocusTo ?? character?.returnFocusTo ?? document.activeElement;
    locationDraw.openFor(null);
    return;
  }
  sheetsKind.value = kind;
  sheetsLocationDraft.value = locationDraft;
  sheetsCharacter.value = character;
  sheetsNewPerson.value = newPerson;
  sheetsProjectId.value = projectId;
  sheetsReturnFocus.value = returnFocusTo ?? character?.returnFocusTo ?? null;
  sheetsOpen.value = true;
}

/** The wizard made or deleted a person: Media's sidebar and the Studio. */
function onSheetsPeopleChanged() {
  sidebarRef.value?.refreshSidebar();
  if (isStudioView.value) studioStore.refresh();
}

function closeSheets() {
  sheetsOpen.value = false;
  sheetsLocationDraft.value = null;
  sheetsCharacter.value = null;
}

function onSheetsCut({ kind, character, pictureIds, set }) {
  const n = pictureIds.length;
  if (kind && kind !== "character") {
    if (!set) return;
    if (isStudioView.value) {
      // Already where it is listed: the Studio reads it again.
      studioStore.refresh();
      noticeStore.push({
        level: "success",
        text: `Made ${set.name} from ${n} ${n === 1 ? "picture" : "pictures"}.`,
        key: `item-sheets-cut-${set.id}`,
      });
      return;
    }
    noticeStore.push({
      level: "success",
      text: `Made ${set.name}: ${n} ${n === 1 ? "picture" : "pictures"} in a new set.`,
      action: {
        label: "Show them",
        handler: () => handleSelectSet({ id: set.id, label: set.name }),
      },
      key: `item-sheets-cut-${set.id}`,
    });
    return;
  }
  // The person's Studio card shows the new panels.
  if (isStudioView.value) studioStore.refresh();
  noticeStore.push({
    level: "success",
    text: `Added ${n} ${n === 1 ? "picture" : "pictures"} to ${character.name}.`,
    action: {
      label: "Show them",
      handler: () =>
        handleSelectCharacter({ id: character.id, label: character.name }),
    },
    key: `character-sheets-cut-${character.id}`,
  });
}

/**
 * SideBar context-menu "Create a training set…": makes the set at once, under
 * the character and marked as being built, and opens it. Its screen
 * (TrainingSetBuild) is what the dialog of that name was.
 */
async function handleCreateTrainingSet(character) {
  if (!character || character.id == null) return;
  const name = freeTrainingSetName(character.name, entityLists.pictureSets);
  let set;
  try {
    ({ picture_set: set } = await createPictureSet({
      name,
      parent_character_id: character.id,
      ...(character.project_ids?.length
        ? { project_ids: character.project_ids }
        : {}),
      building: { v: 1, stage: "pick" },
    }));
  } catch (e) {
    console.error("Couldn't start a training set", character.id, e);
    noticeStore.error(
      `Couldn't start a training set for ${character.name}. ${errorDetail(e) || "Please try again."}`,
      { key: "training-set-start" },
    );
    return;
  }
  await entityLists.invalidate(["sets"]);
  await handleSelectSet({ id: set.id, label: set.name });
}

// The set selected in the sidebar when it is a training set still being
// built, with the person it is under: the centre column is its build screen
// instead of its grid.
const buildingSet = computed(() =>
  selectionStore.selectedSetIds.length > 1
    ? null
    : buildingSetOf(
        entityLists.pictureSets,
        entityLists.characters,
        selectionStore.selectedSet,
      ),
);

function onTrainingSetFinished(set) {
  // The refresh rereads the sets list: invalidating it here as well would read
  // it twice.
  refreshSidebar();
  noticeStore.push({
    level: "success",
    text: `Created ${set.name} · ${set.members} ${set.members === 1 ? "member" : "members"}.`,
    action: {
      label: "Train a LoRA on it",
      handler: () => handleTrainLora({ type: "set", id: set.id, name: set.name }),
    },
    key: `training-set-created-${set.id}`,
  });
}

async function onTrainingSetCancelled({ characterId }) {
  await entityLists.invalidate(["sets"]);
  const person = entityLists.characters.find((c) => c.id === characterId);
  await handleSelectCharacter({ id: characterId, label: person?.name });
}

/** The empty library's "Use existing folder…" / "Import them…".
 *
 * The sidebar picks the route: the local_import wizard over the library's own
 * folder when it already holds pictures (the way back in once the offer was
 * dismissed), else a folder read in place. Not the add-folder type chooser:
 * its other option copies files in, and the button promises the opposite.
 */
function openAddReferenceFolder() {
  sidebarRef.value?.chooseLibraryFolder?.();
}

/** The library is empty: let the sidebar ask whether its folder is. */
function offerLoosePictures() {
  return sidebarRef.value?.offerLoosePictures?.();
}

// ── The Guide's welcome (#2825) ─────────────────────────────────────────────
// Decided once the owner's config and the library's first count are in, and
// only once nothing else is asking for the screen: the library mapping
// wizard and the telemetry question come first. The question waits on its
// answer, not only on its dialog, which opens a request after the config.
const libraryEmpty = ref(null);
watch(
  [
    () => guide.configLoaded,
    libraryEmpty,
    librarySettled,
    () => userPrefsStore.telemetryConsentPrompted,
    telemetryConsentOpen,
    () => mappingStore.wizardOpen,
  ],
  ([loaded, empty, settled, answered, consentOpen, mapping]) => {
    if (!loaded || empty === null || !settled) return;
    if (!answered || consentOpen || mapping) return;
    guide.evaluateWelcome({ libraryEmpty: empty });
  },
);

/** The first count is in; an empty library gets its import offer first. */
async function onLibraryLoaded({ empty, pictures }) {
  libraryEmpty.value = pictures === 0;
  // The sidebar's pending-mapping auto-open watches the libraries listing, so
  // `mappingStore.wizardOpen` only answers honestly once that listing is in
  // and the watcher it feeds has flushed. Settling before either is what let
  // the telemetry question open under a wizard that was on its way up.
  // Owner-only, like the mount-time read: a share session would 403, and it
  // has no wizard to wait for either.
  if (!isReadOnly.value && !librariesStore.hasLoadedSuccessfully) {
    await librariesStore.refresh();
  }
  if (empty) await offerLoosePictures();
  await nextTick();
  librarySettled.value = true;
}

// ── Notice surface placement (notice-surface.md §2.2) ───────────────────────
// App.vue owns `--floating-bottom-h`: the height of the tallest bottom-anchored
// floating element currently visible inside the notice column's footprint, plus
// its gap. The elements themselves register through `useBottomAnchor` (the
// SelectionBar pill, and the grid breadcrumb below 600px), each reporting a
// MEASURED height from a ResizeObserver - the pill wraps and grows on coarse
// pointers, so a constant would let a notice overlap it.
const appViewportEl = ref(null);
const { inset: floatingBottomInset } = useFloatingBottomInset();

watch(
  [floatingBottomInset, appViewportEl],
  ([inset, el]) => {
    if (!el) return;
    el.style.setProperty("--floating-bottom-h", toPx(inset));
  },
  { immediate: true },
);

// The lightbox is a dark surface; the notice host takes its `--on-dark`
// modifier there so a white card does not read as foreign chrome (§2.5).
const lightboxOpen = ref(false);
const noticeOnDark = computed(() => lightboxOpen.value);
// The detached Lightbox (#3331). In its own window the grid's sidebar is not
// drawn: the Lightbox covers the rest. In the main window the rail is told
// which picture is out there, so it does not show that picture twice.
const lightboxWindow = useLightboxWindowStore();
function attachLightbox() {
  if (lightboxWindow.isLightboxWindow) gridContainer.value?.attachLightboxToMain();
  else lightboxWindow.attach();
}

// ── The grid's closed stats rail (visual-language "Closed inspector") ─────
//
// The stats rail inspects the grid's selection (#2161), so it takes the
// Workflows and Models nudge: a NEW selection shows the edge tab and flashes
// the rail toggle's glyph, both only while the rail is closed. Not while the
// lightbox is up: stepping through it is not choosing, and it covers the tab.
// "New" means it holds a picture the last one did not: a delete or a
// deselect that only shrinks the selection is not news.
const isGridView = computed(
  () =>
    !reviewSessionsStore.overlayOpen &&
    !isDuplicatesView.value &&
    !isModelsView.value &&
    !isInsightsView.value &&
    !isMovesView.value &&
    !isWorkflowsView.value &&
    !isStudioView.value &&
    !isGuideView.value &&
    !buildingSet.value,
);
watch(
  () => selectionStore.selectedImageIds,
  (ids, previous) => {
    if (!isGridView.value || lightboxOpen.value) return;
    const before = new Set((previous ?? []).map(String));
    if (ids.some((id) => !before.has(String(id)))) {
      sidebarStore.inspectorNudge += 1;
    }
  },
);

// ── The auto-hide sidebar and the keyboard ────────────────────────────────

/** The handle or the toolbar's menu button, whichever this view shows. */
const SIDEBAR_OPENERS = ".sidebar-hover-trigger, .tb-mobile-nav";

// Opening it from the keyboard moves focus into it, and closing it gives focus
// back. Only a focus the keyboard put there: after a mouse click the browser
// lets go of it, so the next key belongs to the grid.
watch(
  () => sidebarStore.sidebarVisible,
  async (visible) => {
    const from = document.activeElement;
    const inPlay = visible
      ? from?.matches(SIDEBAR_OPENERS)
      : sidebarShellRef.value?.contains(from);
    if (!inPlay || !from.matches(":focus-visible")) return;
    await nextTick();
    const target = visible
      ? sidebarShellRef.value
      : document.querySelector(SIDEBAR_OPENERS);
    target?.focus({ preventScroll: true });
  },
);

function onSidebarHandleEnter(event) {
  // A tap also reports an enter, just before its click. Opening on it would put
  // the scrim under the finger, and that click would close the sidebar again.
  if (event.pointerType !== "touch") sidebarStore.revealSidebar();
}

function onSidebarMouseLeave() {
  // Not while a name or a search is being typed in it: the sidebar would take
  // the field along, and the rest of the word would run as grid shortcuts.
  const active = document.activeElement;
  if (isEditableElement(active) && sidebarShellRef.value?.contains(active)) {
    return;
  }
  if (sidebarStore.sidebarOverlay) sidebarStore.hideAutoSidebar();
}

/** What the closed rail would describe: the rail's own head, or `N pictures`. */
const statsEdgeTabLabel = computed(() => {
  const count = selectionStore.selectedImageIds.length;
  if (count > 1) return `${count.toLocaleString()} pictures`;
  if (count === 0) return "";
  return statsSidebarRef.value?.head?.title || "1 picture";
});

// The same act as the toolbar toggle, so it persists. The tab unmounts as the
// rail opens, so focus goes into the rail (its active tab, or Clear when a
// selection hides the tabs) rather than dropping to `body`.
function openStatsFromTab() {
  sidebarStore.toggleStats();
  nextTick(() =>
    document
      .querySelector(
        ".stats-sidebar .inspector-tab--active, .stats-sidebar .rail-clear",
      )
      ?.focus(),
  );
}

function openImportDialog() {
  photosDialogOpen.value = true;
}

async function handleLocalImport({ files, projectId } = {}) {
  photosDialogOpen.value = false;
  await nextTick();
  // `undefined` means "the caller did not say", and the answer is the project
  // being looked at - which is what both drop paths pass
  // (useWindowFileImport.js, useGridDragDrop.js) and what PhotosImportDialog is
  // handed as its default. Defaulted here rather than at each caller so a
  // caller that omits it cannot silently land pictures outside the project the
  // person is standing in. `null` still means "deliberately no project".
  const target =
    projectId === undefined
      ? (sidebarRef.value?.currentProjectId ?? null)
      : projectId;
  sidebarRef.value?.startLocalImport?.(files, target);
}

// undo affordance itself.
// Route -> stores: install the app's single route watcher (immediately on
// mount for deep-linking, then on every navigation). The parsing and the
// writes live in useViewStore; the route PUSHING lives in useAppNavigation.
useViewStore().startRouteSync(route, { watch });

// A navigation retires the live undo receipt (owner decision, 2026-07-29): the
// pill narrates something that happened on the view being left, and a receipt
// carried into the next view reads as a fresh event there. Ctrl+Z keeps working
// regardless - the receipt is narration, not the undo affordance itself. A red
// one stays (#3858): it waits for an answer, wherever the reader goes.
// Stepping through the open lightbox is not a navigation: it only moves
// `?overlay=` to the picture on screen, and the lightbox's receipt narrates an
// operation, not a picture, so it stays for its dwell.
watch(
  () => route.fullPath,
  (next, prev) => {
    if (prev === undefined || next === prev) return;
    if (isLightboxStep(prev, next)) return;
    operationStore.leaveView();
  },
);

// Stateless sidebar tabs: switching the Global ↔ Project mode (or the
// project picker) must not navigate or change the grid - the route is the
// single source of truth. These handlers therefore only mirror the value
// into the store (used for sidebar scoping); they never push a route.
// Grid navigation happens via explicit entry clicks (handleViewProject,
// handleSelectCharacter, handleSelectSet, handleSelectFolder).
function resolveThemeName(mode) {
  return mode === "dark" ? "pixlStashDark" : "pixlStashLight";
}

watch(
  () => userPrefsStore.themeMode,
  (value) => {
    const name = resolveThemeName(value);
    theme.global.name.value = name;
    // The state tokens (`--hover-wash`, `--active-*`, `--selected-ink`, ...) are
    // declared per theme on the `.v-theme--*` class, which Vuetify only puts on
    // `v-app` and its own overlays. A hand-rolled `<Teleport to="body">` popup
    // sits outside both and would resolve every one of them to nothing, so the
    // root carries the theme class as well.
    const root = document.documentElement.classList;
    root.remove("v-theme--pixlStashDark", "v-theme--pixlStashLight");
    root.add(`v-theme--${name}`);
    // Remember it for the next launch's first paint, which happens long before
    // the config that decided this one can be asked for.
    rememberTheme(value === "dark" ? "dark" : "light");
  },
  { immediate: true },
);

// Deep-link from the train panel's "Set up ai-toolkit first" link: open the
// settings dialog on its Training entry.
watch(
  () => trainingStore.settingsTabRequest,
  (val) => {
    if (val) openSettingsDialog("training");
  },
);

// --- Lifecycle ---
onMounted(async () => {
  markStart("pixlstash:app-mounted-to-interactive");
  // A full restore that failed after its socket closed reloaded this tab.
  const restoreFailure = takeFullRestoreFailure();
  if (restoreFailure) {
    noticeStore.error(`Restore failed: ${restoreFailure}`, {
      key: "full-restore-failure",
    });
  }
  // Start the app-wide tasks poll so the title bar's Tasks pill is live
  // everywhere, not only while its list is open. The store self-throttles when idle and pauses on a hidden tab.
  tasksStore.startPolling();
  fetch("/version")
    .then((r) => r.json())
    .then((data) => {
      if (typeof data?.install_type === "string") {
        installType.value = data.install_type;
      }
      if (typeof data?.version === "string") {
        appVersion.value = data.version;
      }
      if (typeof data?.docker_variant === "string") {
        dockerVariant.value = data.docker_variant;
      }
    })
    .catch(() => {});
  // fetchConfig() (GET /users/me/config) and librariesStore.refresh() (GET
  // /libraries) are independent reads with no shared state - each already
  // handles its own errors internally. Awaiting them one after another used
  // to serialize two network round trips in front of refreshSidebar() and
  // connectUpdatesSocket() below for no reason; fire them and move on so the
  // sidebar/grid/WebSocket start immediately instead of queuing behind them.
  fetchConfig();
  // Snapshots are owner-only (full unscoped access); READ / share sessions
  // would 403 on every fetch otherwise.
  if (!isReadOnly.value) {
    librariesStore.refresh();
    snapshotsStore.fetchSnapshots();
    // Seed the undo stack so the toolbar control is correctly enabled on the
    // first frame. This read establishes the "already seen" watermark, so the
    // history it returns cannot pop a receipt for something that happened
    // before the tab existed.
    operationStore.refresh({ narrate: false });
  }
  // Select the scoped resource when a share token is active. This normalises
  // what is SELECTED only; what the grid is scoped BY is
  // `useViewStore.scopeProjectToSession`, which runs on every route tick rather
  // than once here (issue #717 - a share link carries whatever pathname the
  // owner minted it from, and a mount-time write loses to the next navigation).
  // The project branch below therefore agrees with that store rather than
  // competing with it, and still covers the routes it parses no view from.
  const ctx = sessionContext.value;
  if (ctx && ctx.scope !== "ALL") {
    if (ctx.resource_type === "picture_set") {
      selectionStore.selectedSet = ctx.resource_id;
      selectionStore.selectedCharacter = ALL_PICTURES_ID;
    } else if (ctx.resource_type === "character") {
      selectionStore.selectedCharacter = ctx.resource_id;
      selectionStore.selectedSet = null;
    } else if (ctx.resource_type === "project") {
      projectStore.selectedProjectId = ctx.resource_id;
      projectStore.projectViewMode = "project";
      selectionStore.selectedSet = null;
      selectionStore.selectedCharacter = ALL_PICTURES_ID;
    }
  }
  updateIsMobile();
  window.addEventListener("resize", updateIsMobile);
  // Desktop tray → "Settings" opens the Settings dialog directly.
  if (window.pixlstashDesktop?.onOpenSettings) {
    stopOpenSettings = window.pixlstashDesktop.onOpenSettings(() =>
      openSettingsDialog(),
    );
  }
  refreshSidebar();
  updateMaxColumns();
  connectUpdatesSocket();
  // Everything above that the app shell needs to be usable (sidebar refresh,
  // WebSocket connect, layout measurement) has now been kicked off; the
  // remaining config/library/undo-history fetches finish in the background
  // and update reactively when they land.
  markEnd("pixlstash:app-mounted-to-interactive");
});

onBeforeUnmount(() => {
  disconnectUpdatesSocket();
  tasksStore.stopPolling();
  if (stopOpenSettings) stopOpenSettings();
  window.removeEventListener("resize", updateIsMobile);
  if (mainAreaResizeObserver) {
    mainAreaResizeObserver.disconnect();
    mainAreaResizeObserver = null;
  }
});

defineExpose({
  get sidebarVisible() {
    return sidebarStore.sidebarVisible;
  },
  get sidebarDocked() {
    return sidebarStore.sidebarDocked;
  },
  get mediaTypeFilter() {
    return filterStore.mediaTypeFilter;
  },
});
</script>
<template>
  <v-app :inert="librarySwitchOverlayOpen">
    <div ref="appViewportEl" class="app-viewport">
      <TitleBar
        :install-type="installType"
        :check-for-updates="userPrefsStore.checkForUpdates"
        :active-library-name="activeLibraryName"
        :lightbox-open="lightboxOpen"
        @open-settings="openSettingsDialog"
        @detach-lightbox="gridContainer?.detachLightbox()"
        @attach-lightbox="attachLightbox"
      />
      <div
        class="file-manager"
        :class="{ 'file-manager--lightbox-window': lightboxWindow.isLightboxWindow }"
        :inert="librarySwitchOverlayOpen"
        :aria-hidden="librarySwitchOverlayOpen ? 'true' : undefined"
      >
        <!-- Auto-hide (unpinned) or a narrow window: a handle at the left edge
             reveals the sidebar on hover, tap or Enter. A narrow window's
             picture grid has the toolbar's menu button instead. -->
        <button
          v-if="
            sidebarStore.sidebarOverlay &&
            !sidebarStore.sidebarVisible &&
            !(sidebarStore.sidebarForcedHidden && isGridView)
          "
          type="button"
          class="sidebar-hover-trigger"
          aria-label="Show sidebar"
          aria-expanded="false"
          @pointerenter="onSidebarHandleEnter"
          @click="sidebarStore.revealSidebar()"
        >
          <Tooltip text="Show sidebar" activator="parent" location="end" />
          <span class="sidebar-hover-trigger-tab">
            <v-icon size="18">mdi-chevron-right</v-icon>
          </span>
        </button>
        <!-- Click-outside scrim for the auto-hide sidebar. Purely a dimming
             surface and a tap target, so it is hidden from assistive tech; the
             keyboard/AT equivalent of clicking it is Escape (handleGlobalKeydown).
             BEFORE the shell on purpose: both sit on --z-floating, and the
             later sibling paints on top, so this order keeps the panel over
             the scrim that dismisses it. -->
        <Transition name="backdrop-fade">
          <div
            v-if="sidebarStore.sidebarVisible && sidebarStore.sidebarOverlay"
            class="sidebar-backdrop"
            aria-hidden="true"
            @click="sidebarStore.hideAutoSidebar()"
          ></div>
        </Transition>
        <!-- Closed, the overlay stays mounted off screen, so it is inert: Tab
             must not walk through controls nobody can see. -->
        <div
          ref="sidebarShellRef"
          class="sidebar-shell"
          :class="{
            open: sidebarStore.sidebarVisible,
            'sidebar-overlay': sidebarStore.sidebarOverlay,
          }"
          :inert="!sidebarStore.sidebarVisible"
          tabindex="-1"
          @mouseleave="onSidebarMouseLeave"
        >
          <!-- The Workflows (#2165) and Models (#2168) workspaces bring their
               own sidebars. The library's SideBar stays mounted but not drawn:
               its refs (settings, import, folder picks) and drop targets are
               the app's, and a switch back to Media neither refetches nor
               loses its scroll. A wrapper, since SideBar has several roots and
               v-show on it would not reach them. -->
          <WorkflowsSidebar
            v-if="isWorkflowsView"
            @open-settings="openSettingsDialog"
          />
          <GuideSidebar v-else-if="isGuideView" />
          <ModelsSideBar v-else-if="isModelsView" />
          <StudioSidebar
            v-else-if="isStudioView"
            @item-sheets="openSheets($event)"
            @new-person="(project, done) => sidebarRef?.createCharacter(project, done)"
          />
          <div
            v-show="!isWorkflowsView && !isModelsView && !isStudioView && !isGuideView"
            style="display: contents"
          >
          <SideBar
            ref="sidebarRef"
            :installType="installType"
            :dockerVariant="dockerVariant"
            @empty-scrapheap="handleEmptyScrapheapFromSidebar"
            @suggest-pictures-for-character="handleSuggestPicturesForCharacter"
            @suggest-pictures-for-set="handleSuggestPicturesForSet"
            @view-project="handleViewProject"
            @select-character="handleSelectCharacter"
            @select-insights="handleSelectInsights"
            @select-moves="handleSelectMoves"
            @select-inbox="handleSelectInbox()"
            @select-duplicates="handleSelectDuplicates"
            @select-set="handleSelectSet"
            @select-folder="handleSelectFolder"
            @open-import="openImportDialog"
            @open-tag-review="reviewSessionsStore.overlayOpen = true"
            @train-lora="handleTrainLora"
            @create-training-set="handleCreateTrainingSet"
            @character-sheets="openSheets({ character: $event })"
            @item-sheets="openSheets($event)"
            @face-clusters="faceClustersCharacter = $event"
            @images-assigned-to-character="handleImagesAssignedToCharacter"
            @images-moved="handleImagesMoved"
            @faces-assigned-to-character="handleFacesAssignedToCharacter"
            @update:set-error="error = $event"
            @update:set-loading="loading = $event"
          />
          </div>
        </div>

        <TelemetryConsentDialog
          :open="telemetryConsentVisible"
          :is-upgrade="telemetryConsentIsUpgrade"
          :update-checks-enabled="userPrefsStore.checkForUpdates === true"
          :version="appVersion"
          :install-type="installType"
          :is-new-install="telemetryInstallIsNew"
          @decide="handleTelemetryDecision"
        />
        <PhotosImportDialog
          v-model:open="photosDialogOpen"
          :default-project-id="sidebarRef?.currentProjectId ?? null"
          @local-import="handleLocalImport"
          @project-created="refreshSidebar"
        />
        <RestoreConfirmDialog
          v-model:open="snapshotsStore.restoreDialogOpen"
          :snapshot-id="snapshotsStore.restoreDialogSnapshotId"
          :resources="snapshotsStore.restoreDialogResources"
          @confirmed="onRestoreConfirmed"
        />
        <!-- The centre column and the right rail: everything a picture opened
             in the lightbox may cover (#2163). The title bar and the left
             sidebar stay outside it, so opening a picture moves neither. -->
        <div class="workspace-body">
        <main :class="['main-area']" ref="mainAreaRef">
          <div
            :class="[
              'main-content',
              selectionStore.selectedCharacter ? 'accent-border' : '',
            ]"
          >
            <div
              ref="gridWrapperRef"
              style="
                flex: 1;
                min-width: 0;
                position: relative;
                overflow: hidden;
              "
            >
              <!-- Tags to review is a destination like Duplicates: it replaces
                   the grid (or whichever view it was opened from, which it
                   names on its back button) and the grid remounts when it
                   closes. It rides on `?review=` over the current route
                   (useReviewRoute.js), so it is checked first. -->
              <ReviewSessionsOverlay
                v-if="reviewSessionsStore.overlayOpen"
                :back-label="tagReviewBackLabel"
                :inert="librarySwitchOverlayOpen"
                @close="reviewSessionsStore.overlayOpen = false"
              />
              <!-- Duplicates is a destination, not a filter, so it replaces
                   the grid rather than floating over it. The grid stays
                   unmounted while the queue is open, which is also what keeps
                   its fetches and its WebSocket reconciliation quiet. -->
              <DuplicateQueue v-else-if="isDuplicatesView" />
              <!-- The model shelf lists files on this machine rather than
                   pictures in the library, so like Duplicates it replaces the
                   grid instead of floating over it, and the grid stays
                   unmounted while it is open. -->
              <ModelShelf
                v-else-if="isModelsView"
                @open-settings="openSettingsDialog"
              />
              <!-- "About your library" reads the library rather than showing
                   it, so like the two above it replaces the grid instead of
                   floating over it. `act` carries one finding's action: the
                   settings pane is a dialog rather than a route, so that one
                   kind lands here; every other kind is a navigation and
                   belongs to useAppNavigation. -->
              <LibraryInsights
                v-else-if="isInsightsView"
                @act="
                  (action) =>
                    action.kind === 'settings'
                      ? openSettingsDialog(action.tab)
                      : handleInsightAction(action)
                "
              />
              <!-- Moves is a destination for the same reason Insights is: it
                   reports on the queue rather than showing the library, so it
                   replaces the grid instead of floating over it. -->
              <MovesReview v-else-if="isMovesView" />
              <!-- The Workflows grid lists graphs the hub knows about rather
                   than pictures in this library, so like the shelf it replaces
                   the grid instead of floating over it, and the grid stays
                   unmounted while it is open. -->
              <WorkflowsView
                v-else-if="isWorkflowsView"
                @open-settings="openSettingsDialog"
              />
              <GuideView
                v-else-if="isGuideView"
                ref="guideViewRef"
              />
              <StudioView
                v-else-if="isStudioView"
                @item-sheets="openSheets($event)"
                @new-person="(project, done) => sidebarRef?.createCharacter(project, done)"
              />
              <!-- A training set still being built shows its build, not its
                   grid; created, it is an ordinary set and the grid returns. -->
              <TrainingSetBuild
                v-else-if="buildingSet"
                :key="buildingSet.set.id"
                :set="buildingSet.set"
                :character="buildingSet.character"
                @changed="entityLists.invalidate(['sets'])"
                @finished="onTrainingSetFinished"
                @cancelled="onTrainingSetCancelled"
              />
              <ImageGrid
                v-else
                ref="gridContainer"
                :activeCategoryLabel="activeCategoryLabel"
                @search-all="handleSearchAllPictures"
                @refresh-sidebar="refreshSidebar"
                @reset-to-all="handleResetToAll"
                @update:stack-stats="handleStackStatsUpdate"
                @clear-multi-selection="
                  () => {
                    selectionStore.selectedCharacterIds.length > 1
                      ? ((selectionStore.selectedCharacter = ALL_PICTURES_ID),
                        (selectionStore.selectedCharacterIds = []))
                      : ((selectionStore.selectedSet = null),
                        (selectionStore.selectedSetIds = []));
                  }
                "
                @import-started="wsStore.isUploadInProgress = true"
                @import-ended="wsStore.isUploadInProgress = false"
                @load-pending-imports="loadPendingExternalImports"
                @load-sort-changed="loadSortChangedExternal"
                @flag-sort-changed="onFlagSortChanged"
                @update:visible-range-label="
                  gridStore.visibleRangeLabel = $event
                "
                @update:match-count="gridStore.matchCount = $event"
                @update:lightbox-open="lightboxOpen = $event"
                @open-duplicates="handleSelectDuplicates({})"
                @face-clusters="faceClustersCharacter = $event"
                @open-set="handleSelectSet({ id: $event.id, label: $event.name })"
                @open-settings="openSettingsDialog"
                @open-import="openImportDialog"
                @local-import="handleLocalImport"
                @choose-folder="openAddReferenceFolder"
                @library-empty="offerLoosePictures"
                @library-loaded="onLibraryLoaded"
                @confirm-export-zip="confirmExportZip"
                @confirm-export-folder="confirmExportFolder"
              />
              <InspectorEdgeTab
                v-if="isGridView && !sidebarStore.statsOpen && !lightboxOpen"
                :label="statsEdgeTabLabel"
                :nudge="sidebarStore.inspectorNudge"
                :name="
                  statsEdgeTabLabel
                    ? `Show inspector: ${statsEdgeTabLabel}`
                    : 'Show inspector'
                "
                @open="openStatsFromTab"
              />
            </div>
          </div>
        </main>
        <!-- Peer of the left sidebar, NOT nested in the grid column: both rails
             then span the full height of `.file-manager` and nothing stacked in
             the main area can push one rail down without the other. -->
        <!-- One rail, four uses (implementation plan §F2). On the workflow
             library it carries the selected workflow; everywhere else it is the
             statistics panel it has always been. -->
        <!-- Nothing contends for this rail any more. The shelf's own inspector
             went with the shelf in F1b, and the run panel that used to outrank
             both became a popup in F5, so `/workflows` is the one branch left
             ahead of the stats panel. -->
        <!-- The Workflows view's Templates tab (#2000) has its own: a template
             is not a workflow yet, so nothing of the Workflow tab applies. -->
        <!-- Everywhere else the stats panel also inspects the grid's
             selection (#2161). It rates, favourites and tags through the
             grid's own paths, so the rail and the tile cannot disagree. -->
        <!-- Tags to review owns the centre column and has no pictures for the
             stats rail to inspect, so on any route it rides over the rail is
             its Reviews inspector (open reviews, archived receipts, stickers)
             instead. -->
        <ReviewsInspector v-if="reviewSessionsStore.overlayOpen" />
        <!-- The Studio draws its inspector inside its own lightboxes. -->
        <template v-else-if="isStudioView || isGuideView"></template>
        <template v-else>
        <!-- An operation's page has its own too: what its menu lists. -->
        <TemplateInspector
          v-if="isWorkflowsView && workflowTemplatesStore.shown"
        />
        <OperationInspector
          v-else-if="isWorkflowsView && workflowOperationsStore.shown"
        />
        <WorkflowTab v-else-if="isWorkflowsView" />
        <ModelsRail v-else-if="isModelsView" />
        <StatsSidebar v-else
          v-show="!buildingSet"
          ref="statsSidebarRef"
          :view-name="activeCategoryLabel"
          :pictures="railPictures"
          :covered="lightboxOpen"
          :detached-picture-id="
            lightboxWindow.detached && lightboxWindow.live
              ? lightboxWindow.shownId
              : null
          "
          :score-of="(card) => gridContainer?.scoreOf(card) ?? card.score ?? 0"
          @set-score="(card, n) => gridContainer?.setScore(card, n)"
          @toggle-favourite="(ids) => gridContainer?.toggleFavourite(ids)"
          @update-description="
            (id, text) => gridContainer?.updateDescriptionForImage(id, text)
          "
          @lightbox-change="(change) => gridContainer?.handleLightboxChange(change)"
        />
        </template>
        <!-- Lightbox teleports here: it lies over the centre column and
             the rail, and draws its own inspector where the rail is. -->
        <div :id="LIGHTBOX_HOST_ID" class="lightbox-host"></div>
        </div>
      </div>
      <RunDialog
        v-if="runDialogStore.source"
        :key="runDialogStore.runOpened"
        :source="runDialogStore.source"
        :context="runDialogStore.context"
        @close="runDialogStore.close()"
        @run="onRunStarted"
        @open-settings="openSettingsDialog"
      />
      <MakeMoreDialog
        v-if="runDialogStore.makeMore"
        open
        :source="runDialogStore.makeMore"
        :context="runDialogStore.context"
        @close="runDialogStore.close()"
        @run="onRunStarted"
        @open-settings="openSettingsDialog"
      />
      <UpscaleDialog v-if="upscaleStore.pictureIds" />
      <!-- The notice surface. LAST child of `.app-viewport` on purpose
           (notice-surface.md §8): its buttons then come last in DOM order, so a
           keyboard user reaches them after the page content, not before it. It
           is global - it renders over the lightbox, the review overlay and
           Settings - so it must not be nested inside the grid column. -->
      <NoticeHost :on-dark="noticeOnDark" />
    </div>
    <button
      v-show="
        userPrefsStore.showKeyboardHint && !reviewSessionsStore.overlayOpen
      "
      class="shortcuts-fab"
      :class="{
        'shortcuts-fab--above-bar': multiSelectBarShown,
        'shortcuts-fab--above-foot': !!buildingSet,
        'shortcuts-fab--stats-open': lightboxOpen
          ? sidebarStore.lightboxRailOpen
          : isWorkflowsView
            ? sidebarStore.workflowInspectorOpen
            : isModelsView
              ? sidebarStore.modelsRailOpen
              : sidebarStore.statsOpen,
      }"
      type="button"
      :disabled="librarySwitchOverlayOpen"
      @click="shortcutsDialogOpen = true"
    >
      <Tooltip text="Keyboard shortcuts (?)" activator="parent" />
      <v-icon size="18">mdi-keyboard</v-icon><span>?</span>
    </button>
    <ShortcutsDialog v-model="shortcutsDialogOpen" />
    <ConfirmDialog />
    <ModelDropFolderDialog />
    <TrainLoraDialog />
    <VastSettingsDialog />
    <LocationAnglesDialog
      :open="locationDraw.dialogOpen"
      :location="locationDraw.dialogLocation"
      @close="closeNewLocation"
      @sheet="newLocationToSheet"
      @done="onLocationDrawn"
    />
    <CharacterSheetsDialog
      :open="sheetsOpen"
      :kind="sheetsKind"
      :location-draft="sheetsLocationDraft"
      :character="sheetsCharacter"
      :new-person="sheetsNewPerson"
      :project-id="sheetsProjectId"
      :return-focus-to="sheetsReturnFocus"
      @close="closeSheets"
      @done="onSheetsCut"
      @people-changed="onSheetsPeopleChanged"
    />
    <FaceClustersDialog
      :open="!!faceClustersCharacter"
      :character="faceClustersCharacter"
      :return-focus-to="faceClustersCharacter?.returnFocusTo ?? null"
      :seeds="faceClustersCharacter?.seeds ?? null"
      @close="faceClustersCharacter = null"
    />
    <LibrarySwitchOverlay />
    <GuideWelcome />
    <GuideWizard v-if="guide.wizard" :open-settings="openSettingsDialog" />
  </v-app>
</template>
<style src="./App.css"></style>
