// useWorkbenchStore.js - the Workbench: pictures put aside to change on the
// Studio's stage, one Workbench per project and one of no project. The scope
// is the project store's, so W in Media fills the Workbench of the project
// Media is showing, and the Studio shows the same one.
//
// It also holds the Workbench tray: the strip that rises from the foot of
// Media or the lightbox while pictures are put on or taken off, so nothing
// lands on a bench you cannot see. It sinks back DRAIN_MS after the last
// change, unless it is pinned or pointed at.

import { computed, onScopeDispose, ref, watch } from "vue";
import { defineStore } from "pinia";
import {
  addToWorkbench,
  getWorkbench,
  removeFromWorkbench,
} from "../api/studio";
import { onSessionReset } from "../utils/apiClient";
import { errorMessage } from "../utils/apiError";
import { useNoticeStore } from "./useNoticeStore";
import { useProjectStore } from "./useProjectStore";

/** The one shortcut that puts a picture on the Workbench or takes it off. */
export const WORKBENCH_KEY = "w";
/** How long the tray stays up after the last change. */
export const DRAIN_MS = 4000;

export const useWorkbenchStore = defineStore("workbench", () => {
  const projectStore = useProjectStore();
  const noticeStore = useNoticeStore();
  const items = ref([]);
  const loaded = ref(false);
  let epoch = 0;

  // The tray: up or not, pinned, held by the pointer; the pictures the last
  // change put on (landing) or took off (leaving), and a counter that
  // restarts the drain hairline.
  const trayOpen = ref(false);
  const trayPinned = ref(false);
  const trayHeld = ref(false);
  const landing = ref([]);
  const leaving = ref([]);
  const drainRun = ref(0);
  let drainTimer = null;

  /** `any`, `none` or a project id, as the Studio's overview reads it. */
  const scope = computed(() =>
    projectStore.projectViewMode !== "project"
      ? "any"
      : (projectStore.selectedProjectId ?? "none"),
  );

  const ids = computed(() => new Set(items.value.map((i) => i.picture_id)));
  /** The Workbench's pictures in order, each once (any project lists them all). */
  const pictureIds = computed(() => [...ids.value]);

  function has(pictureId) {
    return ids.value.has(Number(pictureId));
  }

  async function refresh() {
    const asked = (epoch += 1);
    const of = scope.value;
    try {
      const read = await getWorkbench(of);
      if (asked !== epoch) return;
      items.value = read?.items ?? [];
      loaded.value = true;
    } catch (e) {
      if (asked !== epoch) return;
      console.warn("Couldn't read the Workbench", of, e);
    }
  }

  watch(scope, () => {
    if (loaded.value) refresh();
  });

  function stopDrain() {
    if (drainTimer) clearTimeout(drainTimer);
    drainTimer = null;
  }

  /** Start the countdown again from full; it closes the tray when it ends. */
  function restartDrain() {
    stopDrain();
    drainRun.value += 1;
    if (trayPinned.value || trayHeld.value) return;
    drainTimer = setTimeout(() => {
      drainTimer = null;
      if (!trayPinned.value && !trayHeld.value) closeTray();
    }, DRAIN_MS);
  }

  function showTray() {
    trayOpen.value = true;
    restartDrain();
  }

  function closeTray() {
    stopDrain();
    trayOpen.value = false;
    trayPinned.value = false;
    trayHeld.value = false;
    landing.value = [];
    leaving.value = [];
  }

  function togglePin() {
    trayPinned.value = !trayPinned.value;
    restartDrain();
  }

  /** The pointer is on the tray: the drain stops, and starts again on leaving. */
  function holdTray(on) {
    trayHeld.value = on;
    if (on) stopDrain();
    else restartDrain();
  }

  async function add(pictureIds, { tray = true } = {}) {
    const wanted = pictureIds.map(Number).filter((id) => !has(id));
    if (!wanted.length) return [];
    const of = scope.value;
    try {
      const done = await addToWorkbench(of, wanted);
      const added = done?.picture_ids ?? [];
      await refresh();
      if (tray) {
        landing.value = added;
        leaving.value = [];
        showTray();
      }
      return added;
    } catch (e) {
      console.error("Couldn't put pictures on the Workbench", of, wanted, e);
      noticeStore.error(
        `Couldn't put them on the Workbench. ${errorMessage(e, "Please try again.")}`,
        { key: "workbench-add" },
      );
      return [];
    }
  }

  async function remove(pictureIds, { tray = true } = {}) {
    const wanted = pictureIds.map(Number).filter((id) => has(id));
    if (!wanted.length) return [];
    const of = scope.value;
    try {
      const done = await removeFromWorkbench(of, wanted);
      const removed = done?.picture_ids ?? [];
      await refresh();
      if (tray) {
        leaving.value = removed;
        landing.value = [];
        showTray();
      }
      return removed;
    } catch (e) {
      console.error("Couldn't take pictures off the Workbench", of, wanted, e);
      noticeStore.error(
        `Couldn't take them off the Workbench. ${errorMessage(e, "Please try again.")}`,
        { key: "workbench-remove" },
      );
      return [];
    }
  }

  /**
   * W: on when any of them is off, else off, as H favourites. Answers what
   * happened, `{added}` or `{removed}`.
   */
  // One at a time: a second W pressed before the first one's answer decides
  // on the bench as the first left it, so it takes off what was just put on.
  let queue = Promise.resolve();
  function toggle(pictureIds, options) {
    const list = pictureIds.map(Number).filter(Boolean);
    if (!list.length) return Promise.resolve({});
    const run = async () =>
      list.every((id) => has(id))
        ? { removed: await remove(list, options) }
        : { added: await add(list, options) };
    queue = queue.then(run, run);
    return queue;
  }

  /** Done, clear it: every picture off this Workbench, none deleted. */
  function clear() {
    return remove(pictureIds.value, { tray: false });
  }

  function reset() {
    epoch += 1;
    items.value = [];
    loaded.value = false;
    closeTray();
  }

  const unsubscribe = onSessionReset(reset);
  onScopeDispose(() => {
    unsubscribe();
    stopDrain();
  });

  return {
    items,
    loaded,
    scope,
    ids,
    pictureIds,
    has,
    refresh,
    add,
    remove,
    toggle,
    clear,
    trayOpen,
    trayPinned,
    trayHeld,
    landing,
    leaving,
    drainRun,
    showTray,
    closeTray,
    togglePin,
    holdTray,
    reset,
  };
});
