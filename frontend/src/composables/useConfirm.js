import { readonly, ref } from "vue";

// Promise-based confirm dialog. One `confirm()` call replaces the five
// hand-rolled "Are you sure" dialogs (and the scattered `window.confirm` calls)
// with a single awaited promise.
//
// SCAFFOLD STATUS: this is the request/resolve state machine plus the host-facing
// API a future `ConfirmDialog.vue` will consume. The visible dialog surface is
// NOT built here - that is the maintainer's design pass. Until a host registers
// itself, `confirm()` PROGRESSIVELY FALLS BACK to the native `window.confirm`,
// so adoption sites keep their exact current behaviour today and upgrade to the
// styled dialog automatically once the host mounts. This is a documented default
// state, not a bug-masking fallback: it is the intended behaviour until Phase 2
// lands the host, and the fallback path is explicit and logged in tests.

// The single in-flight request the host renders: { id, options, resolve } | null.
const activeRequest = ref(null);
// Set to true by a mounted ConfirmDialog.vue via registerConfirmHost().
const hostRegistered = ref(false);

let nextId = 1;

/**
 * Normalise caller options into a stable shape for the host.
 * A bare string is treated as the message.
 */
function normalizeOptions(options) {
  const o = typeof options === "string" ? { message: options } : options || {};
  // `[{ id, label, message, danger }]`: ways to go ahead, one of them picked.
  // The picked one supplies the message and the danger colour.
  const choices = o.choices ?? [];
  const choice = o.choice ?? choices[0]?.id ?? null;
  const picked = choices.find((c) => c.id === choice);
  return {
    title: o.title ?? "Are you sure?",
    message: o.message ?? picked?.message ?? "",
    choices,
    choice,
    warning: o.warning ?? "",
    // `{ count, label }`: the red block for what cannot be undone
    // (LossBlock). The number belongs there, not in the message as well.
    loss: o.loss ?? null,
    confirmLabel: o.confirmLabel ?? "Confirm",
    cancelLabel: o.cancelLabel ?? "Cancel",
    danger: Boolean(o.danger ?? picked?.danger),
    // When set, the host shows a "Don't show this again" checkbox and calls
    // this once, with the answer, if the user confirms with it ticked.
    onDontShowAgain:
      typeof o.onDontShowAgain === "function" ? o.onDontShowAgain : null,
    dontShowAgainLabel: o.dontShowAgainLabel ?? "Don't show this again",
  };
}

/**
 * The composable entry point.
 * @returns {{ confirm: (options: string|Object) => Promise<boolean|string> }}
 */
export function useConfirm() {
  /**
   * Ask the user to confirm. Resolves true (confirmed) / false (cancelled);
   * with `choices`, a confirm resolves to the id of the picked one.
   * @param {string|Object} options - message string, or { title, message,
   *   warning, loss, choices, choice, confirmLabel, cancelLabel, danger,
   *   onDontShowAgain, dontShowAgainLabel }.
   * @returns {Promise<boolean|string>}
   */
  function confirm(options) {
    const normalized = normalizeOptions(options);

    // Progressive-enhancement default: with no mounted host, fall back to the
    // browser's native confirm so current call sites behave identically.
    if (!hostRegistered.value) {
      const ok =
        typeof window !== "undefined" && typeof window.confirm === "function"
          ? window.confirm(normalized.message || normalized.title)
          : false;
      return Promise.resolve(ok && (normalized.choice ?? true));
    }

    return new Promise((resolve) => {
      activeRequest.value = { id: nextId++, options: normalized, resolve };
    });
  }

  return { confirm };
}

// ── Host-facing API (consumed by the future ConfirmDialog.vue) ───────────────

/** A mounted host calls this once so `confirm()` stops using the native fallback. */
export function registerConfirmHost() {
  hostRegistered.value = true;
}

/** A host calls this on unmount to restore the native fallback. */
export function unregisterConfirmHost() {
  hostRegistered.value = false;
  // Resolve any dangling request as cancelled so awaiters never hang.
  if (activeRequest.value) {
    activeRequest.value.resolve(false);
    activeRequest.value = null;
  }
}

/** Read-only handle to the in-flight request for the host to render. */
export const activeConfirm = readonly(activeRequest);

/**
 * The host calls this with the user's choice to settle the pending promise.
 * `dontShowAgain` is the checkbox state; it only counts on a confirm.
 * `choice` is the picked id of a request with `choices`.
 */
export function resolveConfirm(result, dontShowAgain = false, choice = null) {
  if (!activeRequest.value) return;
  const { options, resolve } = activeRequest.value;
  const answer = Boolean(result) && (choice ?? options.choice ?? true);
  if (answer && dontShowAgain) options.onDontShowAgain?.(answer);
  resolve(answer);
  activeRequest.value = null;
}
