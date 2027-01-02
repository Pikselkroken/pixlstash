<script setup>
// Desktop-only: manage the compute runtime (built-in CPU/Metal vs an on-demand
// GPU overlay) via the Electron preload bridge (window.pixlstashDesktop). The
// same choice is offered on the first-run welcome screen; this is where it can
// be changed afterwards. Switching the runtime restarts the local server, which
// reloads this page - so a successful action ends with the app reloading.
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { API_BASE_URL, login } from "../../utils/apiClient";
import { getAuthState } from "../../api/users";
import { getComputeGpus, setComputeGpu } from "../../api/compute";
import { getUserConfig, patchUserConfig } from "../../api/config";
import { getWorkerProgress } from "../../api/workers";
import { formatGb } from "../../utils/gpuMemory";
import AppButton from "../widgets/AppButton.vue";
import AppStepper from "../widgets/AppStepper.vue";
import Tooltip from "../widgets/Tooltip.vue";
import SettingsSection from "./SettingsSection.vue";
import SettingsRow from "./SettingsRow.vue";
import SettingsTwoCol from "./SettingsTwoCol.vue";
import { VSlider, VSwitch, VIcon, VProgressLinear } from "vuetify/components";
import { errorDetail } from "../../utils/apiError";
import { isImeKey } from "../../utils/keyboard";
import { useNoticeStore } from "../../stores/useNoticeStore";

const props = defineProps({
  open: { type: Boolean, default: false },
  // Two panes share this component: 'compute' (GPU & compute: the GPU,
  // sharing it, and acceleration) and 'backend' (Server: remote access and
  // desktop, which need the desktop bridge, and the API reference link, which
  // shows on every install). Each instance loads and renders only its own half.
  view: { type: String, default: "compute" },
});

const isBackend = computed(() => props.view === "backend");

// The server's own Scalar page: the API base without its /api/v1 prefix. On
// the desktop that origin is the loopback listener, which the main process
// opens in an app window, so the port never leaves the app.
const apiReferenceUrl = `${API_BASE_URL.replace(/\/api\/v1$/, "")}/scalar`;
function openApiReference() {
  window.open(apiReferenceUrl, "_blank", "noopener");
}

const desktop = typeof window !== "undefined" ? window.pixlstashDesktop : null;

const state = ref(null); // { dev?, bundled: {accel,label,active}, items: [...] }
const busy = ref(false);
const error = ref("");
const progress = ref(null); // { message, fraction } while installing
let stopProgress = null;

// Where on-demand GPU overlays are stored. Lets the user keep the multi-GB
// download off the system drive; changing it relocates an installed overlay.
const backendLocation = ref("");

// External-server (remote access) settings. `server` mirrors the saved state
// from the backend config; `serverDraft` is what the form edits until Apply.
const server = ref(null); // { enabled, port, ssl, urls }
const serverDraft = ref({ enabled: false, port: 9537, ssl: false });

// Owner-account state. A fresh desktop owner is auto-logged-in over loopback
// with NO username/password, but remote devices must sign in - so the backend
// refuses to bind the network listener until the owner is claimed. We collect a
// username + password here and claim the account (POST /login, loopback-only)
// before enabling remote access, so the server actually comes up reachable.
const accountUsername = ref("");
const accountHasPassword = ref(false);
const ownerUsername = ref("");
const ownerPassword = ref("");
const ownerShowPassword = ref(false);
const ownerError = ref("");

// Claimed = has BOTH a username and a password. Either alone leaves remote login
// broken (login matches on username; the listener gate checks the password).
const accountClaimed = computed(
  () => accountHasPassword.value && !!accountUsername.value,
);
// Show the owner-setup form whenever remote access is requested on an unclaimed
// account (newly toggled on, or previously enabled but never actually bound).
const needsOwnerSetup = computed(
  () => serverDraft.value.enabled && !accountClaimed.value,
);
const ownerFormValid = computed(
  () =>
    ownerUsername.value.trim().length > 0 &&
    ownerPassword.value.trim().length >= 8,
);

const serverDirty = computed(() => {
  if (!server.value) return false;
  const d = serverDraft.value;
  const s = server.value;
  return (
    d.enabled !== s.enabled ||
    Number(d.port) !== Number(s.port) ||
    d.ssl !== s.ssl
  );
});

// Whether the chosen external port can actually be bound. We probe it in the
// main process (a throwaway bind on 0.0.0.0) so the user is warned before
// enabling the server on a port that's already taken or privileged. `null` =
// not checked yet.
const portCheck = ref(null); // { available, code } | null
let portCheckTimer = null;
let portCheckSeq = 0;

// The running external listener owns its own port, so probing that exact port
// reports it "in use" by us - not a real conflict. Ignore that self-case. With
// a `portError` the listener never opened, so another app holds the port.
const portIsOwnRunning = computed(
  () =>
    !!server.value?.enabled &&
    !server.value.portError &&
    Number(server.value.port) === Number(serverDraft.value.port),
);

const portConflict = computed(
  () =>
    serverDraft.value.enabled &&
    !!portCheck.value &&
    !portCheck.value.available &&
    !portIsOwnRunning.value,
);

// Why the port can't be opened, from the OS error code.
function portProblem(port, code) {
  switch (code) {
    case "EADDRINUSE":
      return `Port ${port} is already in use by another app.`;
    case "EACCES":
      return `Port ${port} is reserved by the system.`;
    case "EINVAL":
      return `${port} is not a valid port number (use 1–65535).`;
    default:
      return `Port ${port} can't be used for the server.`;
  }
}

const portWarning = computed(() =>
  portConflict.value
    ? `${portProblem(serverDraft.value.port, portCheck.value.code)} Pick a different port.`
    : "",
);

async function checkPort() {
  if (!desktop?.checkServerPort) return;
  const port = Number(serverDraft.value.port);
  if (!serverDraft.value.enabled || !Number.isInteger(port)) {
    portCheck.value = null;
    return;
  }
  const seq = ++portCheckSeq;
  try {
    const result = await desktop.checkServerPort(port);
    if (seq === portCheckSeq) portCheck.value = result;
  } catch (e) {
    if (seq === portCheckSeq) portCheck.value = null;
    error.value = e?.message || String(e);
  }
}

// Debounce while the user is typing a port; re-check when the toggle flips.
watch(
  () => [serverDraft.value.port, serverDraft.value.enabled],
  () => {
    if (portCheckTimer) clearTimeout(portCheckTimer);
    portCheckTimer = setTimeout(checkPort, 300);
  },
);

// Desktop-shell preference: keep running in the tray when the window is closed.
// null means there is no tray icon here (macOS), and the row is hidden.
const hideToTrayOnClose = ref(null);
// Desktop-shell preference: put a `pixlstash` command on the shell's PATH.
// null means this install has nothing to install (a dev run), and the row is
// hidden rather than shown as a switch that would do nothing.
const shellCommand = ref(null);
// Where that command lands, which differs per platform (and on Windows is a
// directory we also add to the user's PATH). Named in the row so the switch
// says what it is about to write.
const shellCommandDir = ref("");
const hasDesktopSettings = computed(
  () =>
    !!desktop &&
    (hideToTrayOnClose.value !== null ||
      shellCommand.value !== null ||
      !!error.value),
);

async function refresh() {
  if (!desktop) return;
  try {
    state.value = await desktop.listAccelerators();
  } catch (e) {
    error.value = e?.message || String(e);
  }
}

async function refreshLocation() {
  if (!desktop?.getBackendLocation) return;
  try {
    const res = await desktop.getBackendLocation();
    backendLocation.value = res?.dir || "";
  } catch (e) {
    error.value = e?.message || String(e);
  }
}

// Pick a new folder and move any installed overlay there. setBackendLocation
// restarts the backend when an overlay is active, which reloads this page; when
// none is active it just returns and we update the shown path.
async function changeLocation() {
  if (busy.value || !desktop?.pickBackendLocation) return;
  const dir = await desktop.pickBackendLocation(backendLocation.value);
  if (!dir) return;
  await guarded(async () => {
    progress.value = {
      message: "Moving GPU files to the new location…",
      fraction: -1,
    };
    const res = await desktop.setBackendLocation(dir);
    backendLocation.value = res?.dir || dir;
  });
}

async function refreshDesktopPrefs() {
  if (!desktop?.getDesktopPrefs) return;
  try {
    const prefs = await desktop.getDesktopPrefs();
    hideToTrayOnClose.value =
      typeof prefs.hideToTrayOnClose === "boolean"
        ? prefs.hideToTrayOnClose
        : null;
    shellCommand.value =
      typeof prefs.shellCommand === "boolean" ? prefs.shellCommand : null;
    shellCommandDir.value = prefs.shellCommandDir || "";
  } catch (e) {
    error.value = e?.message || String(e);
  }
}

async function setHideToTray(value) {
  if (!desktop?.setDesktopPrefs) return;
  hideToTrayOnClose.value = value;
  try {
    await desktop.setDesktopPrefs({ hideToTrayOnClose: value });
  } catch (e) {
    error.value = e?.message || String(e);
  }
}

// A PATH change (Windows) or a newly-created bin directory (everywhere else)
// only reaches a shell started after it, so the row has to say so.
const shellCommandSub = computed(
  () =>
    `Puts the pixlstash and pixlstash-mcp commands in ${shellCommandDir.value || "your user bin directory"} so you can attach libraries, install plugins and connect an AI agent from a terminal. Open a new terminal.`,
);

// Installing can be refused (a `pixlstash` the user wrote themselves is in the
// way, or the home directory is not writable), so the switch is set from what
// the main process reports afterwards rather than from what was asked for. A
// switch left on over a command that does not exist is the failure worth
// avoiding here.
async function setShellCommand(value) {
  if (!desktop?.setDesktopPrefs) return;
  shellCommand.value = value;
  try {
    const prefs = await desktop.setDesktopPrefs({ shellCommand: value });
    shellCommand.value =
      typeof prefs?.shellCommand === "boolean" ? prefs.shellCommand : null;
    shellCommandDir.value = prefs?.shellCommandDir || shellCommandDir.value;
  } catch (e) {
    error.value = e?.message || String(e);
    await refreshDesktopPrefs();
  }
}

async function refreshServer() {
  if (!desktop?.getServerSettings) return;
  try {
    const s = await desktop.getServerSettings();
    server.value = s;
    serverDraft.value = { enabled: s.enabled, port: s.port, ssl: s.ssl };
  } catch (e) {
    error.value = e?.message || String(e);
  }
}

async function refreshAuthState() {
  try {
    const auth = await getAuthState();
    accountUsername.value = auth?.username || "";
    accountHasPassword.value = Boolean(auth?.has_password);
    // Prefill the form with any existing username so the user only fills gaps.
    if (accountUsername.value && !ownerUsername.value) {
      ownerUsername.value = accountUsername.value;
    }
  } catch (e) {
    // Non-fatal: the form still works, the claim just won't be pre-filled.
    console.warn("Failed to load owner account state:", e);
  }
}

async function guarded(fn) {
  if (busy.value || !desktop) return;
  busy.value = true;
  error.value = "";
  try {
    await fn();
  } catch (e) {
    error.value = e?.message || String(e);
  } finally {
    busy.value = false;
    progress.value = null;
    await refresh();
  }
}

// Persisting the settings restarts the backend, which reloads this page - so a
// successful Apply ends with the app reloading onto the new loopback URL. When
// turning remote access ON for an unclaimed account, we first claim the owner
// (set username + password via POST /login) so the network listener can bind;
// without it the backend would refuse to expose the server and the host would
// be silently unreachable.
async function applyServer() {
  if (busy.value || !desktop) return;
  // Capture before any mutation - accountClaimed flips once the claim lands.
  const claiming = serverDraft.value.enabled && !accountClaimed.value;
  ownerError.value = "";
  if (claiming && !ownerFormValid.value) {
    ownerError.value =
      "Choose a username and a password of at least 8 characters.";
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    if (claiming) {
      // Loopback-only first-owner claim; sets username AND password.
      await login(ownerUsername.value.trim(), ownerPassword.value);
      accountUsername.value = ownerUsername.value.trim();
      accountHasPassword.value = true;
      ownerPassword.value = "";
    }
    await desktop.setServerSettings({ ...serverDraft.value });
  } catch (e) {
    const detail = errorDetail(e) || e?.message || String(e);
    if (claiming) ownerError.value = detail;
    else error.value = detail;
  } finally {
    busy.value = false;
    progress.value = null;
    await refresh();
  }
}

const install = (accel) => guarded(() => desktop.installAccelerator(accel));
const use = (accel) => guarded(() => desktop.useAccelerator(accel));
const remove = (accel) => guarded(() => desktop.removeAccelerator(accel));
const useBuiltIn = () => guarded(() => desktop.useAccelerator(null));

const openLibraryFolder = () => desktop?.openLibraryFolder();
const showLogs = () => desktop?.showLogs();

function subFor(item) {
  if (item.installed) return item.active ? "Installed · active" : "Installed";
  return "Downloads torch + GPU libraries (~2.5 GB) from PyPI / PyTorch.";
}

// ── Which GPU PixlStash uses, and what PixlStash may take of it ──────────────
// Both are the server's (`/compute/gpu`, `/users/me/config`), so they work on a
// headless install too. Only the acceleration runtime below is desktop-only.

const gpus = ref(null); // GET /compute/gpus, or null until it is read
const gpuPick = ref("auto"); // the staged choice; Apply & restart commits it
const gpuBusy = ref(false);
const gpuError = ref("");

const USED_BY_NAMES = { comfyui: "ComfyUI", aitoolkit: "AI Toolkit", pixlstash: "PixlStash" };

/** What a GPU row says in its sub-line: its reason when it cannot be picked. */
function gpuSub(gpu) {
  if (!gpu.pickable) return gpu.reason || "Cannot be used";
  const names = (gpu.used_by ?? []).map((tenant) => USED_BY_NAMES[tenant] ?? tenant);
  return names.length ? `${formatGb(gpu.total_mb)}, used by ${names.join(" and ")}` : `${formatGb(gpu.total_mb)}, free`;
}

const gpuDirty = computed(() => Boolean(gpus.value) && gpuPick.value !== gpus.value.selected);

async function refreshGpus() {
  try {
    gpus.value = await getComputeGpus();
    gpuPick.value = gpus.value.selected ?? "auto";
    gpuError.value = "";
  } catch (err) {
    console.warn("Could not read which GPUs PixlStash can use.", err);
    gpus.value = null;
    gpuError.value = errorDetail(err) || "Could not read the GPUs.";
  }
}

/** The runtime PixlStash runs on now, as the desktop bridge names it (null: built-in). */
function activeAccelerator() {
  if (!state.value || state.value.bundled?.active) return null;
  return state.value.items?.find((item) => item.active)?.accel ?? null;
}

/**
 * Commit the staged GPU. Desktop restarts the local server on the runtime it
 * already uses, which is the restart the server asks for; headless is told to
 * restart PixlStash itself.
 */
async function applyGpu() {
  if (gpuBusy.value || !gpuDirty.value) return;
  gpuBusy.value = true;
  gpuError.value = "";
  try {
    await setComputeGpu(gpuPick.value);
    // Before the restart: stored, the choice is no longer staged even if the
    // restart then fails.
    await refreshGpus();
    // Headless reads the server's restart_required back and says to restart.
    if (desktop?.useAccelerator) {
      await refresh();
      await desktop.useAccelerator(activeAccelerator());
    }
  } catch (err) {
    console.warn("Could not change the GPU PixlStash uses.", err);
    gpuError.value = errorDetail(err) || "Could not change the GPU.";
  } finally {
    gpuBusy.value = false;
  }
}

// ── Sharing the GPU ────────────────────────────────────────────────────────────
const autoExclusive = ref(true);
// Off until the stored value is read: the default shown before is not it.
const autoExclusiveLoaded = ref(false);
const autoExclusiveError = ref("");
const sharingError = ref("");

// ── VRAM budget ───────────────────────────────────────────────────────────────
const VRAM_BUDGET_MIN_GB = 2;
const VRAM_BUDGET_STEP_GB = 2;
const maxVramGbValue = ref(VRAM_BUDGET_MIN_GB);
const maxVramGbMax = ref(VRAM_BUDGET_MIN_GB);
const maxVramGbLoading = ref(false);
const maxVramGbError = ref("");
const maxVramGbSuccess = ref("");
const maxVramGbSavedValue = ref(null);
const maxVramGbHydrating = ref(false);
const maxVramGbAutoSaveReady = ref(false);
let maxVramGbSaveTimer = null;
let maxVramGbSavedTimer = null;
let unmounted = false;

function deriveMaxVramSliderMax(totalVramGb) {
  const total = Number(totalVramGb);
  if (!Number.isFinite(total) || total <= 0) return VRAM_BUDGET_MIN_GB;
  const available = total - 2;
  const stepped =
    Math.floor(available / VRAM_BUDGET_STEP_GB) * VRAM_BUDGET_STEP_GB;
  // No fixed ceiling: the backend validates against the card too, and a 32 GB
  // card now defaults to 16 GB - a slider capped at 12 could not show it.
  return Math.max(VRAM_BUDGET_MIN_GB, stepped);
}

function clampAndSnapVramBudget(value, upperBound = maxVramGbMax.value) {
  const maxValue = Math.max(
    VRAM_BUDGET_MIN_GB,
    Number(upperBound) || VRAM_BUDGET_MIN_GB,
  );
  const parsed = Number(value);
  const base = Number.isFinite(parsed) ? parsed : VRAM_BUDGET_MIN_GB;
  const clamped = Math.min(maxValue, Math.max(VRAM_BUDGET_MIN_GB, base));
  const stepped =
    Math.round(clamped / VRAM_BUDGET_STEP_GB) * VRAM_BUDGET_STEP_GB;
  return Math.min(maxValue, Math.max(VRAM_BUDGET_MIN_GB, stepped));
}

async function fetchVramSliderBounds() {
  try {
    const progress = await getWorkerProgress();
    const processData = progress?.process || progress?.system || {};
    const totalVramGb =
      processData.vram_total_gb ??
      processData.vramTotalGb ??
      processData.total_vram_gb;
    const derived = deriveMaxVramSliderMax(totalVramGb);
    // Only ever increase the bound - a transient low reading must not shrink the
    // slider and cause Vuetify to auto-clamp (and overwrite) the saved budget.
    if (derived > maxVramGbMax.value) maxVramGbMax.value = derived;
  } catch (err) {
    // Leave maxVramGbMax unchanged on failure.
    console.warn("Could not read the total VRAM for the budget slider's bound.", err);
  }
}

function scheduleMaxVramGbSave() {
  if (
    !props.open ||
    maxVramGbHydrating.value ||
    !maxVramGbAutoSaveReady.value
  ) {
    return;
  }
  maxVramGbSuccess.value = "";
  if (maxVramGbSaveTimer) clearTimeout(maxVramGbSaveTimer);
  maxVramGbSaveTimer = setTimeout(() => {
    maxVramGbSaveTimer = null;
    saveMaxVramGb();
  }, 500);
}

async function saveMaxVramGb() {
  if (maxVramGbHydrating.value) return;
  maxVramGbLoading.value = true;
  maxVramGbError.value = "";
  const nextValue = clampAndSnapVramBudget(
    maxVramGbValue.value,
    Math.max(maxVramGbMax.value, maxVramGbValue.value),
  );
  if (maxVramGbSavedValue.value === nextValue) {
    maxVramGbLoading.value = false;
    return;
  }
  try {
    await patchUserConfig({ max_vram_gb: nextValue });
    maxVramGbSavedValue.value = nextValue;
    maxVramGbValue.value = nextValue;
    maxVramGbSuccess.value = "Saved.";
  } catch (e) {
    console.warn("Could not save the VRAM limit.", e);
    maxVramGbError.value = errorDetail(e) || "Failed to update VRAM budget.";
    // A save that fails after Settings has closed has no pane left to show it.
    if (unmounted) useNoticeStore().error("Could not save the VRAM limit.");
  } finally {
    maxVramGbLoading.value = false;
    if (maxVramGbSuccess.value) {
      if (maxVramGbSavedTimer) clearTimeout(maxVramGbSavedTimer);
      maxVramGbSavedTimer = setTimeout(() => {
        maxVramGbSavedTimer = null;
        if (maxVramGbSuccess.value === "Saved.") maxVramGbSuccess.value = "";
      }, 2000);
    }
  }
}

async function setAutoExclusive(value) {
  const next = Boolean(value);
  autoExclusiveError.value = "";
  try {
    await patchUserConfig({ auto_exclusive_after_oom: next });
    autoExclusive.value = next;
  } catch (err) {
    console.warn("Could not change run-alone after an out-of-memory run.", err);
    autoExclusiveError.value = errorDetail(err) || "Failed to update the setting.";
  }
}

async function loadSharing() {
  sharingError.value = "";
  try {
    const cfg = await getUserConfig();
    autoExclusive.value =
      typeof cfg?.auto_exclusive_after_oom === "boolean" ? cfg.auto_exclusive_after_oom : true;
    autoExclusiveLoaded.value = true;
    await fetchVramSliderBounds();
    maxVramGbHydrating.value = true;
    const parsedMaxVram = Number(cfg?.max_vram_gb);
    const initialValue =
      Number.isFinite(parsedMaxVram) && parsedMaxVram > 0 ? parsedMaxVram : VRAM_BUDGET_MIN_GB;
    if (initialValue > maxVramGbMax.value) maxVramGbMax.value = initialValue;
    const snappedValue = clampAndSnapVramBudget(initialValue, maxVramGbMax.value);
    maxVramGbValue.value = snappedValue;
    maxVramGbSavedValue.value = snappedValue;
    maxVramGbAutoSaveReady.value = true;
    maxVramGbHydrating.value = false;
  } catch (err) {
    console.warn("Could not read the GPU sharing settings.", err);
    maxVramGbAutoSaveReady.value = false;
    maxVramGbHydrating.value = false;
    sharingError.value = "Failed to load the sharing settings.";
  }
}

watch(maxVramGbValue, () => {
  scheduleMaxVramGbSave();
});

function loadForView() {
  if (isBackend.value) {
    refreshServer();
    refreshDesktopPrefs();
    refreshAuthState();
  } else {
    refresh();
    refreshLocation();
    refreshGpus();
    loadSharing();
  }
}

onMounted(() => {
  // Only the compute view installs accelerators, so only it needs progress.
  if (!isBackend.value && desktop?.onProgress) {
    stopProgress = desktop.onProgress((p) => {
      progress.value = {
        message: p.message || "Working…",
        fraction: p.fraction,
      };
    });
  }
  loadForView();
});

onUnmounted(() => {
  unmounted = true;
  if (stopProgress) stopProgress();
  if (portCheckTimer) clearTimeout(portCheckTimer);
  // Closing Settings unmounts the pane: a VRAM limit still inside its
  // debounce is saved now rather than dropped.
  if (maxVramGbSaveTimer) {
    clearTimeout(maxVramGbSaveTimer);
    maxVramGbSaveTimer = null;
    saveMaxVramGb();
  }
  if (maxVramGbSavedTimer) clearTimeout(maxVramGbSavedTimer);
});

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) loadForView();
  },
);
</script>

<template>
  <!-- ── Server pane: remote access + desktop ───────────────────────────── -->
  <div v-if="isBackend" class="compute-backend">
    <SettingsSection
      v-if="desktop"
      title="Remote access"
      desc="Let other devices on your network open this library in a browser. The app window always uses a private local connection. Changing this restarts the local server."
      first
    >
      <template v-if="server">
        <SettingsRow
          label="Enable server"
          sub="Serve the library to other devices on your network."
        >
          <v-switch
            v-model="serverDraft.enabled"
            color="primary"
            density="compact"
            hide-details
            :disabled="busy"
          />
        </SettingsRow>

        <SettingsTwoCol>
          <SettingsRow
            label="Port"
            sub="The port other devices connect to."
            :dim="!serverDraft.enabled"
          >
            <div class="server-port-control">
              <Tooltip
                v-if="portConflict"
                :text="portWarning"
                location="top"
                :describe="false"
              >
                <template #activator="{ props: tooltipProps }">
                  <v-icon
                    v-bind="tooltipProps"
                    color="surface-error"
                    size="18"
                    tabindex="0"
                    class="server-port-warning"
                    :aria-label="portWarning"
                    >mdi-alert-circle</v-icon
                  >
                </template>
              </Tooltip>
              <AppStepper
                :model-value="String(serverDraft.port)"
                :min="1024"
                :max="65535"
                mono
                :disabled="!serverDraft.enabled || busy"
                @update:model-value="serverDraft.port = Number($event)"
              />
            </div>
          </SettingsRow>
          <SettingsRow
            label="Use HTTPS (SSL)"
            sub="Self-signed certificate; browsers warn on first connect."
            :dim="!serverDraft.enabled"
          >
            <v-switch
              v-model="serverDraft.ssl"
              color="primary"
              density="compact"
              hide-details
              :disabled="!serverDraft.enabled || busy"
            />
          </SettingsRow>
        </SettingsTwoCol>

        <!-- Saved-on but the listener can't bind without an owner login. -->
        <div v-if="server.enabled && !accountClaimed" class="settings-error">
          Remote access is enabled but not active yet - set an owner login below
          to start it.
        </div>

        <!-- Saved-on, but another app held the port when the server started. -->
        <div v-if="server.portError" class="settings-error">
          Remote access is enabled but not active.
          {{ portProblem(server.port, server.portError) }} Pick a different
          port, or free this one and restart PixlStash.
        </div>

        <!-- First-run owner setup. -->
        <div v-if="needsOwnerSetup" class="owner-setup">
          <div class="owner-setup-desc">
            Remote devices sign in with an owner username and password. Set one
            now - until you do, PixlStash keeps the network listener off so
            another device on your network can't claim your library.
          </div>
          <input
            v-model="ownerUsername"
            type="text"
            class="owner-input"
            placeholder="Username"
            autocomplete="username"
            :disabled="busy"
          />
          <div class="owner-password-field">
            <input
              v-model="ownerPassword"
              :type="ownerShowPassword ? 'text' : 'password'"
              class="owner-input"
              :placeholder="
                accountHasPassword
                  ? 'The password you already set'
                  : 'Password (min 8 characters)'
              "
              autocomplete="new-password"
              :disabled="busy"
              @keydown.enter.prevent="!isImeKey($event) && applyServer()"
            />
            <button
              type="button"
              class="owner-password-toggle"
              :aria-label="
                ownerShowPassword ? 'Hide password' : 'Show password'
              "
              @click="ownerShowPassword = !ownerShowPassword"
            >
              <v-icon size="18">{{
                ownerShowPassword ? "mdi-eye-off" : "mdi-eye"
              }}</v-icon>
            </button>
          </div>
          <div v-if="ownerError" class="settings-error">{{ ownerError }}</div>
        </div>

        <div class="compute-apply-row">
          <div
            v-if="server.enabled && accountClaimed && !server.portError"
            class="server-urls"
          >
            <template v-if="server.urls.length">
              Reachable at:
              <span v-for="url in server.urls" :key="url" class="server-url">
                {{ url }}
              </span>
            </template>
            <template v-else>
              Reachable on this machine's network address, port
              {{ server.port }}.
            </template>
          </div>
          <AppButton
            variant="primary"
            size="sm"
            class="compute-apply-btn"
            :disabled="
              busy || (needsOwnerSetup ? !ownerFormValid : !serverDirty)
            "
            @click="applyServer"
          >
            {{
              needsOwnerSetup
                ? "Create login &amp; enable"
                : "Apply &amp; restart"
            }}
          </AppButton>
        </div>
      </template>
      <div v-else class="compute-loading">Loading…</div>
    </SettingsSection>

    <!-- "Check for updates" is not here: it lives once, under Privacy. -->
    <SettingsSection v-if="hasDesktopSettings" title="Desktop">
      <SettingsRow
        v-if="hideToTrayOnClose !== null"
        label="Hide to tray on close"
        sub="Keeps PixlStash and any remote server running; reopen it from the tray icon."
      >
        <v-switch
          :model-value="hideToTrayOnClose"
          color="primary"
          density="compact"
          hide-details
          @update:model-value="setHideToTray($event)"
        />
      </SettingsRow>
      <!-- Full width: its sub names a path, and the Windows one wraps to four
           lines in a half-width row. -->
      <SettingsRow
        v-if="shellCommand !== null"
        label="Shell command"
        :sub="shellCommandSub"
      >
        <v-switch
          :model-value="shellCommand"
          color="primary"
          density="compact"
          hide-details
          @update:model-value="setShellCommand($event)"
        />
      </SettingsRow>
      <!-- The other copy of this lives in the compute pane, which the backend
           pane never renders, so a failure here had nowhere to be shown. -->
      <div v-if="error" class="settings-error">{{ error }}</div>
    </SettingsSection>

    <!-- The one Server section a browser session sees too. -->
    <SettingsSection title="API" :first="!desktop">
      <SettingsRow
        label="API reference"
        sub="Every endpoint, with examples. Call them with a token from Account & tokens."
      >
        <AppButton
          variant="ghost"
          size="sm"
          icon-left="open-in-new"
          data-guide="api.reference"
          @click="openApiReference"
        >
          Open
        </AppButton>
      </SettingsRow>
    </SettingsSection>

    <!-- Pinned to the bottom of the Server pane. -->
    <div v-if="desktop" class="compute-links">
      <AppButton
        variant="ghost"
        size="sm"
        icon-left="folder-image"
        @click="openLibraryFolder"
      >
        Open library folder
      </AppButton>
      <AppButton
        variant="ghost"
        size="sm"
        icon-left="text-box-outline"
        @click="showLogs"
      >
        Show server logs
      </AppButton>
    </div>
  </div>

  <!-- ── GPU & compute pane: which GPU, what PixlStash may take, the runtime -->
  <div v-else>
    <!-- Which GPU PixlStash uses: on every install, headless included. Choosing
         stages; Apply & restart commits it, and restarts the server to use it. -->
    <SettingsSection
      title="Which GPU PixlStash uses"
      desc="Auto picks one ComfyUI and AI-toolkit are not using, so all three can work at once. Changing it restarts the local server."
      first
    >
      <!-- On the heading row, so committing a pick costs no row of its own. -->
      <template v-if="gpus" #action>
        <AppButton
          size="sm"
          :disabled="!gpuDirty || gpuBusy"
          :loading="gpuBusy"
          @click="applyGpu"
        >
          Apply &amp; restart
        </AppButton>
      </template>
      <div v-if="gpus" class="gpu-picker">
        <div
          class="compute-list"
          role="radiogroup"
          aria-label="Which GPU PixlStash uses"
        >
          <SettingsRow label="Auto" :sub="gpus.auto_reason">
            <input
              v-model="gpuPick"
              class="gpu-radio"
              type="radio"
              name="gpu-pick"
              value="auto"
              :disabled="gpuBusy"
            />
          </SettingsRow>
          <SettingsRow
            v-for="gpu in gpus.gpus"
            :key="gpu.uuid"
            :label="gpu.name"
            :sub="gpuSub(gpu)"
            :dim="!gpu.pickable"
          >
            <input
              v-model="gpuPick"
              class="gpu-radio"
              type="radio"
              name="gpu-pick"
              :value="gpu.uuid"
              :disabled="!gpu.pickable || gpuBusy"
            />
          </SettingsRow>
        </div>
        <div v-if="!gpuDirty && gpus.restart_required" class="compute-note">
          Restart PixlStash to use it.
        </div>
      </div>
      <div v-else-if="!gpuError" class="compute-loading">Loading…</div>
      <div v-if="gpuError" class="settings-error">{{ gpuError }}</div>
    </SettingsSection>

    <!-- What PixlStash may take, and what a run that ran out of memory does. -->
    <SettingsSection title="Sharing the GPU">
      <div class="compute-list">
        <SettingsRow
          label="PixlStash's VRAM limit"
          sub="Caps PixlStash's own tagging and search. ComfyUI and training are not limited."
        >
          <div class="vram-row">
            <!-- Until the stored limit and the card's size are both read, the
                 refs hold the 2 GB floor: show no number rather than that. -->
            <span class="vram-value">{{ maxVramGbAutoSaveReady ? `${maxVramGbValue} GB` : "—" }}</span>
            <div class="vram-track">
              <v-slider
                v-model="maxVramGbValue"
                :min="VRAM_BUDGET_MIN_GB"
                :max="maxVramGbMax"
                :step="VRAM_BUDGET_STEP_GB"
                hide-details
                density="compact"
                color="primary"
                track-color="rgba(var(--v-theme-on-surface), 0.2)"
                aria-label="PixlStash's VRAM limit"
                :disabled="maxVramGbLoading || maxVramGbHydrating || !maxVramGbAutoSaveReady"
              />
            </div>
            <span class="vram-meta">
              <template v-if="maxVramGbAutoSaveReady">max {{ maxVramGbMax }} GB</template>
              <template v-else-if="!sharingError">Loading…</template>
              <template v-if="maxVramGbError">
                · <span class="vram-err">{{ maxVramGbError }}</span>
              </template>
              <template v-else-if="maxVramGbSuccess">
                · {{ maxVramGbSuccess }}
              </template>
            </span>
          </div>
        </SettingsRow>
        <SettingsRow
          label="Run a workflow alone after it runs out of memory"
          sub='Once its last 3 runs ran out of memory, marks it "Runs alone" so it gets the whole GPU. You can turn it off per workflow.'
        >
          <v-switch
            :model-value="autoExclusive"
            :disabled="!autoExclusiveLoaded"
            color="primary"
            density="compact"
            hide-details
            aria-label="Run a workflow alone after it runs out of memory"
            @update:model-value="setAutoExclusive"
          />
        </SettingsRow>
      </div>
      <div v-if="autoExclusiveError" class="settings-error">{{ autoExclusiveError }}</div>
      <div v-if="sharingError" class="settings-error">{{ sharingError }}</div>
    </SettingsSection>

    <SettingsSection
      v-if="desktop"
      title="Compute acceleration"
      desc="The built-in runtime works out of the box. With a discrete GPU, add acceleration for faster tagging and search. Switching restarts the local server."
    >
      <template v-if="state">
        <div class="compute-list">
          <!-- One unified runtime list: the built-in runtime first, then every
               GPU overlay. Exactly one row reads "· active" (each row derives it
               from its own `active` flag), and rows never appear, disappear, or
               move as the active runtime changes - only status text and actions
               swap. That keeps the section legible right after a failed GPU
               activation reverts to the built-in runtime. -->
          <SettingsRow
            :label="state.bundled.label"
            :sub="
              state.dev
                ? 'The Python environment this run started from · active'
                : state.bundled.active
                  ? 'Built-in runtime · active'
                  : 'Built-in runtime'
            "
          >
            <AppButton
              v-if="!state.bundled.active"
              variant="ghost"
              size="sm"
              :disabled="busy"
              :aria-label="`Use ${state.bundled.label}`"
              @click="useBuiltIn"
            >
              Use
            </AppButton>
          </SettingsRow>

          <SettingsRow
            v-for="item in state.items"
            :key="item.accel"
            :label="item.label"
            :sub="subFor(item)"
          >
            <AppButton
              v-if="!item.installed"
              variant="primary"
              size="sm"
              :disabled="busy"
              :aria-label="`Install ${item.label}`"
              @click="install(item.accel)"
            >
              {{ item.recommended ? "Install (recommended)" : "Install" }}
            </AppButton>
            <template v-else>
              <AppButton
                v-if="!item.active"
                variant="primary"
                size="sm"
                :disabled="busy"
                :aria-label="`Use ${item.label}`"
                @click="use(item.accel)"
              >
                Use
              </AppButton>
              <AppButton
                variant="ghost"
                size="sm"
                :disabled="busy"
                :aria-label="`Remove ${item.label}`"
                @click="remove(item.accel)"
              >
                Remove
              </AppButton>
            </template>
          </SettingsRow>

          <SettingsRow
            v-if="state.items.length && backendLocation"
            label="Install location"
            :sub="backendLocation"
          >
            <AppButton
              variant="ghost"
              size="sm"
              :disabled="busy"
              @click="changeLocation"
            >
              Change…
            </AppButton>
          </SettingsRow>
        </div>

        <div v-if="state.dev" class="compute-note">
          Development run: GPU support comes from that Python environment. GPU
          add-ons are installed and switched from the installed app.
        </div>
        <div v-else-if="!state.items.length" class="compute-note">
          No discrete GPU detected - the built-in runtime is the best fit for
          this machine.
        </div>

        <div v-if="progress" class="compute-progress">
          <v-progress-linear
            :indeterminate="!(progress.fraction >= 0)"
            :model-value="progress.fraction >= 0 ? progress.fraction * 100 : 0"
            color="accent"
            height="6"
            rounded="pill"
          />
          <div class="compute-note">{{ progress.message }}</div>
        </div>

        <div v-if="error" class="settings-error">{{ error }}</div>
      </template>
      <div v-else-if="desktop" class="compute-loading">Loading…</div>
    </SettingsSection>
  </div>
</template>

<style scoped>
.server-port-control {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-shrink: 0;
}

.server-port-warning {
  cursor: help;
}

/* The "Reachable at …" line and the Apply button share one row: text on the
   left (truncating if long), button pinned right, both on a single line. */
.compute-apply-row {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  margin-top: var(--space-2);
}

.compute-apply-btn {
  margin-left: auto;
  flex-shrink: 0;
}

/* Fill the pane height so the links can be pushed to the bottom. */
.compute-backend {
  display: flex;
  flex-direction: column;
  min-height: 100%;
}

.compute-links {
  display: flex;
  gap: var(--space-3);
  flex-wrap: wrap;
  /* Pinned to the bottom of the Server pane. */
  margin-top: auto;
  padding-top: var(--space-5);
}

.compute-note {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
  line-height: var(--leading-snug);
}

.compute-loading {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.compute-progress {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

/* Reserve two lines so the layout doesn't jump as the message length changes. */
.compute-progress .compute-note {
  min-height: 2.4em;
}

.server-urls {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.server-url {
  font-family: var(--font-mono);
  color: rgb(var(--v-theme-on-surface));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.owner-setup {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: var(--radius-md);
}

.owner-setup-desc {
  margin-bottom: var(--space-1);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
  line-height: var(--leading-snug);
}

.owner-input {
  width: 100%;
  padding: var(--space-3) var(--space-3);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.28);
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-on-surface), 0.06);
  color: inherit;
}

.owner-password-field {
  position: relative;
  display: flex;
  align-items: center;
}

.owner-password-field .owner-input {
  padding-right: 40px;
}

.owner-password-toggle {
  position: absolute;
  right: 6px;
  display: inline-flex;
  align-items: center;
  color: rgba(var(--v-theme-on-surface), 0.7);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
}

.owner-password-toggle:hover {
  color: rgb(var(--v-theme-on-surface));
  background: var(--hover-wash);
}

.settings-error {
  color: rgb(var(--v-theme-surface-error));
  font-size: var(--text-xs);
  white-space: pre-wrap;
}
/* One bordered card per list, its rows split by dividers, rather than a
   bordered box per row: the design system's settings card, and what keeps
   this pane from scrolling. */
.compute-list {
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
}

.compute-list :deep(.s-row) {
  border: 0;
  border-radius: 0;
  margin: 0;
  padding: var(--space-2) var(--space-4);
}

.compute-list :deep(.s-row + .s-row) {
  border-top: 1px solid rgb(var(--v-theme-divider));
}

/* Which GPU: a radio per row; Apply & restart sits on the heading. */
.gpu-picker {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.gpu-radio {
  flex-shrink: 0;
  width: var(--space-4);
  height: var(--space-4);
  accent-color: rgb(var(--v-theme-accent));
}

/* Compact one-line VRAM control: value · slider · inline max/status. */
.vram-row {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  min-width: 280px;
}

.vram-value {
  min-width: 52px;
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
  color: rgb(var(--v-theme-on-surface));
}

.vram-track {
  flex: 1;
  min-width: 120px;
}

.vram-meta {
  flex-shrink: 0;
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
  white-space: nowrap;
}

.vram-err {
  color: rgb(var(--v-theme-surface-error));
}
</style>
