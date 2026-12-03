// useWorkbenchStore.js - the Workbench: pictures put aside to change, one
// Workbench per project and one of no project, each a picture set Media shows
// like any other. The scope is the project store's, so W in Media fills the
// Workbench of the project Media is showing (any project: no project's).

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

// The Studio's dock (StudioWorkbenchDock): open or not and its height, kept
// on this machine as the sidebar's width is kept per user.
const DOCK_KEY = "pixlstash.studio.workbench-dock";
export const DOCK_HEIGHT_DEFAULT = 240;
export const DOCK_HEIGHT_MIN = 140;
export const DOCK_HEIGHT_MAX = 560;

export const clampDockHeight = (value) =>
  Math.min(DOCK_HEIGHT_MAX, Math.max(DOCK_HEIGHT_MIN, Math.round(value)));

function readDock() {
  try {
    return JSON.parse(window.localStorage.getItem(DOCK_KEY) || "{}") || {};
  } catch (e) {
    console.warn("Couldn't read the Workbench dock's place; it starts closed", e);
    return {};
  }
}

export const useWorkbenchStore = defineStore("workbench", () => {
  const projectStore = useProjectStore();
  const noticeStore = useNoticeStore();
  // The bench's set, null until something is first put on it.
  const setId = ref(null);
  const pictureIds = ref([]);
  const loaded = ref(false);
  let epoch = 0;
  // Whether a read has been asked for since the store began (or was reset).
  let asked = false;
  // Pictures that arrived on their own (a scene's take), not by a W here,
  // until they are looked at: the dock gives them the amber "new" dot. With
  // them, the line saying what changed last.
  const fresh = ref(new Set());
  const news = ref("");
  let readScope = null;

  const dock = readDock();
  const docked = ref(dock.open === true);
  const dockHeight = ref(
    Number.isFinite(Number(dock.height))
      ? clampDockHeight(Number(dock.height))
      : DOCK_HEIGHT_DEFAULT,
  );
  watch([docked, dockHeight], ([open, height]) => {
    try {
      window.localStorage.setItem(DOCK_KEY, JSON.stringify({ open, height }));
    } catch (e) {
      console.warn("Couldn't keep the Workbench dock's place", e);
    }
  });

  /** `any`, `none` or a project id, as the Studio's overview reads it. */
  const scope = computed(() =>
    projectStore.projectViewMode !== "project"
      ? "any"
      : (projectStore.selectedProjectId ?? "none"),
  );

  const ids = computed(() => new Set(pictureIds.value));

  function has(pictureId) {
    return ids.value.has(Number(pictureId));
  }

  /**
   * Read the bench again. What arrived since the last read of the same bench
   * is new, unless `quiet` (this window put it there); `from` names the scene
   * whose takes it is, for the news line.
   */
  async function refresh({ quiet = false, from = "" } = {}) {
    asked = true;
    const ticket = (epoch += 1);
    const of = scope.value;
    try {
      const read = await getWorkbench(of);
      if (ticket !== epoch) return;
      const next = read?.picture_ids ?? [];
      const sameBench = loaded.value && readScope === of;
      const arrived = sameBench ? next.filter((id) => !ids.value.has(id)) : [];
      const kept = new Set(next);
      const stillFresh = sameBench
        ? [...fresh.value].filter((id) => kept.has(id))
        : [];
      if (!sameBench) news.value = "";
      if (arrived.length && !quiet) {
        stillFresh.push(...arrived);
        const many = arrived.length > 1;
        news.value = from
          ? `${from}'s new take${many ? "s" : ""} landed here`
          : `${arrived.length} new picture${many ? "s" : ""} landed here`;
      }
      fresh.value = new Set(stillFresh);
      readScope = of;
      setId.value = read?.set_id ?? null;
      pictureIds.value = next;
      loaded.value = true;
    } catch (e) {
      if (ticket !== epoch) return;
      console.warn("Couldn't read the Workbench", of, e);
    }
  }

  // A read already asked for (even one still on its way) follows the scope,
  // so a first read answered after a switch is not taken for the new bench.
  watch(scope, () => {
    if (loaded.value || asked) refresh();
  });

  async function add(list) {
    const wanted = list.map(Number).filter((id) => !has(id));
    if (!wanted.length) return [];
    const of = scope.value;
    try {
      const done = await addToWorkbench(of, wanted);
      await refresh({ quiet: true });
      return done?.picture_ids ?? [];
    } catch (e) {
      console.error("Couldn't put pictures on the Workbench", of, wanted, e);
      noticeStore.error(
        `Couldn't put them on the Workbench. ${errorMessage(e, "Please try again.")}`,
        { key: "workbench-add" },
      );
      return [];
    }
  }

  async function remove(list) {
    const wanted = list.map(Number).filter((id) => has(id));
    if (!wanted.length) return [];
    const of = scope.value;
    try {
      const done = await removeFromWorkbench(of, wanted);
      await refresh({ quiet: true });
      return done?.picture_ids ?? [];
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
  function toggle(list) {
    const wanted = list.map(Number).filter(Boolean);
    if (!wanted.length) return Promise.resolve({});
    const run = async () =>
      wanted.every((id) => has(id))
        ? { removed: await remove(wanted) }
        : { added: await add(wanted) };
    queue = queue.then(run, run);
    return queue;
  }

  /** The picture has been looked at: it loses its "new" dot. */
  function seen(pictureId) {
    const id = Number(pictureId);
    if (!fresh.value.has(id)) return;
    const next = new Set(fresh.value);
    next.delete(id);
    fresh.value = next;
  }

  /** The bench's set id, making the set if there is none yet. */
  async function ensureSet() {
    if (setId.value != null) return setId.value;
    const done = await addToWorkbench(scope.value, []);
    setId.value = done?.set_id ?? null;
    return setId.value;
  }

  function reset() {
    epoch += 1;
    setId.value = null;
    pictureIds.value = [];
    loaded.value = false;
    asked = false;
    fresh.value = new Set();
    news.value = "";
    readScope = null;
  }

  const unsubscribe = onSessionReset(reset);
  onScopeDispose(unsubscribe);

  return {
    setId,
    pictureIds,
    loaded,
    scope,
    ids,
    has,
    refresh,
    add,
    remove,
    toggle,
    ensureSet,
    reset,
    fresh,
    news,
    seen,
    docked,
    dockHeight,
  };
});
