// The tab that starts a full restore keeps its request open while the updates
// socket is closed under it. Whatever that request then returns, the tab has no
// live updates left, so it must reload rather than stay on stale state.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

const {
  executeRestore,
  previewRestore,
  previewRestoreBatch,
  reloadAfterFullRestore,
} = vi.hoisted(() => ({
  executeRestore: vi.fn(),
  previewRestore: vi.fn(async () => ({ snapshot: { id: 7 }, summary: {} })),
  previewRestoreBatch: vi.fn(),
  reloadAfterFullRestore: vi.fn(),
}));

vi.mock("../../api/snapshots", () => ({
  executeRestore,
  previewRestore,
  previewRestoreBatch,
}));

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
  "v-alert": { template: "<div role='alert'><slot/></div>" },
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

const REFUSED =
  "The restore did not start and nothing changed, because PixlStash was " +
  "still running other work (Tag).";

/** A server that closes this tab's socket and then refuses the restore. */
function refuseAfterTheDrain() {
  executeRestore.mockImplementation(async () => {
    markFullRestoreSocketClosed();
    throw { response: { status: 409, data: { detail: REFUSED } } };
  });
}

/** The dialog with its `open` two-way bound, as App binds it. */
function mountBound(props) {
  const wrapper = mount(RestoreConfirmDialog, {
    props: {
      open: false,
      resources: null,
      "onUpdate:open": (open) => wrapper.setProps({ open }),
      ...props,
    },
    global: { stubs },
  });
  return wrapper;
}

describe("RestoreConfirmDialog: a full restore the server refuses", () => {
  beforeEach(() => {
    previewRestore.mockClear();
    refuseAfterTheDrain();
  });

  it.each([
    ["it was opened on", { snapshotId: 7 }, 7],
    ["picked in it", { snapshotId: null }, 5],
  ])(
    "opens again on the snapshot %s, with the reason",
    async (_which, props, id) => {
      useSnapshotsStore().snapshots = SNAPSHOTS;
      const wrapper = mountBound(props);
      await wrapper.setProps({ open: true });
      if (!props.snapshotId) {
        await wrapper.find(".restore-picker-row").trigger("click");
      }
      await flushPromises();
      expect(wrapper.find("[role='alert']").exists()).toBe(false);
      await wrapper.find("input.ack").trigger("change");
      await restoreButton(wrapper).trigger("click");
      await flushPromises();

      expect(executeRestore).toHaveBeenCalledWith(id);
      expect(wrapper.props("open")).toBe(true);
      expect(wrapper.find("[role='alert']").text()).toBe(REFUSED);
      expect(previewRestore).toHaveBeenLastCalledWith(id);
      // It overwrites everything, so trying again asks again.
      expect(restoreButton(wrapper).props("disabled")).toBe(true);

      // Nothing changed, so the tab stays and only its socket is opened again.
      expect(wrapper.emitted("refused")).toHaveLength(1);
      expect(reloadAfterFullRestore).not.toHaveBeenCalled();
      expect(takeFullRestoreFailure()).toBeNull();
      expect(useSnapshotsStore().error).toBeFalsy();
    },
  );

  it("does not show the reason again the next time it opens", async () => {
    const wrapper = mountBound({ snapshotId: 7 });
    await wrapper.setProps({ open: true });
    await flushPromises();
    await wrapper.find("input.ack").trigger("change");
    await restoreButton(wrapper).trigger("click");
    await flushPromises();

    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flushPromises();
    expect(wrapper.find("[role='alert']").exists()).toBe(false);
  });
});

const SNAPSHOTS = [
  {
    id: 5,
    kind: "MANUAL",
    label: "fake-before",
    created_at: "2026-01-01T00:00:00Z",
    is_compatible: true,
  },
  {
    id: 6,
    kind: "MANUAL",
    label: "fake-after",
    created_at: "2026-01-02T00:00:00Z",
    is_compatible: true,
  },
];

function previewOf(snapshot, picturesToRevert) {
  return {
    snapshot,
    summary: { pictures_to_revert: picturesToRevert },
    resources: [],
    warnings: [],
  };
}

/** A preview the test answers by hand, to choose the order replies land in. */
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function restoreButton(wrapper) {
  return wrapper
    .findAllComponents(AppButton)
    .find((button) => button.text().includes("Restore"));
}

/**
 * Open the picker on a per-picture restore, pick the first snapshot, go back
 * and pick the second: two previews in flight.
 */
async function pickTwice() {
  useSnapshotsStore().snapshots = SNAPSHOTS;
  const wrapper = mount(RestoreConfirmDialog, {
    // A per-picture restore: no full-vault acknowledgement stands between a
    // landed preview and an enabled Restore button.
    props: { open: false, resources: [{ type: "picture", id: 1 }] },
    global: { stubs },
  });
  await wrapper.setProps({ open: true });
  await wrapper.findAll(".restore-picker-row")[0].trigger("click");
  const back = wrapper
    .findAllComponents(AppButton)
    .find((button) => button.text().includes("Back"));
  await back.trigger("click");
  await wrapper.findAll(".restore-picker-row")[1].trigger("click");
  return wrapper;
}

describe("RestoreConfirmDialog: a preview read for an earlier pick", () => {
  let earlier;
  let later;

  beforeEach(() => {
    previewRestoreBatch.mockReset();
    earlier = deferred();
    later = deferred();
    previewRestoreBatch
      .mockReturnValueOnce(earlier.promise)
      .mockReturnValueOnce(later.promise);
  });

  it.each([
    ["answers", (reply) => reply.resolve(previewOf(SNAPSHOTS[0], 111))],
    ["fails", (reply) => reply.reject(new Error("fake-preview-failed"))],
  ])("does not land over the later pick when it %s last", async (_o, land) => {
    const wrapper = await pickTwice();
    expect(previewRestoreBatch.mock.calls.map((call) => call[0])).toEqual([
      5, 6,
    ]);

    later.resolve(previewOf(SNAPSHOTS[1], 222));
    await flushPromises();
    land(earlier);
    await flushPromises();

    expect(wrapper.find(".restore-preview-cp-label").text()).toBe("fake-after");
    expect(wrapper.find(".restore-summary-value").text()).toBe("222");
    expect(wrapper.text()).not.toContain("fake-preview-failed");
    expect(restoreButton(wrapper).props("disabled")).toBe(false);
  });

  it("keeps loading, with Restore off, when it lands before the later pick's", async () => {
    const wrapper = await pickTwice();

    earlier.resolve(previewOf(SNAPSHOTS[0], 111));
    await flushPromises();

    expect(wrapper.text()).toContain("Loading preview…");
    expect(wrapper.text()).not.toContain("fake-before");
    expect(restoreButton(wrapper).props("disabled")).toBe(true);

    later.resolve(previewOf(SNAPSHOTS[1], 222));
    await flushPromises();
    expect(wrapper.find(".restore-preview-cp-label").text()).toBe("fake-after");
  });
});
