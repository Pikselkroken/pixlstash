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

export const useWorkbenchStore = defineStore("workbench", () => {
  const projectStore = useProjectStore();
  const noticeStore = useNoticeStore();
  // The bench's set, null until something is first put on it.
  const setId = ref(null);
  const pictureIds = ref([]);
  const loaded = ref(false);
  let epoch = 0;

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

  async function refresh() {
    const asked = (epoch += 1);
    const of = scope.value;
    try {
      const read = await getWorkbench(of);
      if (asked !== epoch) return;
      setId.value = read?.set_id ?? null;
      pictureIds.value = read?.picture_ids ?? [];
      loaded.value = true;
    } catch (e) {
      if (asked !== epoch) return;
      console.warn("Couldn't read the Workbench", of, e);
    }
  }

  watch(scope, () => {
    if (loaded.value) refresh();
  });

  async function add(list) {
    const wanted = list.map(Number).filter((id) => !has(id));
    if (!wanted.length) return [];
    const of = scope.value;
    try {
      const done = await addToWorkbench(of, wanted);
      await refresh();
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
      await refresh();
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
  };
});
