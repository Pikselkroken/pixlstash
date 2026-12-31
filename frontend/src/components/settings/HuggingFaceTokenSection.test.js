// Settings › Training's HuggingFace token (#4581): the owner makes their own
// token, pastes it once, and only ever sees that one is stored.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { getTrainingComputers, storeHuggingFaceToken, forgetHuggingFaceToken } =
  vi.hoisted(() => ({
    getTrainingComputers: vi.fn(),
    storeHuggingFaceToken: vi.fn(),
    forgetHuggingFaceToken: vi.fn(),
  }));
vi.mock("../../api/trainingComputers", async (importOriginal) => ({
  ...(await importOriginal()),
  getTrainingComputers,
  storeHuggingFaceToken,
  forgetHuggingFaceToken,
}));

import HuggingFaceTokenSection from "./HuggingFaceTokenSection.vue";

const FORM = "https://huggingface.co/settings/tokens/new?tokenType=read";

function listing(connected) {
  return {
    default: "this",
    this: {},
    vast: { connected: false, countries: [] },
    huggingface: { connected, new_token_url: FORM },
  };
}

function mountSection() {
  return mount(HuggingFaceTokenSection, { global: { stubs: { "v-icon": true } } });
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe("HuggingFaceTokenSection", () => {
  it("links to HuggingFace's read-token form and saves the pasted token", async () => {
    getTrainingComputers.mockResolvedValue(listing(false));
    storeHuggingFaceToken.mockResolvedValue(listing(true));
    const wrapper = mountSection();
    await flushPromises();
    // One row until the owner asks to add a token.
    expect(wrapper.find('[data-testid="hf-token-input"]').exists()).toBe(false);
    await wrapper.find('[data-testid="hf-token-add"]').trigger("click");
    expect(wrapper.find("a").attributes("href")).toBe(FORM);
    await wrapper.find('[data-testid="hf-token-input"] input').setValue("test-token");
    await wrapper.find('[data-testid="hf-token-save"]').trigger("click");
    await flushPromises();
    expect(storeHuggingFaceToken).toHaveBeenCalledWith("test-token");
    expect(wrapper.find('[data-testid="hf-token-section"]').text()).toContain(
      "A token is stored.",
    );
    // The token is not on screen once stored.
    expect(wrapper.html()).not.toContain("test-token");
  });

  it("removes a stored token", async () => {
    getTrainingComputers.mockResolvedValue(listing(true));
    forgetHuggingFaceToken.mockResolvedValue(listing(false));
    const wrapper = mountSection();
    await flushPromises();
    await wrapper.find('[data-testid="hf-token-remove"]').trigger("click");
    await flushPromises();
    expect(forgetHuggingFaceToken).toHaveBeenCalled();
    expect(wrapper.find('[data-testid="hf-token-add"]').exists()).toBe(true);
  });
});
