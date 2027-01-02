// The lightbox's Q and R (#3898): one tag on or off the picture the key was
// pressed on, decided from that picture's own tags, one press after another.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

// A server with case-sensitive tags that answers a turn later, so presses
// made together really do overlap.
let tagsOf;
let locked;
const later = () => new Promise((r) => setTimeout(r, 1));
const bulkFetchTags = vi.fn();
const bulkAddTag = vi.fn();
const bulkRemoveTag = vi.fn();
vi.mock("../api/tags", () => ({
  bulkFetchTags: (...a) => bulkFetchTags(...a),
  bulkAddTag: (...a) => bulkAddTag(...a),
  bulkRemoveTag: (...a) => bulkRemoveTag(...a),
}));

import { useNoticeStore } from "../stores/useNoticeStore";
import { useTagShortcuts } from "./useTagShortcuts";

const answer = (id) =>
  locked
    ? { picture_ids: [], skipped_locked: [id] }
    : { picture_ids: [id], skipped_locked: [] };

beforeEach(() => {
  setActivePinia(createPinia());
  vi.spyOn(console, "error").mockImplementation(() => {});
  tagsOf = { 1: ["bird"], 2: ["lion"] };
  locked = false;
  bulkFetchTags.mockReset().mockImplementation(async (ids) => {
    await later();
    return ids.map((id) => ({ id, tags: tagsOf[id].map((tag) => ({ tag })) }));
  });
  bulkAddTag.mockReset().mockImplementation(async ([id], tag) => {
    await later();
    if (!locked) tagsOf[id] = [...tagsOf[id], tag];
    return answer(id);
  });
  bulkRemoveTag.mockReset().mockImplementation(async ([id], tag) => {
    await later();
    if (!locked) tagsOf[id] = tagsOf[id].filter((t) => t !== tag);
    return answer(id);
  });
});

describe("useTagShortcuts", () => {
  it("adds the tag when it is missing and takes it off when it is there", async () => {
    const onApplied = vi.fn();
    const { toggle } = useTagShortcuts({ onApplied });
    await toggle(1, "portfolio");
    expect(tagsOf[1]).toEqual(["bird", "portfolio"]);
    await toggle(1, "portfolio");
    expect(tagsOf[1]).toEqual(["bird"]);
    expect(onApplied.mock.calls.map(([c]) => c)).toEqual([
      { tag: "portfolio", tags: ["portfolio"], pictureIds: [1], action: "add" },
      { tag: "portfolio", tags: ["portfolio"], pictureIds: [1], action: "remove" },
    ]);
  });

  it("takes off every stored spelling, as one undo step", async () => {
    tagsOf[1] = ["Portfolio", "bird", "PORTFOLIO"];
    await useTagShortcuts().toggle(1, "portfolio");
    expect(tagsOf[1]).toEqual(["bird"]);
    const batches = bulkRemoveTag.mock.calls.map((c) => c[2].batchId);
    expect(batches).toHaveLength(2);
    expect(batches[0]).toBeTruthy();
    expect(batches[1]).toBe(batches[0]);
  });

  it("takes off the form the server stored the key's tag in", async () => {
    // The server stores "long_hair" as "long hair".
    bulkAddTag.mockImplementationOnce(async ([id]) => {
      tagsOf[id] = [...tagsOf[id], "long hair"];
      return answer(id);
    });
    const { toggle } = useTagShortcuts();
    await toggle(1, "long_hair");
    expect(tagsOf[1]).toEqual(["bird", "long hair"]);
    await toggle(1, "long_hair");
    expect(tagsOf[1]).toEqual(["bird"]);
    expect(bulkAddTag).toHaveBeenCalledTimes(1);
    expect(bulkRemoveTag.mock.calls.map((c) => c[1])).toEqual(["long hair"]);
  });

  it("leaves a pending-retag marker alone", async () => {
    tagsOf[1] = ["__tag", "bird"];
    await useTagShortcuts().toggle(1, "tag");
    expect(bulkRemoveTag).not.toHaveBeenCalled();
    expect(tagsOf[1]).toEqual(["__tag", "bird", "tag"]);
  });

  it("ends where it began on two quick presses", async () => {
    const { toggle } = useTagShortcuts();
    await Promise.all([toggle(1, "portfolio"), toggle(1, "portfolio")]);
    expect(tagsOf[1]).toEqual(["bird"]);
    expect(bulkAddTag).toHaveBeenCalledTimes(1);
    expect(bulkRemoveTag).toHaveBeenCalledTimes(1);
  });

  it("adds a key's missing tags, and takes them all off once all are there", async () => {
    const onApplied = vi.fn();
    const { toggle } = useTagShortcuts({ onApplied });
    await toggle(1, ["portfolio", "Bird", "hero"]);
    expect(tagsOf[1]).toEqual(["bird", "portfolio", "hero"]);
    await toggle(1, ["portfolio", "Bird", "hero"]);
    expect(tagsOf[1]).toEqual([]);
    expect(onApplied.mock.calls.map(([c]) => c)).toEqual([
      { tag: "portfolio, hero", tags: ["portfolio", "hero"], pictureIds: [1], action: "add" },
      {
        tag: "portfolio, Bird, hero",
        tags: ["portfolio", "Bird", "hero"],
        pictureIds: [1],
        action: "remove",
      },
    ]);
    // Each press is one undo step.
    const batches = [...bulkAddTag.mock.calls, ...bulkRemoveTag.mock.calls].map(
      (c) => c[2].batchId,
    );
    expect(new Set(batches.slice(0, 2)).size).toBe(1);
    expect(new Set(batches.slice(2)).size).toBe(1);
  });

  it("tells the tags that landed when a later one fails", async () => {
    bulkAddTag.mockImplementationOnce(async ([id], tag) => {
      tagsOf[id] = [...tagsOf[id], tag];
      return answer(id);
    });
    bulkAddTag.mockRejectedValueOnce(new Error("offline"));
    const onApplied = vi.fn();
    await useTagShortcuts({ onApplied }).toggle(1, ["portfolio", "hero"]);
    expect(tagsOf[1]).toEqual(["bird", "portfolio"]);
    expect(onApplied.mock.calls.map(([c]) => c)).toEqual([
      { tag: "portfolio", tags: ["portfolio"], pictureIds: [1], action: "add" },
    ]);
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "Couldn't change the tags portfolio, hero: offline",
    ]);
  });

  it("leaves a tag that is already there when it only adds", async () => {
    tagsOf[1] = ["Portfolio"];
    await useTagShortcuts().toggle(1, "portfolio", { addOnly: true });
    expect(tagsOf[1]).toEqual(["Portfolio"]);
  });

  it("says a failure, and still runs the next press", async () => {
    bulkFetchTags.mockRejectedValueOnce(new Error("offline"));
    const { toggle } = useTagShortcuts();
    await Promise.all([toggle(1, "portfolio"), toggle(2, "portfolio")]);
    expect(tagsOf).toEqual({ 1: ["bird"], 2: ["lion", "portfolio"] });
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "Couldn't change the tag portfolio: offline",
    ]);
  });

  it("says a locked picture was left alone, and reports no change", async () => {
    locked = true;
    const onApplied = vi.fn();
    await useTagShortcuts({ onApplied }).toggle(1, "portfolio");
    expect(onApplied).not.toHaveBeenCalled();
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "Nothing was tagged; the picture is in a locked set.",
    ]);
  });
});
