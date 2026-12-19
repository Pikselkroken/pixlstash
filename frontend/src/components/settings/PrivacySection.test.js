// Settings › Privacy: each switch carries its own name. The row label is a
// plain div beside the switch, so it does not name it, and a screen reader
// would otherwise read two anonymous switches in a row.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { template: "<i />" },
  VSwitch: {
    props: ["modelValue"],
    emits: ["update:modelValue"],
    template:
      '<input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />',
  },
}));

vi.mock("../../api/config", () => ({ patchUserConfig: vi.fn() }));
vi.mock("../../api/telemetry", () => ({
  getInstallId: vi
    .fn()
    .mockResolvedValue({ available: true, install_id: "fake-id" }),
  recreateInstallId: vi.fn(),
}));

import PrivacySection from "./PrivacySection.vue";

beforeEach(() => {
  setActivePinia(createPinia());
});

describe("Privacy switches", () => {
  it("are each named after their row", async () => {
    const wrapper = mount(PrivacySection, {
      props: { open: true },
      global: { stubs: { AppDialog: true, "v-icon": true } },
    });
    await flushPromises();
    const switches = wrapper.findAll(".s-row").map((row) => ({
      row: row.find(".s-row__label").text(),
      name: row.find('input[type="checkbox"]').attributes("aria-label"),
    }));
    expect(switches).toEqual([
      { row: "Check for updates", name: "Check for updates" },
      {
        row: "Send an anonymous install ID",
        name: "Send an anonymous install ID",
      },
    ]);
  });
});
