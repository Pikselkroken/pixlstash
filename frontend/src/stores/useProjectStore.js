// useProjectStore.js - which project the app is scoped to. Every query of the
// grid asks for this scope, for one person or set and for several.
//
// ── Security (issue #655, found by the store matrix rather than the issue's
// own item list) ────────────────────────────────────────────────────────────
// A project id from one credential silently narrowing the next one's view is
// over-blocking, which is its own regression even though it leaks nothing, so
// `reset()` is wired to the `onSessionReset` chokepoint in
// `utils/apiClient.js`.

import { ref, onScopeDispose } from "vue";
import { defineStore } from "pinia";
import { onSessionReset } from "../utils/apiClient";

export const useProjectStore = defineStore("project", () => {
  const projectViewMode = ref("global"); // 'global' | 'project'
  const selectedProjectId = ref(null);

  /** Drop the previous credential's project scope. */
  function reset() {
    projectViewMode.value = "global";
    selectedProjectId.value = null;
  }

  // Written by the sidebar, never fetched here, so there is no in-flight
  // response to guard - only the active scope.
  const unsubscribeSessionReset = onSessionReset(reset);
  onScopeDispose(() => unsubscribeSessionReset());

  return {
    projectViewMode,
    selectedProjectId,
    reset,
  };
});
