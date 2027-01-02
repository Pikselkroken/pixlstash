// Vast.ai settings (#4581): the HuggingFace token switch is saved the moment
// it is flipped, with no Save to press. Unconnected, the connect step asks
// first whether the owner is new to Vast.ai, so the sign-up link is hard to
// miss.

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

function unconnected() {
  return {
    default: "this",
    this: {},
    vast: {
      connected: false,
      referral_url: "https://example.com/referral",
      keys_url: "https://example.com/keys",
    },
    huggingface: { connected: false },
  };
}

function mountDialog(state = listing(false)) {
  const store = useTrainingComputerStore();
  store.listing = state;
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

  it("asks first, with the sign-up link as the new user's key action", async () => {
    const wrapper = mountDialog(unconnected());
    await flushPromises();
    const referral = wrapper.find('[data-testid="vast-referral"]');
    expect(referral.element.tagName).toBe("A");
    expect(referral.attributes("href")).toBe("https://example.com/referral");
    expect(referral.classes()).toContain("app-btn--primary");
    expect(wrapper.text()).toContain("PixlStash gets a commission");
    expect(wrapper.find('[data-testid="vast-key"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="vast-connect"]').exists()).toBe(false);
    // The sign-up link is the one amber button on this step.
    expect(wrapper.find('[data-testid="vast-save"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain("Make an API key");
  });

  it("moves to the key step once the sign-up page is opened", async () => {
    const wrapper = mountDialog(unconnected());
    await flushPromises();
    await wrapper.find('[data-testid="vast-referral"]').trigger("click");
    expect(wrapper.find('[data-testid="vast-signup-opened"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="vast-key"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="vast-connect"]').exists()).toBe(true);
  });

  it("keeps the sign-up link, and its disclosure, on the key step", async () => {
    const wrapper = mountDialog(unconnected());
    await flushPromises();
    await wrapper.find('[data-testid="vast-have-account"]').trigger("click");
    expect(wrapper.find('[data-testid="vast-key"]').exists()).toBe(true);
    const referral = wrapper.find('[data-testid="vast-referral"]');
    expect(referral.attributes("href")).toBe("https://example.com/referral");
    expect(wrapper.text()).toContain("PixlStash gets a commission");
  });

  it("asks again each time it is opened", async () => {
    const wrapper = mountDialog(unconnected());
    await flushPromises();
    await wrapper.find('[data-testid="vast-have-account"]').trigger("click");
    const store = useTrainingComputerStore();
    store.vastDialogOpen = false;
    await flushPromises();
    store.vastDialogOpen = true;
    await flushPromises();
    expect(wrapper.find('[data-testid="vast-have-account"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="vast-key"]').exists()).toBe(false);
  });
});
