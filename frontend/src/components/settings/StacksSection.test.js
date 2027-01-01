// Settings › Stacks (#3318): the default order a new stack is sorted in.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";

vi.mock("../../api/config", () => ({
  getUserConfig: vi.fn(),
  patchUserConfig: vi.fn().mockResolvedValue({}),
}));

import { getUserConfig, patchUserConfig } from "../../api/config";
import StacksSection from "./StacksSection.vue";

const DEFAULT = ["favourite", "stars", "smart_score", "resolution", "newest"];

function mountSection() {
  return mount(StacksSection, {
    props: { open: true },
    global: { stubs: { VIcon: true, "v-icon": true } },
  });
}

const labels = (w) => w.findAll(".sc-label").map((n) => n.text());

describe("StacksSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getUserConfig.mockResolvedValue({ stack_cover_order: DEFAULT });
  });

  it("shows the stored order and saves a move", async () => {
    getUserConfig.mockResolvedValue({
      stack_cover_order: ["stars", "favourite", "smart_score", "resolution", "oldest"],
    });
    const w = mountSection();
    await flushPromises();
    expect(labels(w)).toEqual([
      "Star rating",
      "Favourite",
      "Smart score",
      "Highest resolution",
      "Date",
    ]);
    await w.find('[aria-label="Move Favourite up"]').trigger("click");
    await flushPromises();
    expect(patchUserConfig).toHaveBeenCalledWith({
      stack_cover_order: ["favourite", "stars", "smart_score", "resolution", "oldest"],
    });
    expect(labels(w)[0]).toBe("Favourite");
  });

  it("puts the order back when the save is refused", async () => {
    patchUserConfig.mockRejectedValueOnce(new Error("refused"));
    const w = mountSection();
    await flushPromises();
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    await flushPromises();
    expect(labels(w)[0]).toBe("Favourite");
    expect(w.find("[role=alert]").exists()).toBe(true);
  });

  it("does not save over a newer order while it reads again", async () => {
    const w = mountSection();
    await flushPromises();
    let resolveLoad;
    getUserConfig.mockReturnValue(new Promise((r) => (resolveLoad = r)));
    await w.setProps({ open: false });
    await w.setProps({ open: true });
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    await flushPromises();
    expect(patchUserConfig).not.toHaveBeenCalled();

    const stored = ["newest", "stars", "favourite", "smart_score", "resolution"];
    resolveLoad({ stack_cover_order: stored });
    await flushPromises();
    expect(labels(w)[0]).toBe("Date");
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    await flushPromises();
    expect(patchUserConfig).toHaveBeenCalledWith({
      stack_cover_order: ["stars", "newest", "favourite", "smart_score", "resolution"],
    });
  });

  it("does not keep an old order editable when a later read fails", async () => {
    const w = mountSection();
    await flushPromises();
    getUserConfig.mockRejectedValueOnce(new Error("offline"));
    await w.setProps({ open: false });
    await w.setProps({ open: true });
    await flushPromises();
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    await flushPromises();
    expect(patchUserConfig).not.toHaveBeenCalled();
    expect(w.find("[role=alert]").text()).toContain("Couldn't read");
  });

  it("does not save over an order it could not read", async () => {
    getUserConfig.mockRejectedValueOnce(new Error("offline"));
    const w = mountSection();
    await flushPromises();
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    await flushPromises();
    expect(patchUserConfig).not.toHaveBeenCalled();
    expect(w.find("[role=alert]").text()).toContain("Couldn't read");

    const stored = ["newest", "stars", "favourite", "smart_score", "resolution"];
    getUserConfig.mockResolvedValue({ stack_cover_order: stored });
    await w.setProps({ open: false });
    await w.setProps({ open: true });
    await flushPromises();
    expect(w.find("[role=alert]").exists()).toBe(false);
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    await flushPromises();
    expect(patchUserConfig).toHaveBeenCalledWith({
      stack_cover_order: ["stars", "newest", "favourite", "smart_score", "resolution"],
    });
  });

  it("disables the date direction while a save runs", async () => {
    let finishSave;
    patchUserConfig.mockReturnValueOnce(new Promise((r) => (finishSave = r)));
    const w = mountSection();
    await flushPromises();
    const dateButtons = () => w.findAll(".sc-date button");
    expect(dateButtons().every((b) => !b.attributes("disabled"))).toBe(true);
    await w.find('[aria-label="Move Star rating up"]').trigger("click");
    expect(dateButtons().length).toBe(2);
    expect(dateButtons().every((b) => b.attributes("disabled") !== undefined)).toBe(
      true,
    );
    finishSave({});
    await flushPromises();
    expect(dateButtons().every((b) => !b.attributes("disabled"))).toBe(true);
  });
});
