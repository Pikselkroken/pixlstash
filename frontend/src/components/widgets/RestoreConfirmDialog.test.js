// The tab that starts a full restore keeps its request open while the updates
// socket is closed under it. Whatever that request then returns, the tab has no
// live updates left, so it must reload rather than stay on stale state.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

const { executeRestore, previewRestore, reloadAfterFullRestore } = vi.hoisted(
  () => ({
    executeRestore: vi.fn(),
    previewRestore: vi.fn(async () => ({ snapshot: { id: 7 }, summary: {} })),
    reloadAfterFullRestore: vi.fn(),
  }),
);

vi.mock("../../api/snapshots", () => ({ executeRestore, previewRestore }));

vi.mock("../../utils/fullRestoreTransition", async (importOriginal) => ({
  ...(await importOriginal()),
  reloadAfterFullRestore,
}));

import {
  markFullRestoreSocketClosed,
  takeFullRestoreFailure,
} from "../../utils/fullRestoreTransition";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";
import RestoreConfirmDialog from "./RestoreConfirmDialog.vue";
import AppButton from "./AppButton.vue";

const stubs = {
  AppDialog: {
    name: "AppDialog",
    template: "<div><slot/><slot name='footer'/></div>",
  },
  "v-checkbox": {
    name: "v-checkbox",
    props: ["modelValue"],
    emits: ["update:modelValue"],
    template:
      "<input type='checkbox' class='ack' @change=\"$emit('update:modelValue', true)\" />",
  },
  "v-chip": true,
  "v-icon": true,
  "v-alert": true,
  "v-progress-circular": true,
  Tooltip: true,
};

beforeEach(() => {
  setActivePinia(createPinia());
  window.sessionStorage.clear();
  executeRestore.mockReset();
  reloadAfterFullRestore.mockClear();
});

/** Open the dialog on a full restore, acknowledge it and press Restore. */
async function runFullRestore() {
  const wrapper = mount(RestoreConfirmDialog, {
    props: { open: false, snapshotId: 7, resources: null },
    global: { stubs },
  });
  await wrapper.setProps({ open: true });
  await flushPromises();
  await wrapper.find("input.ack").trigger("change");

  const restore = wrapper
    .findAllComponents(AppButton)
    .find((button) => button.text().includes("Restore"));
  await restore.trigger("click");
  await flushPromises();
}

describe("RestoreConfirmDialog: a full restore that fails", () => {
  it("reloads when the updates socket was closed during the request", async () => {
    executeRestore.mockImplementation(async () => {
      markFullRestoreSocketClosed();
      throw {
        response: {
          status: 500,
          data: { detail: "The archived hub is not readable." },
        },
      };
    });
    await runFullRestore();

    expect(executeRestore).toHaveBeenCalledTimes(1);
    expect(reloadAfterFullRestore).toHaveBeenCalledTimes(1);
    expect(useSnapshotsStore().error).toBeFalsy();
    // Kept for the reloaded tab to show.
    expect(takeFullRestoreFailure()).toBe("The archived hub is not readable.");
  });

  it("reloads with no failure kept when the server never answered", async () => {
    executeRestore.mockImplementation(async () => {
      markFullRestoreSocketClosed();
      throw { code: "ERR_NETWORK", message: "Network Error" };
    });
    await runFullRestore();

    expect(reloadAfterFullRestore).toHaveBeenCalledTimes(1);
    expect(useSnapshotsStore().error).toBeFalsy();
    expect(takeFullRestoreFailure()).toBeNull();
  });

  it("shows the failure and stays when the socket stayed open", async () => {
    // A mark left by an earlier request does not decide this one.
    markFullRestoreSocketClosed();
    executeRestore.mockRejectedValue({
      response: { status: 500, data: { detail: "The archive is damaged." } },
    });
    await runFullRestore();

    expect(executeRestore).toHaveBeenCalledTimes(1);
    expect(reloadAfterFullRestore).not.toHaveBeenCalled();
    expect(useSnapshotsStore().error).toBe("The archive is damaged.");
    expect(takeFullRestoreFailure()).toBeNull();
  });
});
