// Vast.ai settings (#4581): the HuggingFace token switch is saved the moment
// it is flipped, with no Save to press.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { updateVastTerms } = vi.hoisted(() => ({ updateVastTerms: vi.fn() }));
vi.mock("../../api/trainingComputers", async (importOriginal) => ({
  ...(await importOriginal()),
  updateVastTerms,
}));

import VastSettingsDialog from "./VastSettingsDialog.vue";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";

function listing(sendHfToken) {
  return {
    default: "vastai",
    this: {},
    vast: {
      connected: true,
      countries: ["DE"],
      preference: "balanced",
      limit_usd: 5,
      limit_kind: "cost",
      max_run_hours: 8,
      idle_timeout_minutes: 120,
      send_hf_token: sendHfToken,
    },
    huggingface: { connected: true },
  };
}

function mountDialog() {
  const store = useTrainingComputerStore();
  store.listing = listing(false);
  store.vastDialogOpen = true;
  return mount(VastSettingsDialog, {
    global: {
      stubs: {
        AppDialog: {
          props: ["open"],
          template: "<div v-if='open'><slot /><slot name='footer' /></div>",
        },
        CountryMultiSelect: true,
        "v-icon": true,
        VSwitch: {
          name: "VSwitch",
          props: ["modelValue", "disabled"],
          emits: ["update:modelValue"],
          template:
            "<input type='checkbox' :checked='modelValue' @change=\"$emit('update:modelValue', $event.target.checked)\" />",
        },
      },
    },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  updateVastTerms.mockReset();
});

describe("VastSettingsDialog", () => {
  it("saves the HuggingFace token switch as soon as it is flipped", async () => {
    updateVastTerms.mockResolvedValue(listing(true));
    const wrapper = mountDialog();
    await flushPromises();
    await wrapper.find('[data-testid="vast-send-hf-token"]').setValue(true);
    await flushPromises();
    expect(updateVastTerms).toHaveBeenCalledWith({ send_hf_token: true });
    expect(useTrainingComputerStore().vast.send_hf_token).toBe(true);
  });

  it("flips back and says so when the save fails", async () => {
    updateVastTerms.mockRejectedValue(new Error("test-refused"));
    const wrapper = mountDialog();
    await flushPromises();
    await wrapper.find('[data-testid="vast-send-hf-token"]').setValue(true);
    await flushPromises();
    expect(wrapper.findComponent({ name: "VSwitch" }).props("modelValue")).toBe(false);
    expect(wrapper.text()).toContain("test-refused");
  });
});
