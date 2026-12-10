// The Penalised Tags list in Settings › Smart score. Every save sends the
// whole list, so quick edits must each start from the list the one before
// them left.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { template: "<i><slot /></i>" },
  VSwitch: { template: "<input />" },
}));
vi.mock("../../api/config", () => ({
  getUserConfig: vi.fn(),
  patchUserConfig: vi.fn(),
}));

import { getUserConfig, patchUserConfig } from "../../api/config";
import SettingsAddTagRow from "./SettingsAddTagRow.vue";
import SmartScoreSection from "./SmartScoreSection.vue";

function deferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function config(penalised) {
  return {
    smart_score_penalised_tags: penalised,
    hidden_tags: [],
    apply_tag_filter: false,
  };
}

function mountSection() {
  return mount(SmartScoreSection, {
    props: { open: true },
    global: {
      plugins: [createPinia()],
      stubs: { AppSelect: true, Tooltip: true },
    },
  });
}

function labels(wrapper) {
  return wrapper
    .find(".smart-score__grow")
    .findAll(".s-chip__label")
    .map((node) => node.text());
}

function removeButton(wrapper, tag) {
  return wrapper
    .findAll(".s-chip")
    .find((node) => node.find(".s-chip__label").text() === tag)
    .find(".s-chip__remove");
}

function savedLists() {
  return patchUserConfig.mock.calls.map(
    ([partial]) => partial.smart_score_penalised_tags,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  getUserConfig.mockReset();
  patchUserConfig.mockReset();
  setActivePinia(createPinia());
});

describe("SmartScoreSection: Penalised Tags edits", () => {
  it("a second quick removal sends the list the first one left", async () => {
    getUserConfig.mockResolvedValueOnce(
      config({ "test-a": 3, "test-b": 4, "test-c": 2 }),
    );
    const wrapper = mountSection();
    await flushPromises();
    const first = deferred();
    patchUserConfig.mockReturnValueOnce(first.promise).mockResolvedValue({});

    await removeButton(wrapper, "test-a").trigger("click");
    await removeButton(wrapper, "test-b").trigger("click");
    first.resolve({});
    await flushPromises();

    expect(savedLists()).toEqual([
      { "test-b": 4, "test-c": 2 },
      { "test-c": 2 },
    ]);
    expect(labels(wrapper)).toEqual(["test-c"]);
  });

  it("a tag added while the list loads joins the loaded list", async () => {
    const read = deferred();
    getUserConfig.mockReturnValueOnce(read.promise);
    patchUserConfig.mockResolvedValue({});
    const wrapper = mountSection();
    await flushPromises();

    const addRow = wrapper.findAllComponents(SettingsAddTagRow)[0];
    addRow.vm.$emit("update:modelValue", "test-x");
    addRow.vm.$emit("add");
    read.resolve(config({ "test-a": 3, "test-b": 4 }));
    await flushPromises();

    expect(savedLists()).toEqual([{ "test-a": 3, "test-b": 4, "test-x": 3 }]);
    expect(labels(wrapper)).toEqual(["test-a", "test-b", "test-x"]);
  });
});
