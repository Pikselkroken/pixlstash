import {
  computed,
  markRaw,
  nextTick,
  onScopeDispose,
  ref,
  shallowRef,
} from "vue";
import { defineStore } from "pinia";

import { listLibraries, setActiveLibrary } from "../api/libraries";
import { useConfirm } from "../composables/useConfirm";
import { onSessionReset } from "../utils/apiClient";
import { reloadPage } from "../utils/reloadPage";
import { detailOr } from "../utils/apiError";

/**
 * App-level owner view of the hub registry.
 *
 * The shell and Settings consume the same response so the active-library name
 * cannot drift from the row marked Active. Share/read-only sessions never call
 * this store; App.vue owns that authorization-aware startup decision.
 */
export const useLibrariesStore = defineStore("libraries", () => {
  const libraries = ref([]);
  const canManage = ref(false);
  const cliHint = ref("");
  const inDocker = ref(false);
  const importingName = ref("");
  const importingUuid = ref("");
  const importingPath = ref("");
  const loading = ref(false);
  const loadError = ref("");
  const hasLoadedSuccessfully = ref(false);

  const activeLibrary = computed(() =>
    libraries.value.find((library) => library.is_active),
  );

  // Discards a registry read that was already on the wire when the credential
  // changed, so the previous owner's library list cannot land in the new
  // session's store a few hundred milliseconds after the reset.
  let epoch = 0;

  async function refresh() {
    const startedAt = epoch;
    loading.value = true;
    loadError.value = "";
    try {
      const body = await listLibraries();
      if (startedAt !== epoch) return;
      libraries.value = body?.libraries ?? [];
      canManage.value = Boolean(body?.can_manage);
      cliHint.value = body?.cli_hint ?? "";
      inDocker.value = Boolean(body?.in_docker);
      importingName.value = body?.importing_name ?? "";
      importingUuid.value = body?.importing_uuid ?? "";
      importingPath.value = body?.importing_path ?? "";
      hasLoadedSuccessfully.value = true;
    } catch (error) {
      if (startedAt !== epoch) return;
      hasLoadedSuccessfully.value = false;
      loadError.value = detailOr(
        error,
        "Could not read the list of libraries.",
      );
    } finally {
      if (startedAt === epoch) loading.value = false;
    }
  }

  /**
   * Drop the registry listing. Called on every auth-context transition.
   *
   * The listing is owner-only data (folder paths, the CLI hint, whether this
   * caller may manage libraries), so it must not survive into a share/read-only
   * session that is never allowed to ask for it.
   */
  function reset() {
    epoch += 1;
    libraries.value = [];
    canManage.value = false;
    cliHint.value = "";
    inDocker.value = false;
    importingName.value = "";
    importingUuid.value = "";
    importingPath.value = "";
    loading.value = false;
    loadError.value = "";
    hasLoadedSuccessfully.value = false;
  }

  // Logout, login and share-token entry all funnel through the one chokepoint
  // in apiClient, so there is no second mechanism to keep in sync. A library
  // switch is NOT one of them - it ends in `reloadPage()`, which discards this
  // store along with the whole document, so it needs no reset and gets none.
  const unsubscribe = onSessionReset(reset);
  onScopeDispose(() => unsubscribe());

  return {
    reset,
    libraries,
    canManage,
    cliHint,
    inDocker,
    loading,
    loadError,
    hasLoadedSuccessfully,
    activeLibrary,
    importingName,
    importingUuid,
    importingPath,
    refresh,
  };
});

/**
 * One app-wide switch state machine.
 *
 * Keeping it above Settings lets the blocking surface make the whole retired
 * application inert. The target button stays mounted underneath so a failed
 * switch can restore focus to the exact action that opened the flow.
 */
export const useLibrarySwitchStore = defineStore("library-switch", () => {
  const phase = ref("idle"); // idle | switching | failed
  const targetLibrary = ref(null);
  const currentLibrary = ref(null);
  const error = ref("");
  const triggerElement = shallowRef(null);

  const overlayOpen = computed(() => phase.value !== "idle");

  async function begin(target, current, trigger) {
    if (overlayOpen.value) return;

    targetLibrary.value = target;
    currentLibrary.value = current;
    triggerElement.value =
      trigger instanceof HTMLElement ? markRaw(trigger) : null;
    error.value = "";
    phase.value = "switching";

    // Render the modal and apply `inert` before starting the request. The
    // second tick lets LibrarySwitchOverlay inert Vuetify dialogs that were
    // already teleported beside VApp (Settings, Shortcuts, ...). This prevents
    // a fast click or key repeat from reaching any background surface.
    await nextTick();
    await nextTick();

    try {
      await setActiveLibrary(target.uuid);
      reloadPage();
    } catch (requestError) {
      error.value = detailOr(
        requestError,
        `Could not switch to ${target.name}.`,
      );
      phase.value = "failed";
    }
  }

  /**
   * Ask, then switch: the one confirmation every switch control shows
   * (Settings › Libraries & imports and the title bar's library picker), so the two
   * cannot word the reload or the share-link warning differently.
   *
   * @returns {Promise<boolean>} false when the owner declined.
   */
  async function confirmAndBegin(target, current, trigger) {
    const shareCount = Number(current?.active_share_links ?? 0);
    const ok = await useConfirm().confirm({
      title: `Switch to ${target.name}?`,
      message:
        "PixlStash will reload. Work in progress finishes or is cancelled first.",
      warning:
        shareCount > 0
          ? `${shareCount} share ${shareCount === 1 ? "link points" : "links point"} at ${current?.name}. ${shareCount === 1 ? "It stops" : "They stop"} working until you switch back.`
          : "",
      confirmLabel: "Switch and reload",
    });
    if (!ok) return false;
    await begin(target, current, trigger);
    return true;
  }

  async function stayOnCurrent() {
    const returnTarget = triggerElement.value;
    phase.value = "idle";
    targetLibrary.value = null;
    currentLibrary.value = null;
    error.value = "";
    triggerElement.value = null;
    await nextTick();
    // `.focus()` on a node that has left the document throws nothing and does
    // nothing: focus stays on <body> and a keyboard user loses their place
    // with no sign anything failed. Callers are responsible for handing over a
    // control that outlives the switch (LibrariesSection passes the row's ⋯
    // button rather than the menu item inside it, which its own click
    // destroys); this only refuses to pretend when they have not.
    if (returnTarget?.isConnected) {
      returnTarget.focus?.();
      if (document.activeElement === returnTarget) return true;
    }
    // Only a trigger that was offered and could not be honoured is worth
    // saying anything about. `begin` is also called with no trigger at all
    // (the folder-mapping wizard's own switch), and warning on those would
    // put a line in the console on an ordinary dismissal.
    if (returnTarget) {
      console.warn("Could not return focus after a cancelled library switch", {
        stillInDocument: returnTarget.isConnected,
      });
    }
    return false;
  }

  return {
    phase,
    targetLibrary,
    currentLibrary,
    error,
    overlayOpen,
    begin,
    confirmAndBegin,
    stayOnCurrent,
  };
});
