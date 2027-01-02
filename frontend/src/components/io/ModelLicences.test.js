// Train a LoRA's Model licences (#4581): a gated model trains once its
// licence is accepted on HuggingFace by the owner's account; until then the
// page is linked and Start waits.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const { getModelLicences } = vi.hoisted(() => ({ getModelLicences: vi.fn() }));
vi.mock("../../api/trainingComputers", async (importOriginal) => ({
  ...(await importOriginal()),
  getModelLicences,
}));

import ModelLicences from "./ModelLicences.vue";
import { useTrainingComputerStore } from "../../stores/useTrainingComputerStore";

const URL = "https://huggingface.co/black-forest-labs/FLUX.2-klein-base-9B";

function mountLicences() {
  return mount(ModelLicences, {
    props: { preset: "flux2-klein-9b-base" },
    global: { stubs: { "v-icon": true } },
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  getModelLicences.mockReset();
});

describe("ModelLicences", () => {
  it("links to a licence not yet accepted, holds Start, and checks again", async () => {
    getModelLicences.mockResolvedValueOnce({
      models: [
        { repo: "black-forest-labs/FLUX.2-klein-base-9B", access: "needs_licence", url: URL },
      ],
    });
    const wrapper = mountLicences();
    await flushPromises();
    expect(wrapper.find('[data-testid="tld-licence-open"]').attributes("href")).toBe(URL);
    expect(useTrainingComputerStore().licenceBlock).toBe(
      "Accept the model's licence on HuggingFace first.",
    );
    getModelLicences.mockResolvedValueOnce({
      models: [
        { repo: "black-forest-labs/FLUX.2-klein-base-9B", access: "accepted", url: URL },
      ],
    });
    await wrapper.find('[data-testid="tld-licence-check"]').trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("Accepted");
    expect(useTrainingComputerStore().licenceBlock).toBe("");
  });

  it("holds Start, with nothing from the last recipe, while it asks about the next", async () => {
    getModelLicences.mockResolvedValueOnce({
      models: [
        { repo: "black-forest-labs/FLUX.2-klein-base-9B", access: "needs_licence", url: URL },
      ],
    });
    const wrapper = mountLicences();
    await flushPromises();
    expect(useTrainingComputerStore().licenceBlock).not.toBe("");
    let answer;
    getModelLicences.mockReturnValueOnce(new Promise((r) => (answer = r)));
    await wrapper.setProps({ preset: "zimage-turbo" });
    await flushPromises();
    // Start waits for this recipe's answer, and the last one's rows are gone.
    expect(useTrainingComputerStore().licenceBlock).toBe(
      "Checking the model's licence…",
    );
    expect(wrapper.find('[data-testid="tld-licence-open"]').exists()).toBe(false);
    answer({ models: [] });
    await flushPromises();
    expect(useTrainingComputerStore().licenceBlock).toBe("");
  });

  it("asks for the owner's token when none is stored", async () => {
    getModelLicences.mockResolvedValue({
      models: [{ repo: "krea/Krea-2-Raw", access: "no_token", url: URL }],
    });
    const wrapper = mountLicences();
    await flushPromises();
    expect(wrapper.text()).toContain("needs your own HuggingFace token");
    expect(useTrainingComputerStore().licenceBlock).toBe(
      "Add your HuggingFace token in Settings › Training.",
    );
  });

  it("shows nothing for a recipe anyone may download", async () => {
    getModelLicences.mockResolvedValue({ models: [] });
    const wrapper = mountLicences();
    await flushPromises();
    expect(wrapper.find('[data-testid="tld-licences"]').exists()).toBe(false);
    expect(useTrainingComputerStore().licenceBlock).toBe("");
  });
});
