// Settings › Training's "Trained LoRAs go to" (#4581): one folder for every
// run, PixlStash's own until chosen, and a folder this computer cannot use
// says so with the way out.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

const { getTrainingOutputFolder, setTrainingOutputFolder } = vi.hoisted(() => ({
  getTrainingOutputFolder: vi.fn(),
  setTrainingOutputFolder: vi.fn(),
}));
vi.mock("../../api/training", async (importOriginal) => ({
  ...(await importOriginal()),
  getTrainingOutputFolder,
  setTrainingOutputFolder,
}));

import TrainingOutputSection from "./TrainingOutputSection.vue";

const DEFAULT = "/home/me/.pixlstash/trained-loras";

function answer(over = {}) {
  return {
    path: DEFAULT,
    chosen: false,
    is_default: true,
    default_path: DEFAULT,
    problem: null,
    ...over,
  };
}

function mountSection() {
  return mount(TrainingOutputSection, {
    global: {
      stubs: {
        FolderBrowser: {
          name: "FolderBrowser",
          props: ["open"],
          emits: ["select", "close"],
          template: "<div data-testid='browser' :data-open='open' />",
        },
      },
    },
  });
}

beforeEach(() => vi.clearAllMocks());

describe("TrainingOutputSection", () => {
  it("names the folder and changes it through the folder browser", async () => {
    getTrainingOutputFolder.mockResolvedValue(answer());
    setTrainingOutputFolder.mockResolvedValue(
      answer({ path: "/home/me/loras", is_default: false, chosen: true }),
    );
    const wrapper = mountSection();
    await flushPromises();
    expect(wrapper.find('[data-testid="training-output-path"]').text()).toBe(DEFAULT);
    expect(wrapper.find('[data-testid="training-output-problem"]').exists()).toBe(false);
    await wrapper.find('[data-testid="training-output-change"]').trigger("click");
    expect(wrapper.find('[data-testid="browser"]').attributes("data-open")).toBe("true");
    wrapper.findComponent({ name: "FolderBrowser" }).vm.$emit("select", "/home/me/loras");
    await flushPromises();
    expect(setTrainingOutputFolder).toHaveBeenCalledWith("/home/me/loras");
    expect(wrapper.find('[data-testid="training-output-path"]').text()).toBe(
      "/home/me/loras",
    );
  });

  it("says a folder this computer cannot use, and offers PixlStash's own", async () => {
    getTrainingOutputFolder.mockResolvedValue(
      answer({
        path: "/home/me/elsewhere/output",
        chosen: true,
        is_default: false,
        problem: "This folder can't be used on this computer: a system location.",
      }),
    );
    setTrainingOutputFolder.mockResolvedValue(answer({ chosen: true }));
    const wrapper = mountSection();
    await flushPromises();
    const problem = wrapper.find('[data-testid="training-output-problem"]');
    expect(problem.text()).toContain("can't be used on this computer");
    expect(wrapper.find('[data-testid="training-output-change"]').text()).toBe(
      "Choose another…",
    );
    await wrapper.find('[data-testid="training-output-default"]').trigger("click");
    await flushPromises();
    expect(setTrainingOutputFolder).toHaveBeenCalledWith(null);
    expect(wrapper.find('[data-testid="training-output-problem"]').exists()).toBe(false);
  });
});
