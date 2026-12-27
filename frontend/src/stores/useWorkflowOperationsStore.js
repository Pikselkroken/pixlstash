import { onScopeDispose, ref, toRaw } from "vue";
import { defineStore } from "pinia";

import {
  listOperationChoices,
  setOperationChoice,
} from "../api/workflowOperations";
import { onSessionReset } from "../utils/apiClient";
import { errorMessage } from "../utils/apiError";
import {
  FIT_CACHE_KEY,
  OPERATIONS,
  TRIED_KEY,
  operationMenu,
  operationById,
} from "../utils/workflowOperations";
import { useNoticeStore } from "./useNoticeStore";

const EMPTY = Object.freeze({ listed: [], off: [], default_id: null });

/**
 * The page a cold load of `/workflows?operation=…` (a reload, a pasted link)
 * opens on, read before App's first render: set after it, the rail kept the
 * grid's Workflow tab standing beside this page's inspector.
 */
function pageInAddress() {
  try {
    const url = new URL(window.location.href);
    const id = url.searchParams.get("operation");
    return url.pathname.endsWith("/workflows") && operationById(id) ? id : null;
  } catch (err) {
    console.warn("[workflows] could not read the address for an operation page", err);
    return null;
  }
}

/**
 * Which workflows each operation's menu lists, as the owner chose it on the
 * operation's page in the Workflows screen.
 *
 * `choices` is the server's, one per operation. `shown` is the operation
 * whose page the Workflows screen shows instead of its grid, or null: kept
 * here, as the templates store keeps its own, because the sidebar, the view
 * and the right rail all read it.
 */
export const useWorkflowOperationsStore = defineStore("workflowOperations", () => {
  const choices = ref(
    Object.fromEntries(OPERATIONS.map((op) => [op.id, EMPTY])),
  );
  const loaded = ref(false);
  const shown = ref(pageInAddress());
  let reading = null;
  // Bumped by a session reset, so a read started before it is not taken.
  let epoch = 0;
  // Operations with a save on the wire, each with the choice it sent: a read
  // that lands meanwhile keeps what the owner just did, not an older answer.
  const saving = new Map();

  /**
   * Read the choices: each dialog that shows a menu reads them as it opens,
   * so a change made in another window is not missed. Calls while one read
   * is out wait on it.
   */
  function load() {
    if (!reading) {
      const mine = epoch;
      reading = listOperationChoices()
        .then(({ operations }) => {
          if (mine !== epoch) return;
          const answer = Object.fromEntries(
            Object.entries(operations).filter(([id]) => !saving.has(id)),
          );
          choices.value = { ...choices.value, ...answer };
          loaded.value = true;
        })
        .catch((err) => {
          // The menus fall back to what was last read (PixlStash's own
          // workflows at first); the next open reads again.
          console.warn("[workflows] could not read the operation menus", err);
          if (mine !== epoch) return;
          useNoticeStore().push({
            level: "warning",
            key: "workflow-operation-menus",
            text: errorMessage(
              err,
              "Could not read which workflows each menu lists, so your own may be missing from it.",
            ),
          });
        })
        .finally(() => {
          reading = null;
        });
    }
    return reading;
  }

  /** One operation's choice, the default when it has none. */
  function choiceOf(id) {
    return choices.value[id] || EMPTY;
  }

  /** The cards operation *id*'s menu lists, in menu order. */
  function menu(id, cards) {
    const op = operationById(id);
    return op ? operationMenu(op, cards, choiceOf(id)) : [];
  }

  /**
   * Change one operation's choice. Shown at once; put back, with a notice,
   * when the server refuses it.
   */
  async function save(id, changes) {
    const before = choiceOf(id);
    const next = { ...before, ...changes };
    choices.value = { ...choices.value, [id]: next };
    saving.set(id, next);
    try {
      const { operations } = await setOperationChoice(id, next);
      // A later save may be out already: only take the answer for this one
      // while it is still the newest.
      if (toRaw(choices.value[id]) === next) {
        choices.value = { ...choices.value, [id]: operations[id] || next };
      }
    } catch (err) {
      console.warn(`[workflows] could not save the ${id} menu`, err);
      if (toRaw(choices.value[id]) === next) {
        choices.value = { ...choices.value, [id]: before };
      }
      useNoticeStore().push({
        level: "error",
        text: errorMessage(err, "Could not save which workflows this lists."),
      });
    } finally {
      if (saving.get(id) === next) saving.delete(id);
    }
  }

  /** Show operation *id*'s page in the Workflows screen. */
  function openPage(router, id) {
    shown.value = id;
    return router.push({ name: "workflows", query: { operation: id } });
  }

  function reset() {
    epoch += 1;
    saving.clear();
    // What each workflow's check answered can name model files.
    try {
      localStorage.removeItem(FIT_CACHE_KEY);
      localStorage.removeItem(TRIED_KEY);
      localStorage.removeItem("pixlstash:operationFits:v1"); // kept before rows had downloads
    } catch (err) {
      console.warn("[workflows] the remembered fits could not be cleared", err);
    }
    choices.value = Object.fromEntries(OPERATIONS.map((op) => [op.id, EMPTY]));
    loaded.value = false;
    shown.value = null;
  }
  onScopeDispose(onSessionReset(reset));

  return { choices, loaded, shown, load, choiceOf, menu, save, openPage };
});
