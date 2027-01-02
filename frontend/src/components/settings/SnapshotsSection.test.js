// Settings › Recovery › Snapshots: what the pane reads when Settings opens.
//
// Settings mounts its panes on each open with `open` already true, so the
// pane must read on mount. Before that, the Automatic snapshots switch showed
// its default (on) for an owner who had turned it off.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { template: "<i><slot /></i>" },
  VProgressCircular: { template: "<i />" },
  VProgressLinear: { template: "<i />" },
  VSwitch: {
    name: "v-switch",
    props: ["modelValue", "label"],
    template: '<span class="switch" :data-on="String(modelValue)">{{ label }}</span>',
  },
  VTooltip: { template: "<span />" },
}));

const snapshotsApi = vi.hoisted(() => ({
  listSnapshots: vi.fn(),
  getSnapshotStatus: vi.fn(),
  renameSnapshot: vi.fn(),
}));
vi.mock("../../api/snapshots", () => snapshotsApi);

const serverConfig = vi.hoisted(() => ({
  getSnapshotSettings: vi.fn(),
  setDailySnapshotsEnabled: vi.fn(),
}));
vi.mock("../../api/serverConfig", () => serverConfig);

import SnapshotsSection from "./SnapshotsSection.vue";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";

beforeEach(() => {
  setActivePinia(createPinia());
  snapshotsApi.listSnapshots.mockReset().mockResolvedValue([]);
  snapshotsApi.getSnapshotStatus.mockReset().mockResolvedValue({ active_job: null });
  serverConfig.getSnapshotSettings.mockReset().mockResolvedValue({ daily_snapshots: false });
  serverConfig.setDailySnapshotsEnabled.mockReset();
});

describe("SnapshotsSection", () => {
  it("shows the saved Automatic snapshots setting when mounted open", async () => {
    const wrapper = mount(SnapshotsSection, { props: { open: true } });
    await flushPromises();
    expect(serverConfig.getSnapshotSettings).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".switch").attributes("data-on")).toBe("false");
    wrapper.unmount();
  });

  it("reads nothing while Settings is closed", async () => {
    const wrapper = mount(SnapshotsSection, { props: { open: false } });
    await flushPromises();
    expect(serverConfig.getSnapshotSettings).not.toHaveBeenCalled();
    expect(snapshotsApi.listSnapshots).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});

// The socket can re-read or filter the list while a rename is out, so the
// answer must land on the renamed snapshot's row wherever it is by then.
describe("SnapshotsSection rename while the list changes", () => {
  const row = (id, label) => ({ id, label, kind: "MANUAL", is_compatible: true });
  const labels = () => useSnapshotsStore().snapshots.map((s) => [s.id, s.label]);

  async function startRename(rows, index, label) {
    snapshotsApi.listSnapshots.mockResolvedValue(rows);
    let answer;
    snapshotsApi.renameSnapshot.mockReturnValue(
      new Promise((resolve, reject) => (answer = { resolve, reject })),
    );
    const wrapper = mount(SnapshotsSection, { props: { open: true } });
    await flushPromises();
    await wrapper.findAll(".snapshot-label-text")[index].trigger("dblclick");
    const input = wrapper.find(".snapshot-edit-field input");
    await input.setValue(label);
    await input.trigger("keydown.enter");
    return { wrapper, answer };
  }

  it("writes the answer to its own row after a new snapshot arrives", async () => {
    const { wrapper, answer } = await startRename(
      [row(3, "A"), row(2, "B"), row(1, "C")],
      1,
      "B2",
    );
    snapshotsApi.listSnapshots.mockResolvedValue([
      row(4, "Daily"),
      row(3, "A"),
      row(2, "B"),
      row(1, "C"),
    ]);
    useSnapshotsStore().onSnapshotCreated();
    await flushPromises();
    answer.resolve(row(2, "B2"));
    await flushPromises();
    expect(labels()).toEqual([[4, "Daily"], [3, "A"], [2, "B2"], [1, "C"]]);
    wrapper.unmount();
  });

  it("puts a refused label back on its own row after a delete above it", async () => {
    const { wrapper, answer } = await startRename(
      [row(3, "A"), row(2, "B"), row(1, "C")],
      1,
      "B2",
    );
    useSnapshotsStore().onSnapshotDeleted({ id: 3 });
    answer.reject(new Error("refused"));
    await flushPromises();
    expect(labels()).toEqual([[2, "B"], [1, "C"]]);
    wrapper.unmount();
  });
});
