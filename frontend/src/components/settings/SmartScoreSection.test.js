// The Penalised Tags list in Settings › Smart score. Every save sends the
// whole list, so an edit must start from the stored list: the one the edit
// before it, or another window, left.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { template: "<i><slot /></i>" },
  VSwitch: { props: ["modelValue"], template: "<input />" },
}));
vi.mock("../../api/config", () => ({
  getUserConfig: vi.fn(),
  patchUserConfig: vi.fn(),
}));

import { VSwitch } from "vuetify/components";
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

function config(penalised, { hidden = [], apply = false } = {}) {
  return {
    smart_score_penalised_tags: penalised,
    hidden_tags: hidden,
    apply_tag_filter: apply,
  };
}

let pinia;

function mountSection() {
  return mount(SmartScoreSection, {
    props: { open: true },
    global: {
      plugins: [pinia],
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

function hiddenLabels(wrapper) {
  return wrapper
    .find(".smart-score__capped")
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
  pinia = createPinia();
  setActivePinia(pinia);
});

describe("SmartScoreSection: Penalised Tags edits", () => {
  it("a second quick removal sends the list the first one left", async () => {
    let stored = { "test-a": 3, "test-b": 4, "test-c": 2 };
    getUserConfig.mockImplementation(async () => config({ ...stored }));
    const wrapper = mountSection();
    await flushPromises();
    const first = deferred();
    patchUserConfig.mockReturnValueOnce(first.promise).mockResolvedValue({});

    await removeButton(wrapper, "test-a").trigger("click");
    await removeButton(wrapper, "test-b").trigger("click");
    stored = { "test-b": 4, "test-c": 2 };
    first.resolve({});
    await flushPromises();

    expect(savedLists()).toEqual([
      { "test-b": 4, "test-c": 2 },
      { "test-c": 2 },
    ]);
    expect(labels(wrapper)).toEqual(["test-c"]);
  });

  it("keeps what another window saved since the lists were read", async () => {
    getUserConfig.mockResolvedValueOnce(
      config({ "test-a": 3 }, { hidden: ["test-h"] }),
    );
    patchUserConfig.mockResolvedValue({});
    const wrapper = mountSection();
    await flushPromises();
    getUserConfig.mockResolvedValue(
      config({ "test-a": 3, "test-b": 5 }, { hidden: ["test-h", "test-i"] }),
    );

    await removeButton(wrapper, "test-a").trigger("click");
    await flushPromises();
    await removeButton(wrapper, "test-h").trigger("click");
    await flushPromises();

    expect(patchUserConfig.mock.calls.map(([partial]) => partial)).toEqual([
      { smart_score_penalised_tags: { "test-b": 5 } },
      { hidden_tags: ["test-i"] },
    ]);
  });

  it("a tag added while the list loads joins the loaded list", async () => {
    const read = deferred();
    getUserConfig.mockReturnValue(read.promise);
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

  it("a tag added after a failed read joins the stored list", async () => {
    getUserConfig
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(config({ "test-a": 3 }, { hidden: ["test-h"] }));
    patchUserConfig.mockResolvedValue({});
    const wrapper = mountSection();
    await flushPromises();

    const [penalised, hidden] = wrapper.findAllComponents(SettingsAddTagRow);
    penalised.vm.$emit("update:modelValue", "test-x");
    penalised.vm.$emit("add");
    await flushPromises();
    hidden.vm.$emit("update:modelValue", "test-y");
    hidden.vm.$emit("add");
    await flushPromises();

    expect(patchUserConfig.mock.calls.map(([partial]) => partial)).toEqual([
      { smart_score_penalised_tags: { "test-a": 3, "test-x": 3 } },
      { hidden_tags: ["test-h", "test-y"] },
    ]);
  });

  it("saves nothing, and keeps the typed tags, while the lists cannot be read", async () => {
    getUserConfig.mockRejectedValue(new Error("offline"));
    const wrapper = mountSection();
    await flushPromises();

    const rows = wrapper.findAllComponents(SettingsAddTagRow);
    for (const row of rows) {
      row.vm.$emit("update:modelValue", "test-x");
      row.vm.$emit("add");
      await flushPromises();
    }
    expect(rows.map((row) => row.props("modelValue"))).toEqual([
      "test-x",
      "test-x",
    ]);
    expect(patchUserConfig).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("Failed to load smart score settings.");
    expect(wrapper.text()).toContain("Failed to load the tag filter.");
  });

  it("a removal still saving when the pane closes is read back on reopen", async () => {
    let stored = { "test-a": 3, "test-b": 4 };
    getUserConfig.mockImplementation(async () => config({ ...stored }));
    const save = deferred();
    patchUserConfig.mockImplementationOnce(async (partial) => {
      await save.promise;
      stored = partial.smart_score_penalised_tags;
      return {};
    });
    const closing = mountSection();
    await flushPromises();

    await removeButton(closing, "test-a").trigger("click");
    closing.unmount();
    const reopened = mountSection();
    await flushPromises();
    save.resolve();
    await flushPromises();

    expect(labels(reopened)).toEqual(["test-b"]);
  });

  it("a hidden tag removal still saving when the pane closes is read back on reopen", async () => {
    let stored = ["test-h1", "test-h2"];
    getUserConfig.mockImplementation(async () =>
      config({}, { hidden: [...stored] }),
    );
    const save = deferred();
    patchUserConfig.mockImplementationOnce(async (partial) => {
      await save.promise;
      stored = partial.hidden_tags;
      return {};
    });
    const closing = mountSection();
    await flushPromises();

    await removeButton(closing, "test-h1").trigger("click");
    closing.unmount();
    const reopened = mountSection();
    await flushPromises();
    save.resolve();
    await flushPromises();

    expect(hiddenLabels(reopened)).toEqual(["test-h2"]);
  });

  it("the apply switch still saving when the pane closes is read back on reopen", async () => {
    let stored = false;
    getUserConfig.mockImplementation(async () =>
      config({}, { apply: stored }),
    );
    const save = deferred();
    patchUserConfig.mockImplementationOnce(async (partial) => {
      await save.promise;
      stored = partial.apply_tag_filter;
      return {};
    });
    const closing = mountSection();
    await flushPromises();

    closing.findComponent(VSwitch).vm.$emit("update:modelValue", true);
    closing.unmount();
    const reopened = mountSection();
    await flushPromises();
    save.resolve();
    await flushPromises();

    expect(reopened.findComponent(VSwitch).props("modelValue")).toBe(true);
  });
});
