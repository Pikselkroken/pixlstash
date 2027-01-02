// The tag field and chips of the grid's rail and of a review card: T's
// field, Enter on all, coverage tinted on several and confidence on one,
// anomalies first, the long tail folded, and the verbs the tag dialog had.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const bulkFetchTags = vi.fn();
const listTagPredictions = vi.fn();
const addPictureTag = vi.fn(async () => ({}));
const bulkAddTag = vi.fn(async () => ({}));
const bulkRemoveTag = vi.fn(async () => ({}));
const confirmTagPrediction = vi.fn(async () => ({}));
const fetchTagSummary = vi.fn();
const rejectTagPrediction = vi.fn(async () => ({}));
const patchUserConfig = vi.fn(async () => ({}));
vi.mock("../../api/tags", () => ({
  bulkFetchTags: (...a) => bulkFetchTags(...a),
  listTagPredictions: (...a) => listTagPredictions(...a),
  addPictureTag: (...a) => addPictureTag(...a),
  bulkAddTag: (...a) => bulkAddTag(...a),
  bulkRemoveTag: (...a) => bulkRemoveTag(...a),
  confirmTagPrediction: (...a) => confirmTagPrediction(...a),
  rejectTagPrediction: (...a) => rejectTagPrediction(...a),
  fetchTagSummary: (...a) => fetchTagSummary(...a),
  listTags: vi.fn(async () => [
    { tag: "filing cabinet", count: 3 },
    { tag: "film grain", count: 412 },
    { tag: "rain", count: 9 },
    // Another tag that differs only in case: the drop label must not mix
    // their counts ("rain" stays on 9 pictures).
    { tag: "Rain", count: 77 },
  ]),
}));
vi.mock("../../api/config", () => ({
  getUserConfig: vi.fn(async () => ({
    smart_score_penalised_tags: ["watermark", "red flag"],
  })),
  patchUserConfig: (...a) => patchUserConfig(...a),
}));
vi.mock("../../api/users", () => ({ getPenalisedTags: vi.fn() }));
vi.mock("../../api/taggers", () => ({ listTaggers: vi.fn(async () => ({})) }));
vi.mock("../../api/pictures", () => ({ resetPicturesTags: vi.fn() }));
// No groups unless a test files some: the rail is a plain list by default.
const getTagGroups = vi.fn(async () => ({ groups: [], tags: {} }));
const createTagGroup = vi.fn();
const assignTagsToGroup = vi.fn(async () => ({ groups: [], tags: {} }));
vi.mock("../../api/tagGroups", () => ({
  getTagGroups: (...a) => getTagGroups(...a),
  createTagGroup: (...a) => createTagGroup(...a),
  reorderTagGroups: vi.fn(),
  assignTagsToGroup: (...a) => assignTagsToGroup(...a),
}));

import RailTags from "./RailTags.vue";
import { listTags } from "../../api/tags";
import { getUserConfig } from "../../api/config";
import { notifySessionReset, sessionContext } from "../../utils/apiClient";
import { useTagClipboardStore } from "../../stores/useTagClipboardStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "../../composables/useConfirm";
import { useOperationStore } from "../../stores/useOperationStore";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useWsStore } from "../../stores/useWsStore";

enableAutoUnmount(afterEach);

const STUBS = {
  "v-icon": true,
  "v-menu": true,
  Tooltip: { props: ["text"], template: '<span class="tip" :data-text="text" />' },
};

async function flush() {
  for (let i = 0; i < 4; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

async function mountTags(ids, props = {}) {
  const wrapper = mount(RailTags, {
    props: { ids, ...props },
    global: { stubs: STUBS },
    attachTo: document.body,
  });
  // Several wait out the settle; one reads at once.
  if (ids.length > 1) await new Promise((r) => setTimeout(r, 260));
  await flush();
  return wrapper;
}

const chip = (wrapper, name) => wrapper.find(`.rail-chip[data-tag="${name}"]`);
const tint = (wrapper, name) =>
  Number(chip(wrapper, name).attributes("style").match(/--tint:\s*([\d.]+)/)[1]);

beforeEach(() => {
  setActivePinia(createPinia());
  for (const fn of [
    addPictureTag,
    bulkAddTag,
    bulkRemoveTag,
    confirmTagPrediction,
    rejectTagPrediction,
  ]) {
    // Reset, not cleared: a test that swaps in its own implementation
    // cannot leave it to the next one even when it fails half-way.
    fn.mockReset().mockResolvedValue({});
  }
  listTagPredictions.mockReset().mockResolvedValue({
    tag_predictions: [],
    meta: {},
  });
});

describe("several pictures' tags", () => {
  beforeEach(() => {
    bulkFetchTags.mockReset().mockResolvedValue([
      { id: 1, tags: [{ id: 11, tag: "man" }, { id: 12, tag: "photo" }, { id: 13, tag: "desk" }] },
      { id: 2, tags: [{ id: 21, tag: "man" }, { id: 22, tag: "photo" }] },
      { id: 3, tags: [{ id: 31, tag: "man" }, { id: 32, tag: "watermark" }] },
    ]);
  });

  it("tint by coverage, anomalies first, and fold the one-picture tail", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    const names = () =>
      wrapper.findAll(".rail-tags__chips .rail-chip").map((c) => c.attributes("data-tag"));
    expect(names()).toEqual(["watermark", "man", "photo"]);
    expect(chip(wrapper, "watermark").classes()).toContain("rail-chip--anomaly");
    expect(tint(wrapper, "man")).toBe(1);
    expect(tint(wrapper, "photo")).toBeCloseTo(2 / 3);
    expect(chip(wrapper, "man").find(".tip").attributes("data-text")).toBe("On all 3");

    const more = wrapper.find(".rail-tags__more");
    expect(more.text()).toBe("+ 1 more on one picture");
    await more.trigger("click");
    expect(names()).toEqual(["watermark", "man", "photo", "desk"]);
  });

  it("add a part-tinted tag to the rest on a click; × removes and rejects it on all", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    await chip(wrapper, "photo").find(".rail-chip__label").trigger("click");
    await flush();
    expect(bulkAddTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[3], "photo"],
    ]);
    // A tag on all of them has nothing to add: its click selects it.
    const man = chip(wrapper, "man").find(".rail-chip__label");
    expect(man.attributes("aria-label")).toBeUndefined();
    expect(man.attributes("aria-pressed")).toBe("false");

    await chip(wrapper, "man").find(".rail-chip__x").trigger("click");
    await flush();
    // One request for the whole selection; the server records the reject.
    expect(bulkRemoveTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[1, 2, 3], "man"],
    ]);
    expect(bulkRemoveTag.mock.calls[0][2].batchId).toEqual(expect.any(String));
    expect(rejectTagPrediction).not.toHaveBeenCalled();
  });

  it("take the next tag while the last is still being written", async () => {
    let finish;
    bulkAddTag.mockImplementation(() => new Promise((r) => (finish = r)));
    const wrapper = await mountTags([1, 2, 3]);
    const input = wrapper.find(".rail-tags__input");
    await input.setValue("rain");
    await input.trigger("keydown", { key: "Enter" });
    expect(input.element.value).toBe("");
    await input.setValue("se");
    finish({});
    await flush();
    expect(input.element.value).toBe("se");
  });

  it("say who gets a typed tag, and complete it from the library", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("fil");
    await flush();
    expect(wrapper.find(".rail-tags__to").text()).toBe("to all 3");
    const options = wrapper.findAll('[role="option"]');
    expect(options.map((o) => o.text())).toEqual([
      "film grain412Tab",
      "filing cabinet3",
    ]);
    // The Tab keycap follows the arrowed completion, and back to the first.
    const tabbed = () =>
      wrapper.findAll('[role="option"]').map((o) => o.find("kbd").exists());
    await input.trigger("keydown", { key: "ArrowDown" });
    await input.trigger("keydown", { key: "ArrowDown" });
    expect(tabbed()).toEqual([false, true]);
    await input.trigger("keydown", { key: "Tab" });
    expect(input.element.value).toBe("filing cabinet");
    await input.setValue("fil");
    await flush();
    await input.trigger("keydown", { key: "ArrowDown" });
    await input.trigger("keydown", { key: "ArrowUp" });
    await input.trigger("keydown", { key: "ArrowUp" });
    expect(tabbed()).toEqual([true, false]);
    // Tab completes and writes nothing; Enter then adds it to all.
    await input.trigger("keydown", { key: "Tab" });
    expect(input.element.value).toBe("film grain");
    expect(bulkAddTag).not.toHaveBeenCalled();
    await input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(bulkAddTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[1, 2, 3], "film grain"],
    ]);
    expect(document.activeElement).toBe(input.element);
  });

  it("complete a tag typed with an underscore to the stored spelling", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("Film_G");
    await flush();
    const options = wrapper.findAll('[role="option"]');
    expect(options.map((o) => o.text())).toEqual(["film grain412Tab"]);
  });

  it("leave an input method's Tab to it", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("fil");
    await flush();
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await input.trigger("keydown", { key: "Tab", ...init });
      expect(input.element.value).toBe("fil");
    }
  });

  it("leave the arrows of an input method's composition to it", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("fil");
    await flush();
    // The Tab keycap marks the completion the arrows are on.
    const tabbed = () =>
      wrapper.findAll('[role="option"]').map((o) => o.find("kbd").exists());
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await input.trigger("keydown", { key: "ArrowDown", ...init });
      await input.trigger("keydown", { key: "ArrowDown", ...init });
      expect(tabbed()).toEqual([true, false]);
    }
    await input.trigger("keydown", { key: "ArrowDown" });
    await input.trigger("keydown", { key: "ArrowDown" });
    expect(tabbed()).toEqual([false, true]);

    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await input.trigger("keydown", { key: "ArrowUp", ...init });
      expect(tabbed()).toEqual([false, true]);
    }
    await input.trigger("keydown", { key: "ArrowUp" });
    expect(tabbed()).toEqual([true, false]);
  });

  it("take Esc a layer at a time: the completions, then the field", async () => {
    const wrapper = await mountTags([1, 2, 3]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("fil");
    await flush();
    const grid = vi.fn();
    window.addEventListener("keydown", grid);
    try {
      await input.trigger("keydown", { key: "Escape" });
      expect(wrapper.find('[role="listbox"]').exists()).toBe(false);
      expect(wrapper.emitted("leave")).toBeUndefined();
      await input.trigger("keydown", { key: "Escape" });
      expect(wrapper.emitted("leave")).toHaveLength(1);
      expect(document.activeElement).not.toBe(input.element);
      // Neither press reached the grid, whose Esc clears the selection.
      expect(grid).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", grid);
    }
  });

  it("paste the copied tags on all of them", async () => {
    const clipboard = useTagClipboardStore();
    clipboard.clipboardTags = ["rain", "sea"];
    const paste = vi
      .spyOn(clipboard, "pasteClipboard")
      .mockResolvedValue({ pictureIds: [1, 2, 3] });
    const wrapper = await mountTags([1, 2, 3]);
    await wrapper.find('[aria-label="Paste 2 tags on all 3"]').trigger("click");
    await flush();
    expect(paste).toHaveBeenCalledWith([1, 2, 3]);
    expect(wrapper.emitted("tags-applied")[0][0]).toMatchObject({
      pictureIds: [1, 2, 3],
    });
  });
});

describe("one picture's tags", () => {
  beforeEach(() => {
    bulkFetchTags.mockReset().mockResolvedValue([
      { id: 5, tags: [{ id: 51, tag: "desk" }, { id: 52, tag: "photo" }, { id: 53, tag: "mine" }] },
    ]);
    listTagPredictions.mockResolvedValue({
      tag_predictions: [
        { tag: "photo", confidence: 0.9, status: "ACCEPTED", model_version: "t" },
        { tag: "desk", confidence: 0.4, status: "ACCEPTED", model_version: "t" },
        { tag: "mine", confidence: 1, status: "ACCEPTED", model_version: "manual" },
        { tag: "woman", confidence: 0.22, status: "REJECTED", model_version: "t" },
      ],
      meta: {},
    });
  });

  it("tint by the tagger's confidence, surest first, a hand-added tag at full", async () => {
    const wrapper = await mountTags([5]);
    expect(listTagPredictions).toHaveBeenCalledWith(5, {
      signal: expect.any(AbortSignal),
    });
    const names = wrapper
      .findAll(".rail-tags__chips .rail-chip--conf")
      .map((c) => c.attributes("data-tag"));
    expect(names).toEqual(["mine", "photo", "desk"]);
    expect(tint(wrapper, "photo")).toBe(0.9);
    expect(tint(wrapper, "mine")).toBe(1);
    expect(chip(wrapper, "mine").find(".tip").attributes("data-text")).toBe(
      "Added by hand",
    );
    // Only the rejected are offered for accepting, with their confidence;
    // one under 25% waits behind a link.
    expect(wrapper.findAll(".rail-chip--quiet")).toHaveLength(0);
    const faint = wrapper.find(".rail-tags__rejected .rail-tags__more");
    expect(faint.text()).toBe("+ 1 under 25%");
    await faint.trigger("click");
    const rejected = wrapper.findAll(".rail-chip--quiet");
    expect(rejected.map((c) => c.attributes("data-tag"))).toEqual(["woman"]);
    expect(rejected[0].find(".rail-chip__n").text()).toBe("22%");
    expect(faint.text()).toBe("Hide those under 25%");
    await rejected[0].find(".rail-chip__x").trigger("click");
    await flush();
    expect(confirmTagPrediction.mock.calls[0].slice(0, 2)).toEqual([5, "woman"]);
  });

  it("drop the last picture's confidences when this one's read fails", async () => {
    const wrapper = await mountTags([5]);
    expect(tint(wrapper, "photo")).toBe(0.9);
    listTagPredictions.mockRejectedValue(new Error("offline"));
    await wrapper.setProps({ ids: [6] });
    await flush();
    expect(tint(wrapper, "photo")).toBe(1);
    expect(chip(wrapper, "photo").find(".tip").attributes("data-text")).toBe(
      "Added by hand",
    );
  });

  it("show an undo of this window's own tag edit", async () => {
    const wrapper = await mountTags([5]);
    expect(chip(wrapper, "desk").exists()).toBe(true);
    // Ctrl+Z took "desk" off again. The undo carries this window's origin,
    // and nothing in the rail re-reads for it but the socket's signal.
    bulkFetchTags.mockResolvedValue([
      { id: 5, tags: [{ id: 52, tag: "photo" }, { id: 53, tag: "mine" }] },
    ]);
    useWsStore().wsTagUpdate = { key: 1, pictureIds: [5], external: false };
    await new Promise((r) => setTimeout(r, 260));
    await flush();
    expect(chip(wrapper, "desk").exists()).toBe(false);
  });

  it("take T on a locked picture, so the next T still works", async () => {
    const sidebar = useSidebarStore();
    sidebar.tagFieldPending = true;
    await mountTags([5], { locked: true, takesTagKey: true });
    expect(sidebar.tagFieldPending).toBe(false);
  });

  it("are read-only on a locked picture", async () => {
    const wrapper = await mountTags([5], { locked: true, lockNote: "Locked" });
    expect(wrapper.find(".rail-tags__input").exists()).toBe(false);
    expect(wrapper.find(".rail-chip__x").exists()).toBe(false);
    expect(wrapper.findAll(".rail-chip--conf")).toHaveLength(3);
  });
});

describe("selecting tags", () => {
  beforeEach(() => {
    bulkFetchTags.mockReset().mockResolvedValue([
      { id: 5, tags: [{ id: 51, tag: "rain" }, { id: 52, tag: "coat" }, { id: 53, tag: "desk" }] },
    ]);
    listTagPredictions.mockResolvedValue({
      tag_predictions: [
        { tag: "umbrella", confidence: 0.6, status: "REJECTED", model_version: "t" },
      ],
      meta: {},
    });
  });

  const label = (wrapper, name) => chip(wrapper, name).find(".rail-chip__label");
  const selected = (wrapper) =>
    wrapper.findAll(".rail-chip--selected").map((c) => c.attributes("data-tag"));
  const bar = (wrapper) => wrapper.find(".rail-tags__selbar");
  const press = (key, init = {}, target = window) => {
    const event = new KeyboardEvent("keydown", {
      key,
      bubbles: true,
      cancelable: true,
      ...init,
    });
    target.dispatchEvent(event);
    return event;
  };

  it("a click selects a chip and a second deselects it; nothing is copied", async () => {
    const wrapper = await mountTags([5]);
    const store = useTagClipboardStore();
    await label(wrapper, "rain").trigger("click");
    expect(selected(wrapper)).toEqual(["rain"]);
    expect(label(wrapper, "rain").attributes("aria-pressed")).toBe("true");
    expect(bar(wrapper).text()).toContain("1 selected");
    await label(wrapper, "rain").trigger("click");
    expect(selected(wrapper)).toEqual([]);
    expect(bar(wrapper).exists()).toBe(false);
    expect(store.clipboardTags).toEqual([]);
  });

  it("Copy copies the selection, rejected chips too, in the order picked", async () => {
    const wrapper = await mountTags([5]);
    const store = useTagClipboardStore();
    await label(wrapper, "desk").trigger("click");
    await label(wrapper, "umbrella").trigger("click");
    await chip(wrapper, "rain").trigger("contextmenu");
    await bar(wrapper).find('[aria-label="Copy selected tags"]').trigger("click");
    expect(store.clipboardTags).toEqual(["desk", "umbrella", "rain"]);
    await bar(wrapper).find('[aria-label="Clear selection"]').trigger("click");
    expect(selected(wrapper)).toEqual([]);
  });

  it("Copy all rejected tags copies every rejected chip", async () => {
    const wrapper = await mountTags([5]);
    const store = useTagClipboardStore();
    await wrapper.find('[aria-label="Copy all rejected tags"]').trigger("click");
    expect(store.clipboardTags).toEqual(["umbrella"]);
  });

  it("the × of a selected chip removes the selection in one step, never a rejected chip", async () => {
    const wrapper = await mountTags([5]);
    for (const name of ["rain", "coat", "umbrella"]) {
      await label(wrapper, name).trigger("click");
    }
    await chip(wrapper, "rain").find(".rail-chip__x").trigger("mouseenter");
    expect(
      wrapper.findAll(".rail-chip--remove-hot").map((c) => c.attributes("data-tag")),
    ).toEqual(["coat", "rain"]);
    expect(chip(wrapper, "rain").find(".rail-chip__x").attributes("aria-label")).toBe(
      "Remove 2 selected tags (Del)",
    );
    await chip(wrapper, "rain").find(".rail-chip__x").trigger("click");
    await flush();
    expect(bulkRemoveTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[5], "coat"],
      [[5], "rain"],
    ]);
    const batches = new Set(
      bulkRemoveTag.mock.calls.map(([, , opts]) => opts?.batchId),
    );
    expect(batches.size).toBe(1);
  });

  it("removes every selected tag from the picture they were picked on, after a step to another", async () => {
    const wrapper = await mountTags([5]);
    for (const name of ["rain", "coat"]) await label(wrapper, name).trigger("click");
    const answers = [];
    bulkRemoveTag.mockImplementation(
      () => new Promise((resolve) => answers.push(resolve)),
    );
    press("Delete");
    await wrapper.setProps({ ids: [6] });
    while (answers.length) {
      answers.shift()({});
      await flush();
    }
    expect(bulkRemoveTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[5], "coat"],
      [[5], "rain"],
    ]);
  });

  it("the × of a chip outside the selection removes that chip alone", async () => {
    const wrapper = await mountTags([5]);
    await label(wrapper, "rain").trigger("click");
    await chip(wrapper, "desk").find(".rail-chip__x").trigger("mouseenter");
    expect(wrapper.findAll(".rail-chip--remove-hot")).toHaveLength(0);
    await chip(wrapper, "desk").find(".rail-chip__x").trigger("click");
    await flush();
    expect(bulkRemoveTag.mock.calls.map(([, tag]) => tag)).toEqual(["desk"]);
  });

  it("drops the selection when the picture changes", async () => {
    const wrapper = await mountTags([5]);
    await label(wrapper, "rain").trigger("click");
    await wrapper.setProps({ ids: [6] });
    await flush();
    expect(bar(wrapper).exists()).toBe(false);
  });

  it("takes Escape, Delete and Ctrl+C before the page's own keys", async () => {
    const wrapper = await mountTags([5]);
    const store = useTagClipboardStore();
    const page = vi.fn();
    window.addEventListener("keydown", page);
    try {
      await label(wrapper, "rain").trigger("click");
      await label(wrapper, "umbrella").trigger("click");
      expect(press("c", { ctrlKey: true }).defaultPrevented).toBe(true);
      expect(store.clipboardTags).toEqual(["rain", "umbrella"]);
      // Delete removes the tags, and the grid never sees it (its Delete
      // sends pictures to the Scrapheap).
      expect(press("Delete").defaultPrevented).toBe(true);
      await flush();
      expect(bulkRemoveTag.mock.calls.map(([, tag]) => tag)).toEqual(["rain"]);
      await label(wrapper, "coat").trigger("click");
      expect(press("Escape").defaultPrevented).toBe(true);
      await flush();
      expect(selected(wrapper)).toEqual([]);
      expect(page).not.toHaveBeenCalled();
      // With nothing selected the keys are the page's again.
      press("Escape");
      expect(page).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener("keydown", page);
    }
  });

  it("ends the selection on a press outside it, so Delete is the grid's again", async () => {
    const wrapper = await mountTags([5]);
    await label(wrapper, "rain").trigger("click");
    // A press on the chips keeps it.
    chip(wrapper, "coat").element.dispatchEvent(
      new Event("pointerdown", { bubbles: true }),
    );
    await flush();
    expect(selected(wrapper)).toEqual(["rain"]);
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await flush();
    expect(selected(wrapper)).toEqual([]);
    expect(press("Delete").defaultPrevented).toBe(false);
    expect(bulkRemoveTag).not.toHaveBeenCalled();
  });

  it("takes no keys while out of sight (the lightbox's pane shut, or another tab)", async () => {
    const wrapper = await mountTags([5]);
    await label(wrapper, "rain").trigger("click");
    wrapper.element.parentElement.style.display = "none";
    try {
      expect(press("Delete").defaultPrevented).toBe(false);
      expect(press("Escape").defaultPrevented).toBe(false);
      await flush();
      expect(bulkRemoveTag).not.toHaveBeenCalled();
    } finally {
      wrapper.element.parentElement.style.display = "";
    }
  });

  it("leaves Escape and Delete to the tag field", async () => {
    const wrapper = await mountTags([5]);
    await label(wrapper, "rain").trigger("click");
    const input = wrapper.find(".rail-tags__input").element;
    input.focus();
    press("Delete", {}, input);
    press("Escape", {}, input);
    await flush();
    expect(selected(wrapper)).toEqual(["rain"]);
    expect(bulkRemoveTag).not.toHaveBeenCalled();
  });

  it("with only rejected chips selected, Delete removes nothing and keeps them", async () => {
    const wrapper = await mountTags([5]);
    await label(wrapper, "umbrella").trigger("click");
    press("Delete");
    await flush();
    expect(bulkRemoveTag).not.toHaveBeenCalled();
    expect(selected(wrapper)).toEqual(["umbrella"]);
  });

  it("dragging a tag onto Rejected rejects it; a rejected one onto Tags accepts it", async () => {
    const wrapper = await mountTags([5]);
    const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
    await chip(wrapper, "rain").trigger("dragstart", { dataTransfer });
    // Its own list is no target.
    const own = new Event("dragover", { cancelable: true });
    wrapper.find(".rail-tags__applied").element.dispatchEvent(own);
    expect(own.defaultPrevented).toBe(false);
    await wrapper.find(".rail-tags__rejected").trigger("dragover");
    expect(wrapper.find(".rail-tags__rejected").classes()).toContain(
      "rail-tags__body--drop",
    );
    await wrapper.find(".rail-tags__rejected").trigger("drop");
    await flush();
    expect(bulkRemoveTag.mock.calls.map(([, tag]) => tag)).toEqual(["rain"]);

    await chip(wrapper, "umbrella").trigger("dragstart", { dataTransfer });
    await wrapper.find(".rail-tags__applied").trigger("dragover");
    await wrapper.find(".rail-tags__applied").trigger("drop");
    await flush();
    expect(confirmTagPrediction.mock.calls.map(([id, tag]) => [id, tag])).toEqual([
      [5, "umbrella"],
    ]);
  });

  it("never drags on a locked picture", async () => {
    const wrapper = await mountTags([5], { locked: true });
    expect(chip(wrapper, "rain").attributes("draggable")).toBeUndefined();
  });

  it("marks a detected tag and says when it is pointed at", async () => {
    const wrapper = await mountTags([5], { boxedTags: new Set(["coat"]) });
    expect(chip(wrapper, "coat").find(".rail-chip__box").exists()).toBe(true);
    expect(chip(wrapper, "rain").find(".rail-chip__box").exists()).toBe(false);
    await chip(wrapper, "rain").trigger("mouseenter");
    expect(wrapper.emitted("hover-tag")).toBeUndefined();
    await chip(wrapper, "coat").trigger("mouseenter");
    await chip(wrapper, "coat").trigger("mouseleave");
    expect(wrapper.emitted("hover-tag")).toEqual([["coat"], [null]]);
  });

  it("hides the reader's hidden tags while their filter is on, but not one just added", async () => {
    const prefs = useUserPrefsStore();
    prefs.hiddenTags = ["Desk", "lamp"];
    prefs.applyTagFilter = true;
    const wrapper = await mountTags([5]);
    expect(chip(wrapper, "desk").exists()).toBe(false);
    expect(chip(wrapper, "rain").exists()).toBe(true);

    bulkFetchTags.mockResolvedValue([
      { id: 5, tags: [{ id: 51, tag: "rain" }, { id: 54, tag: "lamp" }] },
    ]);
    await wrapper.find(".rail-tags__input").setValue("lamp");
    await wrapper.find(".rail-tags__input").trigger("keydown", { key: "Enter" });
    await flush();
    expect(chip(wrapper, "lamp").exists()).toBe(true);

    prefs.applyTagFilter = false;
    await flush();
    expect(chip(wrapper, "desk").exists()).toBe(false);
    expect(chip(wrapper, "lamp").exists()).toBe(true);
  });

  it.each([
    ["long_hair", "long hair"],
    ["long hair", "Long_Hair"],
  ])(
    "hides every spelling of a hidden tag: %s hides %s",
    async (hidden, stored) => {
      const prefs = useUserPrefsStore();
      prefs.hiddenTags = [hidden];
      prefs.applyTagFilter = true;
      bulkFetchTags.mockResolvedValue([
        {
          id: 5,
          tags: [stored, "very long hair", "longhair"].map((tag, i) => ({
            id: 60 + i,
            tag,
          })),
        },
      ]);
      const wrapper = await mountTags([5]);
      expect(chip(wrapper, stored).exists()).toBe(false);
      expect(chip(wrapper, "very long hair").exists()).toBe(true);
      expect(chip(wrapper, "longhair").exists()).toBe(true);
    },
  );

  it("keeps a just-added tag in sight in the form the server stored it", async () => {
    const prefs = useUserPrefsStore();
    prefs.hiddenTags = ["long hair"];
    prefs.applyTagFilter = true;
    const wrapper = await mountTags([5]);
    // The server stores "Long_Hair" as "long hair".
    bulkFetchTags.mockResolvedValue([
      { id: 5, tags: [{ id: 51, tag: "rain" }, { id: 55, tag: "long hair" }] },
    ]);
    await wrapper.find(".rail-tags__input").setValue("Long_Hair");
    await wrapper.find(".rail-tags__input").trigger("keydown", { key: "Enter" });
    await flush();
    expect(chip(wrapper, "long hair").exists()).toBe(true);
  });
});

describe("selecting several pictures' tags", () => {
  beforeEach(() => {
    bulkFetchTags.mockReset().mockResolvedValue([
      { id: 1, tags: [{ id: 11, tag: "man" }, { id: 12, tag: "photo" }] },
      { id: 2, tags: [{ id: 21, tag: "man" }] },
    ]);
  });

  it("a modifier selects a part-tinted chip instead of adding it to the rest", async () => {
    const wrapper = await mountTags([1, 2]);
    const photo = chip(wrapper, "photo").find(".rail-chip__label");
    await photo.trigger("click", { ctrlKey: true });
    await photo.trigger("click", { shiftKey: true });
    await photo.trigger("click", { metaKey: true });
    expect(bulkAddTag).not.toHaveBeenCalled();
    expect(chip(wrapper, "photo").classes()).toContain("rail-chip--selected");
    await chip(wrapper, "man").find(".rail-chip__label").trigger("click");
    expect(wrapper.find(".rail-tags__selbar").text()).toContain("2 selected");
  });
});

describe("tags by group", () => {
  // Picture 5: watermark (Character, an anomaly), rain (Meta), coat and desk
  // (General), lamp (filed nowhere: Ungrouped).
  const GROUP_BODY = {
    groups: [
      { id: 1, name: "Character", position: 0 },
      { id: 2, name: "Meta", position: 1 },
      { id: 3, name: "General", position: 2 },
    ],
    tags: { watermark: 1, rain: 2, coat: 3, desk: 3 },
  };
  const MenuStub = {
    props: ["modelValue", "target"],
    template: '<div v-if="modelValue" class="v-menu-stub"><slot /></div>',
  };
  const groupStubs = { ...STUBS, "v-menu": MenuStub };

  const names = (wrapper) =>
    wrapper.findAll(".rail-tags__chips .rail-chip").map((c) => c.attributes("data-tag"));
  const headings = (wrapper) =>
    wrapper.findAll(".rail-tags__group-name").map((h) => h.text());
  const tabs = (wrapper) => wrapper.findAll('[role="tab"]');
  const groupBlock = (wrapper, key) => wrapper.find(`[data-group="${key}"]`);
  const menuItems = (wrapper) =>
    wrapper.findAll(".v-menu-stub .ctx-item").map((b) => b.find(".ctx-label-text").text());
  const itemNamed = (wrapper, text) =>
    wrapper.findAll(".v-menu-stub .ctx-item").find((b) => b.text().includes(text));
  const dropTip = () => document.querySelector(".rail-tags__droptip")?.textContent.trim();
  const press = (key, init = {}) => {
    const event = new KeyboardEvent("keydown", {
      key,
      bubbles: true,
      cancelable: true,
      ...init,
    });
    window.dispatchEvent(event);
    return event;
  };

  async function mountGrouped(ids = [5], props = {}) {
    const wrapper = mount(RailTags, {
      props: { ids, ...props },
      global: { stubs: groupStubs },
      attachTo: document.body,
    });
    await flush();
    return wrapper;
  }

  beforeEach(() => {
    window.localStorage.clear();
    bulkFetchTags.mockReset().mockResolvedValue([
      {
        id: 5,
        tags: [
          { id: 51, tag: "rain" },
          { id: 52, tag: "coat" },
          { id: 53, tag: "desk" },
          { id: 54, tag: "watermark" },
          { id: 55, tag: "lamp" },
        ],
      },
    ]);
    getTagGroups.mockReset().mockResolvedValue(GROUP_BODY);
    assignTagsToGroup.mockReset().mockResolvedValue(GROUP_BODY);
    createTagGroup.mockReset().mockResolvedValue({
      ...GROUP_BODY,
      groups: [...GROUP_BODY.groups, { id: 9, name: "Mood", position: 3 }],
      group: { id: 9, name: "Mood", position: 3 },
    });
    useOperationStore().refresh = vi.fn(async () => {});
  });

  it("draws no tabs and no box while the library has no groups", async () => {
    getTagGroups.mockResolvedValue({ groups: [], tags: {} });
    const wrapper = await mountGrouped();
    expect(wrapper.find('[role="tablist"]').exists()).toBe(false);
    expect(wrapper.find(".rail-tags__body--boxed").exists()).toBe(false);
    expect(wrapper.find(".rail-sec__label").text()).toBe("Tags");
    // Anomalies first, then by name: the applied order the rail always had.
    expect(names(wrapper)).toEqual(["watermark", "coat", "desk", "lamp", "rain"]);
  });

  it("shows Tags and By group tabs, and the box, once a group exists", async () => {
    const wrapper = await mountGrouped();
    expect(wrapper.find('[role="tablist"]').exists()).toBe(true);
    const [list, byGroup] = tabs(wrapper);
    expect(list.text()).toContain("Tags");
    expect(list.text()).toContain("5");
    expect(byGroup.text()).toContain("By group");
    // Ungrouped counts as a heading: Character, Meta, General and Ungrouped.
    expect(byGroup.text()).toContain("4");
    expect(list.attributes("aria-selected")).toBe("true");
    expect(byGroup.attributes("aria-selected")).toBe("false");
    expect(list.attributes("tabindex")).toBe("0");
    expect(byGroup.attributes("tabindex")).toBe("-1");
    expect(wrapper.find(".rail-tags__body--boxed").attributes("role")).toBe("tabpanel");
    expect(wrapper.find(".rail-tags__body--boxed").attributes("aria-labelledby")).toBe(
      list.attributes("id"),
    );
    expect(wrapper.findAll(".rail-tags__group-head")).toHaveLength(0);
  });

  it("By group lists the headings in group order with Ungrouped last, and remembers the choice", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    expect(tabs(wrapper)[1].attributes("aria-selected")).toBe("true");
    expect(headings(wrapper)).toEqual(["Character", "Meta", "General", "Ungrouped"]);
    expect(
      wrapper.findAll(".rail-tags__group").map((g) => g.find(".rail-tags__chips").exists()),
    ).toEqual([true, true, true, true]);
    expect(names(wrapper)).toEqual(["watermark", "rain", "coat", "desk", "lamp"]);
    expect(window.localStorage.getItem("pixlstash.railTags.view")).toBe("groups");

    // The next rail opens on the same tab.
    wrapper.unmount();
    setActivePinia(createPinia());
    useOperationStore().refresh = vi.fn(async () => {});
    const again = await mountGrouped();
    expect(headings(again)).toEqual(["Character", "Meta", "General", "Ungrouped"]);
  });

  it("moves between the tabs with the arrow keys and takes the one it lands on", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[0].trigger("keydown", { key: "ArrowRight" });
    await flush();
    expect(headings(wrapper)).toHaveLength(4);
    await tabs(wrapper)[1].trigger("keydown", { key: "ArrowLeft" });
    await flush();
    expect(wrapper.findAll(".rail-tags__group-head")).toHaveLength(0);
  });

  it("a heading's copy button copies that group's tags, and says what", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    const copy = groupBlock(wrapper, "3").find(".rail-tags__group-head .rail-ib");
    expect(copy.attributes("aria-label")).toBe("Copy the 2 General tags");
    await copy.trigger("click");
    expect(useTagClipboardStore().clipboardTags).toEqual(["coat", "desk"]);
    expect(groupBlock(wrapper, "1").find(".rail-ib").attributes("aria-label")).toBe(
      "Copy the 1 Character tag",
    );
  });

  it("folding hides a group's chips, keeps its copy button, shows the warning, and remembers it", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    const toggle = groupBlock(wrapper, "1").find(".rail-tags__group-toggle");
    expect(toggle.attributes("aria-expanded")).toBe("true");
    expect(groupBlock(wrapper, "1").find(".rail-tags__group-head .rail-chip__warn").exists()).toBe(false);

    await toggle.trigger("click");
    await flush();
    expect(toggle.attributes("aria-expanded")).toBe("false");
    expect(names(wrapper)).not.toContain("watermark");
    expect(groupBlock(wrapper, "1").find(".rail-tags__group-head .rail-chip__warn").exists()).toBe(true);
    expect(groupBlock(wrapper, "1").find(".rail-ib").exists()).toBe(true);
    expect(window.localStorage.getItem("pixlstash.railTags.collapsed")).toBe('["1"]');
  });

  it("a folded group still takes a drop, and Move to group files the chip there", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    await groupBlock(wrapper, "1").find(".rail-tags__group-toggle").trigger("click");
    await chip(wrapper, "rain").trigger("dragstart", { dataTransfer: { setData: vi.fn() } });
    await groupBlock(wrapper, "1").trigger("dragover");
    expect(groupBlock(wrapper, "1").classes()).toContain("rail-tags__group--drop");
    await groupBlock(wrapper, "1").trigger("drop");
    await flush();
    expect(assignTagsToGroup).toHaveBeenCalledWith(["rain"], 1);
  });

  it("the chip menu's Move to group files the selection under the chosen group", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "coat").find(".rail-chip__label").trigger("click");
    await chip(wrapper, "desk").find(".rail-chip__label").trigger("click");
    await chip(wrapper, "desk").trigger("contextmenu", { clientX: 40, clientY: 60 });
    await flush();
    expect(menuItems(wrapper)).toEqual([
      "Copy",
      "Select all in group",
      "Move to group",
      "Remove 2 tags from picture",
    ]);
    await itemNamed(wrapper, "Move to group").trigger("click");
    await flush();
    const meta = wrapper.findAll(".v-menu-stub .ctx-submenu [role='menuitemradio']").find(
      (b) => b.text().includes("Meta"),
    );
    await meta.trigger("click");
    await flush();
    expect(assignTagsToGroup).toHaveBeenCalledWith(["coat", "desk"], 2);
  });

  it("the Menu key on a focused chip opens its menu, as the right-click does", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "rain").find(".rail-chip__label").trigger("keydown", { key: "ContextMenu" });
    await flush();
    expect(menuItems(wrapper)).toContain("Select all in group");
    expect(useTagClipboardStore().clipboardTags).toEqual([]);
  });

  it("Select all in group selects every shown chip in that tag's group", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "coat").trigger("contextmenu", { clientX: 1, clientY: 1 });
    await flush();
    await itemNamed(wrapper, "Select all in group").trigger("click");
    await flush();
    expect(
      wrapper.findAll(".rail-chip--selected").map((c) => c.attributes("data-tag")),
    ).toEqual(["coat", "desk"]);
  });

  it("New group names one in place, then files the chip under it", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "rain").trigger("contextmenu", { clientX: 1, clientY: 1 });
    await flush();
    await itemNamed(wrapper, "Move to group").trigger("click");
    await flush();
    const newRow = wrapper
      .findAll(".v-menu-stub .ctx-submenu .ctx-item")
      .find((b) => b.text().includes("New group"));
    await newRow.trigger("click");
    await flush();
    const input = wrapper.find(".rail-tags__naming-input");
    await input.setValue("Mood");
    await wrapper.find(".rail-tags__naming").trigger("submit");
    await flush();
    expect(createTagGroup).toHaveBeenCalledWith("Mood");
    expect(assignTagsToGroup).toHaveBeenCalledWith(["rain"], 9);
  });

  it("Escape cancels the naming and leaves the menu open", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "rain").trigger("contextmenu", { clientX: 1, clientY: 1 });
    await flush();
    await itemNamed(wrapper, "Move to group").trigger("click");
    await flush();
    await wrapper
      .findAll(".v-menu-stub .ctx-submenu .ctx-item")
      .find((b) => b.text().includes("New group"))
      .trigger("click");
    await flush();
    await wrapper.find(".rail-tags__naming-input").trigger("keydown", { key: "Escape" });
    await flush();
    expect(wrapper.find(".rail-tags__naming-input").exists()).toBe(false);
    expect(wrapper.find(".v-menu-stub").exists()).toBe(true);
    expect(createTagGroup).not.toHaveBeenCalled();
  });

  it("with the menu open, Ctrl+C is the menu's, not the rail's", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "rain").trigger("contextmenu", { clientX: 1, clientY: 1 });
    await flush();
    const event = press("c", { ctrlKey: true });
    expect(event.defaultPrevented).toBe(false);
    expect(useTagClipboardStore().clipboardTags).toEqual([]);
  });

  it("a read-only picture's menu offers Copy and Select all in group only", async () => {
    const wrapper = await mountGrouped([5], { locked: true, lockNote: "Locked" });
    await chip(wrapper, "rain").trigger("contextmenu", { clientX: 1, clientY: 1 });
    await flush();
    expect(menuItems(wrapper)).toEqual(["Copy", "Select all in group"]);
  });

  it("a drop on a heading files the tag there, and the label says what will happen", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
    await chip(wrapper, "rain").trigger("dragstart", { dataTransfer });
    await groupBlock(wrapper, "1").trigger("dragover");
    expect(dropTip()).toBe("Move rain to Character · on all 9 pictures");
    expect(groupBlock(wrapper, "1").classes()).toContain("rail-tags__group--drop");
    await groupBlock(wrapper, "1").trigger("drop");
    await flush();
    expect(assignTagsToGroup).toHaveBeenCalledWith(["rain"], 1);
    expect(dropTip()).toBeUndefined();
  });

  it("a drop says it cannot count a tag the library does not list", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    await chip(wrapper, "coat").trigger("dragstart", { dataTransfer: { setData: vi.fn() } });
    await groupBlock(wrapper, "2").trigger("dragover");
    expect(dropTip()).toBe("Move coat to Meta · on every picture that carries it");
  });

  it("a drop on the group a tag is already in is no drop", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    await chip(wrapper, "rain").trigger("dragstart", { dataTransfer: { setData: vi.fn() } });
    await groupBlock(wrapper, "2").trigger("dragover");
    expect(groupBlock(wrapper, "2").classes()).not.toContain("rail-tags__group--drop");
    expect(dropTip()).toBeUndefined();
    await groupBlock(wrapper, "2").trigger("drop");
    await flush();
    expect(assignTagsToGroup).not.toHaveBeenCalled();
  });

  it("a selection dragged onto a heading carries every selected tag", async () => {
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    await chip(wrapper, "coat").find(".rail-chip__label").trigger("click");
    await chip(wrapper, "rain").find(".rail-chip__label").trigger("click");
    await chip(wrapper, "rain").trigger("dragstart", { dataTransfer: { setData: vi.fn() } });
    await groupBlock(wrapper, "1").trigger("dragover");
    // coat is not in the library list, so the label cannot count them.
    expect(dropTip()).toBe("Move 2 tags to Character · on every picture that carries them");
    await groupBlock(wrapper, "1").trigger("drop");
    await flush();
    expect(assignTagsToGroup).toHaveBeenCalledWith(["coat", "rain"], 1);
  });

  it("the dragged chip leaves a dashed place where it was", async () => {
    const wrapper = await mountGrouped();
    await chip(wrapper, "rain").trigger("dragstart", { dataTransfer: { setData: vi.fn() } });
    await flush();
    expect(chip(wrapper, "rain").classes()).toContain("rail-chip--source");
    await chip(wrapper, "rain").trigger("dragend");
    await flush();
    expect(chip(wrapper, "rain").classes()).not.toContain("rail-chip--source");
  });

  it("a rejected chip dropped on a heading accepts it, and is no group move", async () => {
    listTagPredictions.mockResolvedValue({
      tag_predictions: [
        { tag: "umbrella", confidence: 0.6, status: "REJECTED", model_version: "t" },
      ],
      meta: {},
    });
    const wrapper = await mountGrouped();
    await tabs(wrapper)[1].trigger("click");
    await flush();
    const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
    await wrapper.find('.rail-tags__rejected [data-tag="umbrella"]').trigger("dragstart", { dataTransfer });
    await groupBlock(wrapper, "1").trigger("drop");
    await flush();
    expect(assignTagsToGroup).not.toHaveBeenCalled();
    expect(confirmTagPrediction).toHaveBeenCalledWith(5, "umbrella", expect.anything());
  });

  it("the menu's removal says how many pictures it takes the tag from", async () => {
    bulkFetchTags.mockResolvedValue([
      { id: 5, tags: [{ id: 51, tag: "rain" }] },
      { id: 6, tags: [{ id: 61, tag: "rain" }] },
    ]);
    const wrapper = mount(RailTags, {
      props: { ids: [5, 6] },
      global: { stubs: groupStubs },
      attachTo: document.body,
    });
    await new Promise((r) => setTimeout(r, 260));
    await flush();
    await chip(wrapper, "rain").trigger("contextmenu", { clientX: 1, clientY: 1 });
    await flush();
    expect(menuItems(wrapper)).toContain("Remove from all 2");
  });
});

describe("colour-named tags", () => {
  beforeEach(() => {
    bulkFetchTags.mockReset().mockResolvedValue([
      {
        id: 1,
        tags: [
          { id: 11, tag: "blue eyes" },
          { id: 12, tag: "red flag" },
          { id: 13, tag: "black hair" },
          { id: 14, tag: "rain" },
        ],
      },
    ]);
  });

  it("fills a colour-named chip with its token and leaves the rest alone", async () => {
    const wrapper = await mountTags([1]);
    expect(chip(wrapper, "blue eyes").attributes("style")).toContain(
      "--ink: var(--tag-blue)",
    );
    expect(chip(wrapper, "rain").attributes("style")).not.toContain("--ink");
    expect(chip(wrapper, "rain").attributes("style")).not.toContain("--chip-ink");
  });

  it("keeps an anomaly chip on its own look, colour word and all", async () => {
    const wrapper = await mountTags([1]);
    const anomaly = chip(wrapper, "red flag");
    expect(anomaly.classes()).toContain("rail-chip--anomaly");
    expect(anomaly.attributes("style")).not.toContain("--tag-red");
    expect(anomaly.attributes("style")).not.toContain("--chip-ink");
  });

  it("marks black with the neutral edge", async () => {
    const wrapper = await mountTags([1]);
    expect(chip(wrapper, "black hair").classes()).toContain("rail-chip--neutral");
    expect(chip(wrapper, "blue eyes").classes()).not.toContain("rail-chip--neutral");
  });

  it("chooses the ink from the surface behind the chip", async () => {
    // Full-confidence blue: white on a black host, black on the light rail.
    const dark = document.createElement("div");
    dark.style.background = "rgb(0, 0, 0)";
    document.body.append(dark);
    const onDark = mount(RailTags, {
      props: { ids: [1] },
      global: { stubs: STUBS },
      attachTo: dark,
    });
    await flush();
    expect(chip(onDark, "blue eyes").attributes("style")).toContain(
      "--chip-ink: 255, 255, 255",
    );
    onDark.unmount();
    dark.remove();

    const wrapper = await mountTags([1]);
    expect(chip(wrapper, "blue eyes").attributes("style")).toContain(
      "--chip-ink: 0, 0, 0",
    );
  });
});

describe("the library's tag list", () => {
  const optionTexts = (wrapper) =>
    wrapper.findAll('[role="option"]').map((o) => o.text());

  beforeEach(() => {
    vi.mocked(listTags).mockReset();
    bulkFetchTags
      .mockReset()
      .mockImplementation(async (ids) =>
        ids.map((id) => ({ id, tags: [{ id: id * 10, tag: "man" }] })),
      );
  });

  it("completes from the new session's tags only", async () => {
    const before = await mountTags([1]);
    const field = before.find(".rail-tags__input");
    field.element.focus();
    await field.setValue("fil");
    await flush();
    expect(optionTexts(before)).toEqual(["film grain412Tab", "filing cabinet3"]);

    // Log out on a share link, then sign in, within the 30 s the list is kept.
    notifySessionReset("test");
    vi.mocked(listTags).mockResolvedValueOnce([{ tag: "film noir", count: 2 }]);
    const wrapper = await mountTags([2]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("fil");
    await flush();

    expect(optionTexts(wrapper)).toEqual(["film noir2Tab"]);
  });

  it("offers no other spelling of a tag the whole selection has", async () => {
    notifySessionReset("test");
    vi.mocked(listTags).mockResolvedValueOnce([
      { tag: "long hair", count: 9 },
      { tag: "long_hair", count: 4 },
      { tag: "long_sleeves", count: 2 },
    ]);
    bulkFetchTags.mockReset().mockResolvedValue([
      { id: 1, tags: [{ id: 11, tag: "long hair" }] },
      { id: 2, tags: [{ id: 21, tag: "long_hair" }] },
    ]);
    const wrapper = await mountTags([1, 2]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("long");
    await flush();

    expect(optionTexts(wrapper)).toEqual(["long_sleeves2Tab"]);
  });

  it("keeps a just-added tag when the mount's older read lands last", async () => {
    let answerMount;
    vi.mocked(listTags)
      .mockImplementationOnce(() => new Promise((r) => (answerMount = r)))
      .mockResolvedValueOnce([{ tag: "zebra", count: 1 }]);
    const first = await mountTags([1]);
    const field = first.find(".rail-tags__input");
    await field.setValue("zebra");
    await field.trigger("keydown", { key: "Enter" });
    await flush();
    answerMount([{ tag: "film grain", count: 412 }]);
    await flush();

    // The next picture's rail completes the new tag.
    const wrapper = await mountTags([2]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    await input.setValue("zeb");
    await flush();

    expect(optionTexts(wrapper)).toEqual(["zebra1Tab"]);
  });

  it("offers the tags last added, newest first, when the field is focused empty (#3366)", async () => {
    window.localStorage.clear();
    const libraries = useLibrariesStore();
    libraries.libraries = [{ uuid: "lib-a", name: "A", is_active: true }];
    const added = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf"];
    // "gone" is on no picture any more; "man" is on this one already.
    vi.mocked(listTags).mockResolvedValue([
      ...added.map((tag) => ({ tag, count: 2 })),
      { tag: "man", count: 5 },
    ]);
    const wrapper = await mountTags([1]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    for (const tag of ["gone", "man", ...added]) {
      await input.setValue(tag);
      await input.trigger("keydown", { key: "Enter" });
      await flush();
    }
    input.element.blur();
    await flush();
    expect(wrapper.find('[role="listbox"]').exists()).toBe(false);

    input.element.focus();
    await flush();

    expect(input.attributes("aria-expanded")).toBe("true");
    expect(wrapper.find('[role="listbox"]').attributes("aria-label")).toBe(
      "Recent tags",
    );
    // Six, newest first; no Tab to take one, so Tab still leaves the field.
    expect(optionTexts(wrapper)).toEqual([
      "golf2",
      "foxtrot2",
      "echo2",
      "delta2",
      "charlie2",
      "bravo2",
    ]);

    // Another library keeps its own list.
    input.element.blur();
    libraries.libraries = [{ uuid: "lib-b", name: "B", is_active: true }];
    input.element.focus();
    await flush();
    expect(wrapper.find('[role="listbox"]').exists()).toBe(false);
  });

  it("forgets the arrowed recent tag once it is added", async () => {
    window.localStorage.clear();
    const libraries = useLibrariesStore();
    libraries.libraries = [{ uuid: "lib-a", name: "A", is_active: true }];
    vi.mocked(listTags).mockResolvedValue([
      { tag: "alpha", count: 2 },
      { tag: "bravo", count: 2 },
    ]);
    const wrapper = await mountTags([1]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    for (const tag of ["alpha", "bravo"]) {
      await input.setValue(tag);
      await input.trigger("keydown", { key: "Enter" });
      await flush();
    }
    input.element.blur();
    await flush();
    input.element.focus();
    await flush();
    bulkAddTag.mockClear();

    await input.trigger("keydown", { key: "ArrowDown" });
    await input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(bulkAddTag).toHaveBeenCalledTimes(1);

    // A second Enter on the empty field adds nothing: the arrowed row is gone.
    await input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(bulkAddTag).toHaveBeenCalledTimes(1);
    expect(input.attributes("aria-activedescendant")).toBeUndefined();
  });

  it("keeps the arrowed recent tag when an earlier add lands under it", async () => {
    window.localStorage.clear();
    const libraries = useLibrariesStore();
    libraries.libraries = [{ uuid: "lib-a", name: "A", is_active: true }];
    vi.mocked(listTags).mockResolvedValue(
      ["alpha", "bravo", "charlie", "delta"].map((tag) => ({ tag, count: 2 })),
    );
    const wrapper = await mountTags([1]);
    const input = wrapper.find(".rail-tags__input");
    input.element.focus();
    for (const tag of ["alpha", "bravo", "charlie"]) {
      await input.setValue(tag);
      await input.trigger("keydown", { key: "Enter" });
      await flush();
    }
    // "delta" is still being saved while bravo is arrowed to.
    let saved;
    bulkAddTag.mockImplementationOnce(
      () => new Promise((resolve) => (saved = resolve)),
    );
    await input.setValue("delta");
    await input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(optionTexts(wrapper)).toEqual(["charlie2", "bravo2", "alpha2"]);
    await input.trigger("keydown", { key: "ArrowDown" });
    await input.trigger("keydown", { key: "ArrowDown" });
    expect(wrapper.find(".rail-chip--on").text()).toBe("bravo2");

    // The save lands: delta leads the list, and the highlight stays on bravo.
    saved({});
    await flush();
    expect(optionTexts(wrapper)[0]).toBe("delta2");
    expect(wrapper.find(".rail-chip--on").text()).toBe("bravo2");
    bulkAddTag.mockClear();
    await input.trigger("keydown", { key: "Enter" });
    await flush();

    expect(bulkAddTag).toHaveBeenCalledTimes(1);
    expect(bulkAddTag.mock.calls[0][1]).toBe("bravo");
  });

  it("marks the new session's anomalies only", async () => {
    bulkFetchTags.mockImplementation(async (ids) =>
      ids.map((id) => ({ id, tags: [{ id: id * 10, tag: "watermark" }] })),
    );
    const before = await mountTags([1]);
    expect(chip(before, "watermark").classes()).toContain("rail-chip--anomaly");

    // The next credential penalises nothing; the change comes within the 30 s
    // the marks are kept.
    notifySessionReset("test");
    vi.mocked(getUserConfig).mockResolvedValueOnce({
      smart_score_penalised_tags: [],
    });
    const wrapper = await mountTags([2]);

    expect(chip(wrapper, "watermark").classes()).not.toContain(
      "rail-chip--anomaly",
    );
  });
});

// A tag of the selection summary. `any` is the count over every spelling of the
// tag, which differs from its own count only where a tag has several.
const summaryRow = (tag, count, locked, any = [count, locked]) => ({
  tag,
  count,
  locked,
  any_spelling: any[0],
  any_spelling_locked: any[1],
});

describe("a large selection's tags (#3323)", () => {
  const ids = Array.from({ length: 600 }, (_, i) => i + 1);

  beforeEach(() => {
    window.localStorage.clear();
    bulkFetchTags.mockReset().mockResolvedValue(
      ids.slice(0, 100).map((id) => ({
        id,
        tags: [
          { id: id * 10, tag: "output" },
          { id: id * 10 + 1, tag: "night" },
        ],
      })),
    );
    fetchTagSummary.mockReset().mockResolvedValue({
      total: 600,
      tags: [
        summaryRow("output", 600, 0),
        summaryRow("night", 550, 0),
      ],
    });
  });

  it("counts over every selected picture, not the first 100", async () => {
    const wrapper = await mountTags(ids);
    expect(chip(wrapper, "output").find(".tip").attributes("data-text")).toBe(
      "On all 600",
    );
    expect(wrapper.text()).toContain(
      `Counts cover all ${(600).toLocaleString()} selected.`,
    );
  });

  it("selects a part-covered chip on a click rather than add it to thousands", async () => {
    const wrapper = await mountTags(ids);
    expect(chip(wrapper, "night").find(".tip").attributes("data-text")).toBe(
      "On 550 of 600",
    );
    await chip(wrapper, "night").find(".rail-chip__label").trigger("click");
    await flush();
    expect(bulkAddTag).not.toHaveBeenCalled();
    expect(
      chip(wrapper, "night").find(".rail-chip__label").attributes("aria-pressed"),
    ).toBe("true");
  });

  it("removes without a question: the undo notice says how many (#3858)", async () => {
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      const wrapper = await mountTags(ids);
      // Ctrl: a part-covered chip's plain click adds it to the rest.
      for (const name of ["output", "night"]) {
        await chip(wrapper, name)
          .find(".rail-chip__label")
          .trigger("click", { ctrlKey: true });
      }
      await chip(wrapper, "night").find(".rail-chip__x").trigger("click");
      await flush();
      expect(ask).not.toHaveBeenCalled();
      expect(bulkRemoveTag.mock.calls.map(([sent, tag]) => [sent.length, tag])).toEqual(
        [
          [600, "output"],
          [600, "night"],
        ],
      );
      // One gesture, one undo step, so one notice for both tags.
      const batches = bulkRemoveTag.mock.calls.map(([, , options]) => options.batchId);
      expect(new Set(batches).size).toBe(1);
    } finally {
      ask.mockRestore();
    }
  });
});

describe("RailTags: the tags of the lightbox's Q and R (#3898)", () => {
  // One picture's tags as the server has them, per id.
  let stored;
  beforeEach(() => {
    stored = { 1: ["bird"], 2: ["lion"] };
    bulkFetchTags.mockReset().mockImplementation(async (ids) =>
      ids.map((id) => ({
        id,
        tags: stored[id].map((tag, i) => ({ id: i + 1, tag })),
      })),
    );
    bulkAddTag.mockImplementation(async ([id], tag) => {
      stored[id] = [...stored[id], tag];
      return { picture_ids: [id], skipped_locked: [] };
    });
    useUserPrefsStore().hydrateTagShortcuts({ tag_shortcuts: ["rain", ""] });
  });
  const tick = (wrapper) =>
    wrapper.find(".tag-keys__switch").attributes("aria-checked");

  it("are shown only where the host has the keys", async () => {
    const wrapper = await mountTags([1]);
    expect(wrapper.find(".tag-keys").exists()).toBe(false);
    expect(wrapper.find(".tag-keys__assign").exists()).toBe(false);
  });

  it("switch from the row, and the tick and chips follow", async () => {
    const wrapper = await mountTags([1], { tagKeys: true });
    expect(tick(wrapper)).toBe("false");
    await wrapper.find(".tag-keys__switch").trigger("click");
    await flush();
    expect(tick(wrapper)).toBe("true");
    expect(chip(wrapper, "rain").exists()).toBe(true);
    expect(wrapper.emitted("tags-applied")).toEqual([
      [{ tag: "rain", tags: ["rain"], pictureIds: [1], action: "add" }],
    ]);
  });

  it("change the picture the key was pressed on, after a step to another", async () => {
    const wrapper = await mountTags([1], { tagKeys: true });
    const press = wrapper.vm.switchTag(1, "rain");
    await wrapper.setProps({ ids: [2] });
    await press;
    await flush();
    expect(stored).toEqual({ 1: ["bird", "rain"], 2: ["lion"] });
    expect(tick(wrapper)).toBe("false");
    expect(chip(wrapper, "rain").exists()).toBe(false);
  });

  it("show on a locked picture without switching, and not to a guest", async () => {
    const wrapper = await mountTags([1], { tagKeys: true, locked: true });
    expect(wrapper.find(".tag-keys__switch").element.disabled).toBe(true);
    expect(wrapper.find(".tag-keys__assign").exists()).toBe(false);
    sessionContext.value = { scope: "READ" };
    try {
      await flush();
      expect(wrapper.find(".tag-keys").exists()).toBe(false);
    } finally {
      sessionContext.value = null;
    }
  });

  it("take the selected chips on Q or R, asking before they replace a key's tags", async () => {
    stored[1] = ["bird", "coat", "rain"];
    patchUserConfig.mockClear();
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    const prefs = useUserPrefsStore();
    const press = (key) => {
      const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
      window.dispatchEvent(event);
      return event;
    };
    const select = (wrapper, name) =>
      chip(wrapper, name).find(".rail-chip__label").trigger("click");
    const lightbox = vi.fn();
    window.addEventListener("keydown", lightbox);
    try {
      const wrapper = await mountTags([1], { tagKeys: true });
      await select(wrapper, "bird");
      await select(wrapper, "coat");
      // R has no tag: it takes both at once, and the lightbox never sees R.
      expect(press("r").defaultPrevented).toBe(true);
      await flush();
      expect(ask).not.toHaveBeenCalled();
      expect(lightbox).not.toHaveBeenCalled();
      expect(prefs.tagShortcuts).toEqual([["rain"], ["bird", "coat"]]);
      expect(patchUserConfig).toHaveBeenLastCalledWith({
        tag_shortcuts: [["rain"], ["bird", "coat"]],
      });
      expect(wrapper.findAll(".rail-chip--selected")).toHaveLength(0);

      // Q holds "rain": a refusal keeps it, and the selection.
      await select(wrapper, "bird");
      press("q");
      await flush();
      expect(ask).toHaveBeenCalledTimes(1);
      expect(ask.mock.calls[0][0]).toContain("“rain”");
      expect(prefs.tagShortcuts[0]).toEqual(["rain"]);
      expect(wrapper.findAll(".rail-chip--selected")).toHaveLength(1);
      ask.mockReturnValue(true);
      press("q");
      await flush();
      expect(prefs.tagShortcuts[0]).toEqual(["bird"]);
    } finally {
      ask.mockRestore();
      window.removeEventListener("keydown", lightbox);
    }
  });

  it("take the same tag in another spelling without a question", async () => {
    stored[1] = ["long hair"];
    const prefs = useUserPrefsStore();
    prefs.hydrateTagShortcuts({ tag_shortcuts: ["Long_Hair", ""] });
    const ask = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      const wrapper = await mountTags([1], { tagKeys: true });
      await chip(wrapper, "long hair").find(".rail-chip__label").trigger("click");
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key: "q", bubbles: true, cancelable: true }),
      );
      await flush();
      expect(ask).not.toHaveBeenCalled();
      expect(prefs.tagShortcuts[0]).toEqual(["long hair"]);
    } finally {
      ask.mockRestore();
    }
  });

  it("keep the selection when the styled question is cancelled outside the panel", async () => {
    registerConfirmHost();
    try {
      const wrapper = await mountTags([1], { tagKeys: true });
      await chip(wrapper, "bird").find(".rail-chip__label").trigger("click");
      window.dispatchEvent(
        new KeyboardEvent("keydown", { key: "q", bubbles: true, cancelable: true }),
      );
      await flush();
      expect(activeConfirm.value).not.toBeNull();
      // Its keys are the question's: Escape neither clears the selection nor
      // is taken from the dialog, and Q asks nothing more.
      for (const key of ["Escape", "q"]) {
        const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true });
        window.dispatchEvent(event);
        expect(event.defaultPrevented).toBe(false);
      }
      await flush();
      expect(wrapper.findAll(".rail-chip--selected")).toHaveLength(1);
      // The dialog is teleported out of the panel: Cancel is a press outside it.
      document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
      resolveConfirm(false);
      await flush();
      expect(wrapper.findAll(".rail-chip--selected")).toHaveLength(1);
      expect(useUserPrefsStore().tagShortcuts[0]).toEqual(["rain"]);
    } finally {
      unregisterConfirmHost();
    }
  });

  it("leave Q and R to the lightbox until the keys have loaded", async () => {
    const prefs = useUserPrefsStore();
    prefs.tagShortcutsLoaded = false;
    const wrapper = await mountTags([1], { tagKeys: true });
    await chip(wrapper, "bird").find(".rail-chip__label").trigger("click");
    const event = new KeyboardEvent("keydown", { key: "r", bubbles: true, cancelable: true });
    window.dispatchEvent(event);
    await flush();
    expect(event.defaultPrevented).toBe(false);
    expect(prefs.tagShortcuts).toEqual([["rain"], []]);
  });

  it("leave Q and R alone where the host has no keys", async () => {
    const wrapper = await mountTags([1]);
    await chip(wrapper, "bird").find(".rail-chip__label").trigger("click");
    const event = new KeyboardEvent("keydown", { key: "q", bubbles: true, cancelable: true });
    window.dispatchEvent(event);
    await flush();
    expect(event.defaultPrevented).toBe(false);
    expect(useUserPrefsStore().tagShortcuts).toEqual([["rain"], []]);
  });

  it("do not offer a hidden tag for a key", async () => {
    const prefs = useUserPrefsStore();
    prefs.hiddenTags = ["film grain"];
    prefs.applyTagFilter = true;
    const wrapper = await mountTags([1], { tagKeys: true });
    await wrapper.vm.chooseKeyTag(1, 1);
    const offered = wrapper.findAll(".tag-keys__chip").map((c) => c.text());
    expect(offered.join()).toContain("filing cabinet");
    expect(offered.join()).not.toContain("film grain");
  });
});
