import { computed, ref, watch } from "vue";
import { defineStore } from "pinia";
import { isReadOnly } from "../utils/apiClient";
import { getUserConfig, patchUserConfig } from "../api/config";
import { useNoticeStore } from "./useNoticeStore";
import { applyReducedMotionSetting } from "../utils/reducedMotion";

export const FONT_SIZES = ["small", "medium", "large"];
// The root font size. The type ramp, the spacing steps and the control
// heights are in rem, so they all follow it. Medium clears it, which leaves
// the browser default the app always had. Small was 75%, which read as too
// small; 82.5% is 10% more.
const ROOT_FONT_SIZE = { small: "82.5%", medium: "", large: "125%" };

export const useUserPrefsStore = defineStore("userPrefs", () => {
  const dateFormat = ref("locale");
  const themeMode = ref("dark");
  const showKeyboardHint = ref(true);
  // Mouse (#2138): "double" opens a grid picture on double-click (a single
  // click selects), "single" opens on one click. "zoom" makes the plain wheel
  // zoom the viewer, "browse" steps pictures. Ctrl/Shift override either way.
  const gridOpenGesture = ref("double");
  const viewerWheelAction = ref("zoom");
  const fontSize = ref("medium");
  // The tags the lightbox's Q and R switch (#3898), Q's and then R's; a list
  // per key, empty for a key with none. Not loaded reads as unknown, not as
  // "no tag".
  const tagShortcuts = ref([[], []]);
  const tagShortcutsLoaded = ref(false);
  const hiddenTags = ref([]);
  const applyTagFilter = ref(false);
  const penalisedTagWeights = ref({});
  const checkForUpdates = ref(null); // null = undecided, true/false = user choice
  const sidebarThumbnailSize = ref(isReadOnly.value ? 32 : 48);
  // Expanded (non-docked) sidebar width in px. Drag-resizable, clamped 120–300.
  const sidebarWidth = ref(240);
  const publicUrl = ref(null);
  const embedWatermark = ref(false);
  // Dismissal of the "deleted pictures still in snapshots" warning shown after
  // a purge. Persisted server-side per user (hydrated from the user config in
  // App.vue), so it follows the account across devices/browsers.
  const hidePurgeSnapshotWarning = ref(false);
  // Whether an export (the Export panel, the Share panel) keeps the ComfyUI
  // workflow, prompt and A1111 parameters. Strips by default (#2417); copy and
  // drag-out always keep them.
  const keepWorkflowOnExport = ref(false);

  // Opt-in telemetry. Every category is off until the user turns it on, on
  // every install and every install type. `telemetryConsentPrompted` records
  // that the question has been put to them, so it is asked exactly once and
  // never re-raised: declining, or dismissing the dialog, is a recorded
  // decision rather than an unanswered prompt.
  const telemetrySendInstallId = ref(false);
  const telemetrySendFeatureUsage = ref(false);
  const telemetrySendErrorReports = ref(false);
  const telemetrySendHardwareProfile = ref(false);
  const telemetryConsentPrompted = ref(false);

  /** True when any telemetry category is on. Drives the sidebar indicator. */
  const telemetryActive = computed(
    () =>
      telemetrySendInstallId.value ||
      telemetrySendFeatureUsage.value ||
      telemetrySendErrorReports.value ||
      telemetrySendHardwareProfile.value,
  );

  /**
   * Persist a consent/settings patch and mirror its relevant fields locally.
   *
   * The local refs are updated only after the PATCH resolves. An optimistic
   * update here would leave the sidebar indicator claiming telemetry is on
   * while the server still has it off, which is the one direction this
   * indicator must never be wrong in.
   */
  async function saveTelemetry(patch) {
    if (isReadOnly.value) return false;
    try {
      await patchUserConfig(patch);
    } catch (e) {
      console.error("Failed to persist telemetry settings:", e);
      return false;
    }
    const apply = {
      check_for_updates: checkForUpdates,
      telemetry_send_install_id: telemetrySendInstallId,
      telemetry_send_feature_usage: telemetrySendFeatureUsage,
      telemetry_send_error_reports: telemetrySendErrorReports,
      telemetry_send_hardware_profile: telemetrySendHardwareProfile,
      telemetry_consent_prompted: telemetryConsentPrompted,
    };
    for (const [key, value] of Object.entries(patch)) {
      if (apply[key]) apply[key].value = Boolean(value);
    }
    return true;
  }

  watch(
    fontSize,
    (size) => {
      if (typeof document === "undefined") return;
      document.documentElement.style.fontSize = ROOT_FONT_SIZE[size] ?? "";
    },
    { immediate: true },
  );

  function hydrateFontSize(cfg) {
    fontSize.value = FONT_SIZES.includes(cfg?.font_size)
      ? cfg.font_size
      : "medium";
  }

  async function setFontSize(size) {
    if (!FONT_SIZES.includes(size) || size === fontSize.value) return;
    fontSize.value = size;
    if (isReadOnly.value) return;
    try {
      await patchUserConfig({ font_size: size });
    } catch (e) {
      console.error("Failed to save the font size:", size, e);
      useNoticeStore().push({
        level: "error",
        text: "Couldn't save the font size. It is kept until the app closes.",
        key: "font-size-save",
      });
    }
  }

  /** A key's tags, trimmed, from a list or a lone tag ("" for none), each
   * once whatever its case, as the server keeps them. */
  const keyTags = (key) =>
    (Array.isArray(key) ? key : [key])
      .map((t) => String(t || "").trim())
      .filter(
        (t, i, all) =>
          t && all.findIndex((o) => o.toLowerCase() === t.toLowerCase()) === i,
      );
  // By value: the stored lists come back as reactive proxies.
  const sameKey = (a, b) => a.join("\n") === b.join("\n");

  function storedTagShortcuts(cfg) {
    const tags = Array.isArray(cfg?.tag_shortcuts) ? cfg.tag_shortcuts : [];
    return [0, 1].map((i) => keyTags(tags[i]));
  }

  function hydrateTagShortcuts(cfg) {
    tagShortcuts.value = storedTagShortcuts(cfg);
    tagShortcutsLoaded.value = true;
  }

  /**
   * Give Q (0) or R (1) its tags; an empty list empties the key. Put back if
   * the server refuses them, so a key never switches tags that are not the
   * stored ones. The server stores the pair, so the other key's tags are read
   * first: another window may have changed them.
   * @param {0|1} index
   * @param {string[]|string} tags
   * @returns {Promise<boolean>} whether the key has the tags now.
   */
  async function setTagShortcut(index, tags) {
    const before = tagShortcuts.value;
    const next = before.map((t, i) => (i === index ? keyTags(tags) : t));
    if (sameKey(next[index], before[index])) return true;
    if (isReadOnly.value) return false;
    tagShortcuts.value = next;
    try {
      const stored = await inSmartScoreTurn(async () => {
        const pair = storedTagShortcuts(await getUserConfig());
        pair[index] = next[index];
        await patchUserConfig({ tag_shortcuts: pair });
        return pair;
      });
      const other = index ? 0 : 1;
      if (sameKey(tagShortcuts.value[other], before[other])) {
        tagShortcuts.value = stored.map((t, i) =>
          i === index ? tagShortcuts.value[i] : t,
        );
      }
      return true;
    } catch (e) {
      console.error("Failed to save the tags for Q and R:", next, e);
      if (sameKey(tagShortcuts.value[index], next[index])) {
        tagShortcuts.value = tagShortcuts.value.map((t, i) =>
          i === index ? before[i] : t,
        );
      }
      useNoticeStore().push({
        level: "error",
        text: `Couldn't save the tags for ${index ? "R" : "Q"}.`,
        key: "tag-shortcuts-save",
      });
      return false;
    }
  }

  /** Hydrate the telemetry refs from a fetched user-config payload. */
  function hydrateTelemetry(cfg) {
    telemetrySendInstallId.value = Boolean(cfg?.telemetry_send_install_id);
    telemetrySendFeatureUsage.value = Boolean(
      cfg?.telemetry_send_feature_usage,
    );
    telemetrySendErrorReports.value = Boolean(
      cfg?.telemetry_send_error_reports,
    );
    telemetrySendHardwareProfile.value = Boolean(
      cfg?.telemetry_send_hardware_profile,
    );
    telemetryConsentPrompted.value = Boolean(cfg?.telemetry_consent_prompted);
  }

  /**
   * Persist whether an export keeps the workflow. The local value changes only
   * once the server has it, so a failed save never shows "Keeps" while files
   * still leave stripped, or the reverse.
   * @returns {Promise<boolean>} whether it was saved.
   */
  async function saveKeepWorkflowOnExport(value) {
    if (isReadOnly.value) return false;
    const next = Boolean(value);
    try {
      await patchUserConfig({ keep_workflow_on_export: next });
    } catch (e) {
      console.error("Failed to persist keep_workflow_on_export:", e);
      return false;
    }
    keepWorkflowOnExport.value = next;
    return true;
  }

  // Less motion in the app, on top of what the system asks for.
  const reducedMotionSetting = ref(false);
  watch(reducedMotionSetting, applyReducedMotionSetting, {
    immediate: true,
    flush: "sync",
  });

  async function setReducedMotion(value) {
    const next = Boolean(value);
    if (next === reducedMotionSetting.value) return;
    reducedMotionSetting.value = next;
    if (isReadOnly.value) return;
    try {
      await patchUserConfig({ reduced_motion: next });
    } catch (e) {
      console.error("Failed to save reduced motion:", next, e);
      useNoticeStore().push({
        level: "error",
        text: "Couldn't save Reduced motion. It is kept until the app closes.",
        key: "reduced-motion-save",
      });
    }
  }

  async function setHidePurgeSnapshotWarning(val) {
    const next = Boolean(val);
    if (hidePurgeSnapshotWarning.value === next) return;
    hidePurgeSnapshotWarning.value = next;
    // Read-only/scoped tokens cannot patch user config (and never reach the
    // purge flow that shows this dialog), so skip the request for them.
    if (isReadOnly.value) return;
    try {
      await patchUserConfig({ hide_purge_snapshot_warning: next });
    } catch (e) {
      console.error("Failed to persist hide_purge_snapshot_warning:", e);
    }
  }

  // The Smart score pane's reads and saves of the user config, and the Tagging
  // pane's undesired tags, one at a time and in order. Settings unmounts the pane after it closes, so the chain is
  // kept here: a save still running then finishes before the next open reads.
  let smartScoreTurns = Promise.resolve();

  // A step that fails rejects only its own turn, which goes to the caller. The
  // chain itself carries on, so one failed save does not block every later
  // read and save until a reload.
  function inSmartScoreTurn(step) {
    const turn = smartScoreTurns.then(step);
    smartScoreTurns = turn.catch(() => undefined);
    return turn;
  }

  // Guarded setters. Each of these preferences drives a watcher (persisting to
  // the server, and for a few of them repainting the grid), so writing an
  // invalid value or rewriting the same one is not free - it costs a PATCH and
  // sometimes a refetch. The guards used to sit in App.vue's handlers; they
  // belong with the state so every writer gets them.
  function setHiddenTags(tags) {
    const next = Array.isArray(tags) ? tags : [];
    if (
      hiddenTags.value.length === next.length &&
      hiddenTags.value.every((tag, i) => tag === next[i])
    ) {
      return;
    }
    hiddenTags.value = next;
  }

  function setApplyTagFilter(value) {
    const next = Boolean(value);
    if (applyTagFilter.value === next) return;
    applyTagFilter.value = next;
  }

  function setDateFormat(value) {
    if (value == null) return;
    const next = String(value);
    if (next === dateFormat.value) return;
    dateFormat.value = next;
  }

  function setThemeMode(value) {
    if (value == null) return;
    themeMode.value = String(value);
  }

  function setSidebarThumbnailSize(value) {
    const next = Number(value);
    if (!Number.isFinite(next)) return;
    sidebarThumbnailSize.value = next;
  }

  function setSidebarWidth(value) {
    const next = Number(value);
    if (!Number.isFinite(next)) return;
    sidebarWidth.value = next;
  }

  return {
    setHiddenTags,
    setApplyTagFilter,
    setDateFormat,
    setThemeMode,
    setSidebarThumbnailSize,
    setSidebarWidth,
    dateFormat,
    themeMode,
    showKeyboardHint,
    gridOpenGesture,
    viewerWheelAction,
    fontSize,
    hydrateFontSize,
    setFontSize,
    tagShortcuts,
    tagShortcutsLoaded,
    hydrateTagShortcuts,
    setTagShortcut,
    hiddenTags,
    applyTagFilter,
    penalisedTagWeights,
    checkForUpdates,
    sidebarThumbnailSize,
    sidebarWidth,
    publicUrl,
    embedWatermark,
    hidePurgeSnapshotWarning,
    setHidePurgeSnapshotWarning,
    reducedMotionSetting,
    setReducedMotion,
    inSmartScoreTurn,
    keepWorkflowOnExport,
    saveKeepWorkflowOnExport,
    telemetrySendInstallId,
    telemetrySendFeatureUsage,
    telemetrySendErrorReports,
    telemetrySendHardwareProfile,
    telemetryConsentPrompted,
    telemetryActive,
    saveTelemetry,
    hydrateTelemetry,
  };
});
