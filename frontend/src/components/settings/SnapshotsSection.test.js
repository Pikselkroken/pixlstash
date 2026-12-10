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
    props: ["modelValue", "label", "disabled"],
    template:
      '<span class="switch" :data-on="String(modelValue)" :data-disabled="String(disabled)">{{ label }}</span>',
  },
  VTooltip: { template: "<span />" },
}));

const snapshotsApi = vi.hoisted(() => ({
  listSnapshots: vi.fn(),
  getSnapshotStatus: vi.fn(),
}));
vi.mock("../../api/snapshots", () => snapshotsApi);

const serverConfig = vi.hoisted(() => ({
  getSnapshotSettings: vi.fn(),
  setDailySnapshotsEnabled: vi.fn(),
}));
vi.mock("../../api/serverConfig", () => serverConfig);

import SnapshotsSection from "./SnapshotsSection.vue";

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

  it("holds the Automatic snapshots switch until the saved setting is read", async () => {
    let finishRead;
    serverConfig.getSnapshotSettings.mockReturnValueOnce(
      new Promise((resolve) => {
        finishRead = resolve;
      }),
    );
    const wrapper = mount(SnapshotsSection, { props: { open: true } });
    await flushPromises();
    expect(wrapper.find(".switch").attributes("data-disabled")).toBe("true");

    finishRead({ daily_snapshots: false });
    await flushPromises();
    expect(wrapper.find(".switch").attributes("data-disabled")).toBe("false");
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
