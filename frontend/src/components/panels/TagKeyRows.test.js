// The rows for the tags of the lightbox's Q and R in the tag panel (#3898).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const patchUserConfig = vi.fn();
vi.mock("../../api/config", () => ({
  patchUserConfig: (...a) => patchUserConfig(...a),
}));

import TagKeyRows from "./TagKeyRows.vue";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";

enableAutoUnmount(afterEach);

const LIBRARY = [
  { tag: "portrait", count: 96 },
  { tag: "portfolio", count: 214 },
  { tag: "bird", count: 900 },
];

const flush = () => new Promise((r) => setTimeout(r, 0));

async function mountRows(tags, props = {}) {
  if (tags) useUserPrefsStore().hydrateTagShortcuts({ tag_shortcuts: tags });
  const wrapper = mount(TagKeyRows, {
    props: {
      pictureId: 7,
      applied: ["bird", "Portfolio"],
      own: ["bird", "Portfolio"],
      library: LIBRARY,
      ...props,
    },
    global: { stubs: { "v-icon": true, Tooltip: true } },
    attachTo: document.body,
  });
  await flush();
  return wrapper;
}

const assign = (w) => w.findAll(".tag-keys__assign kbd").map((k) => k.text());
const rows = (w) =>
  w.findAll(".tag-keys__switch").map((b) => [
    b.text(),
    b.attributes("aria-checked"),
  ]);
const offered = (w) =>
  w.findAll(".tag-keys__chip").map((c) => c.find("span").text());

beforeEach(() => {
  setActivePinia(createPinia());
  patchUserConfig.mockReset().mockResolvedValue({});
});

describe("TagKeyRows", () => {
  it("shows nothing until the saved tags are loaded", async () => {
    const wrapper = await mountRows(null);
    expect(wrapper.find("button").exists()).toBe(false);
  });

  it("gives a key with a tag a row, and one without a button", async () => {
    const wrapper = await mountRows(["portfolio", ""]);
    expect(rows(wrapper)).toEqual([["portfolio", "true"]]);
    expect(assign(wrapper)).toEqual(["R"]);
    useUserPrefsStore().hydrateTagShortcuts({ tag_shortcuts: ["portfolio", "x"] });
    await flush();
    expect(rows(wrapper)).toEqual([
      ["portfolio", "true"],
      ["x", "false"],
    ]);
    expect(wrapper.find(".tag-keys__assign").exists()).toBe(false);
  });

  it("ticks a key on the form the server stored its tag in", async () => {
    // The server stores "long_hair" as "long hair".
    const wrapper = await mountRows(["long_hair", "tag"], {
      applied: ["bird", "long hair", "__tag"],
      library: [...LIBRARY, { tag: "long hair", count: 40 }],
    });
    expect(rows(wrapper)).toEqual([
      ["long_hair", "true"],
      ["tag", "false"],
    ]);
    await wrapper.find(".tag-keys__edit").trigger("click");
    await wrapper.find(".tag-keys__input").setValue("long_h");
    expect(offered(wrapper)).toEqual(["long hair"]);
  });

  it("shows a key's tags together, ticked only when the picture has them all", async () => {
    const wrapper = await mountRows([["bird", "portfolio"], ["bird", "zebra"]]);
    expect(rows(wrapper)).toEqual([
      ["bird, portfolio", "true"],
      ["bird, zebra", "false"],
    ]);
    await wrapper.findAll(".tag-keys__switch")[1].trigger("click");
    expect(wrapper.emitted("toggle")).toEqual([
      [{ tag: ["bird", "zebra"], pictureId: 7 }],
    ]);
    // The field picks one tag: it starts empty rather than joining them.
    await wrapper.findAll(".tag-keys__edit")[0].trigger("click");
    await flush();
    expect(wrapper.find(".tag-keys__input").element.value).toBe("");
  });

  it("asks before one typed tag replaces a key's several", async () => {
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      const wrapper = await mountRows([["bird", "coat"], ["x"]]);
      await wrapper.findAll(".tag-keys__edit")[0].trigger("click");
      await flush();
      const input = wrapper.find(".tag-keys__input");
      await input.setValue("rain");
      await input.trigger("keydown", { key: "Enter" });
      await flush();
      expect(ask).toHaveBeenCalledTimes(1);
      expect(ask.mock.calls[0][0]).toContain("“bird”, “coat”");
      expect(patchUserConfig).not.toHaveBeenCalled();
      expect(wrapper.find(".tag-keys__input").exists()).toBe(true);
      ask.mockReturnValue(true);
      await input.trigger("keydown", { key: "Enter" });
      await flush();
      expect(patchUserConfig).toHaveBeenCalledWith({ tag_shortcuts: [["rain"], ["x"]] });

      // A key with one tag changes without a question.
      ask.mockClear();
      await wrapper.findAll(".tag-keys__edit")[1].trigger("click");
      await flush();
      await wrapper.find(".tag-keys__input").setValue("y");
      await wrapper.find(".tag-keys__input").trigger("keydown", { key: "Enter" });
      await flush();
      expect(ask).not.toHaveBeenCalled();
    } finally {
      ask.mockRestore();
    }
  });

  it("puts Assign aside while a tag is typed", async () => {
    const wrapper = await mountRows(["", ""], { typing: true });
    expect(assign(wrapper)).toEqual([]);
    await wrapper.setProps({ typing: false });
    expect(assign(wrapper)).toEqual(["Q", "R"]);
  });

  it("only sets the key when it was asked for with Assign", async () => {
    const wrapper = await mountRows(["", ""]);
    await wrapper.find(".tag-keys__assign-key").trigger("click");
    await flush();
    const input = wrapper.find(".tag-keys__input");
    expect(document.activeElement).toBe(input.element);
    await input.setValue(" portfolio ");
    await input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(patchUserConfig).toHaveBeenCalledWith({
      tag_shortcuts: [["portfolio"], []],
    });
    expect(rows(wrapper)).toEqual([["portfolio", "true"]]);
    expect(wrapper.emitted("toggle")).toBeUndefined();
  });

  it("also tags the picture the key was pressed on", async () => {
    const wrapper = await mountRows(["", ""]);
    await wrapper.vm.choose(1, 7);
    await wrapper.find(".tag-keys__input").setValue("retouch");
    await wrapper.find(".tag-keys__input").trigger("keydown", { key: "Enter" });
    await flush();
    expect(wrapper.emitted("toggle")).toEqual([
      [{ tag: "retouch", pictureId: 7, addOnly: true }],
    ]);
  });

  it("tags nothing when the key could not be saved", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    patchUserConfig.mockRejectedValue(new Error("400"));
    const wrapper = await mountRows(["", ""]);
    await wrapper.vm.choose(0, 7);
    await wrapper.find(".tag-keys__input").setValue("__tag");
    await wrapper.find(".tag-keys__input").trigger("keydown", { key: "Enter" });
    await flush();
    expect(wrapper.emitted("toggle")).toBeUndefined();
    expect(rows(wrapper)).toEqual([]);
  });

  it("offers the picture's tags and the most used, then completions", async () => {
    const wrapper = await mountRows(["", ""]);
    await wrapper.vm.choose(0);
    expect(offered(wrapper)).toEqual(["bird", "Portfolio", "portrait"]);
    const input = wrapper.find(".tag-keys__input");
    await input.setValue("por");
    expect(offered(wrapper)).toEqual(["portfolio", "portrait"]);
    // Tab completes and saves nothing.
    await input.trigger("keydown", { key: "Tab" });
    expect(input.element.value).toBe("portfolio");
    expect(patchUserConfig).not.toHaveBeenCalled();
    await input.setValue("zebra");
    expect(wrapper.text()).toContain("New tag");
  });

  it("Escape closes the field and goes no further", async () => {
    const wrapper = await mountRows(["portfolio", ""]);
    const seen = vi.fn();
    window.addEventListener("keydown", seen);
    await wrapper.find(".tag-keys__edit").trigger("click");
    await flush();
    await wrapper.find(".tag-keys__input").trigger("keydown", { key: "Escape" });
    window.removeEventListener("keydown", seen);
    expect(seen).not.toHaveBeenCalled();
    expect(rows(wrapper)).toEqual([["portfolio", "true"]]);
  });

  it("Clear empties the key", async () => {
    const wrapper = await mountRows(["portfolio", "x"]);
    await wrapper.find(".tag-keys__edit").trigger("click");
    await wrapper.find(".tag-keys__clear").trigger("click");
    await flush();
    expect(patchUserConfig).toHaveBeenCalledWith({ tag_shortcuts: [[], ["x"]] });
    expect(assign(wrapper)).toEqual(["Q"]);
  });

  it("drops the question when another picture opens", async () => {
    const wrapper = await mountRows(["", ""]);
    await wrapper.vm.choose(0, 7);
    await wrapper.setProps({ pictureId: 8 });
    expect(wrapper.find(".tag-keys__input").exists()).toBe(false);
  });

  it("shows the tick on a locked picture and does not switch", async () => {
    const wrapper = await mountRows(["portfolio", ""], { locked: true });
    expect(rows(wrapper)).toEqual([["portfolio", "true"]]);
    expect(assign(wrapper)).toEqual([]);
    await wrapper.find(".tag-keys__switch").trigger("click");
    expect(wrapper.emitted("toggle")).toBeUndefined();
  });
});
