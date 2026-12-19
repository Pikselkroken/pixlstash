import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useImportArrivalsStore } from "./useImportArrivalsStore";

function file(name, size = 10) {
  return new File([new Uint8Array(size)], name);
}

beforeEach(() => {
  setActivePinia(createPinia());
  URL.createObjectURL = vi.fn((f) => `blob:${f.name}`);
  URL.revokeObjectURL = vi.fn();
});

describe("useImportArrivalsStore (#2512)", () => {
  it("draws a tile per picture on the drop, keyed for the upload", () => {
    const store = useImportArrivalsStore();
    store.beginReading([file("cover.psd")]);
    const keys = store.begin(
      "r1",
      [file("a.png"), file("a.txt"), file("clip.mp4")],
      { bytesTotal: 30 },
    );

    expect(keys).toHaveLength(3);
    expect(new Set(keys).size).toBe(3);
    const run = store.runs[0];
    // The caption sidecar is streamed but is not a picture; the refused file
    // is a tile but is not part of what is being imported.
    expect(run.tiles.map((t) => [t.name, t.state])).toEqual([
      ["a.png", "uploading"],
      ["clip.mp4", "uploading"],
      ["cover.psd", "unsupported"],
    ]);
    expect(run.total).toBe(2);
    expect(run.counts.unsupported).toBe(1);
    expect(run.tiles[0].previewUrl).toBe("blob:a.png");
    // A video cannot be drawn by an <img>: it gets the named tile.
    expect(run.tiles[1].previewUrl).toBeNull();
    expect(store.reading.active).toBe(false);
  });

  it("marks each tile by its own outcome, and a zip by its best one", () => {
    const store = useImportArrivalsStore();
    const [a, b, c, zip] = store.begin("r1", [
      file("a.png"),
      file("b.png"),
      file("c.png"),
      file("pack.zip"),
    ]);
    store.markChecking("r1");
    const run = store.runs[0];
    expect(run.tiles.every((t) => t.state === "checking")).toBe(true);

    store.applyOutcomes("r1", [
      { key: a, outcome: "new", picture_id: null },
      { key: b, outcome: "duplicate", picture_id: 7 },
      { key: zip, outcome: "new", picture_id: null },
      { key: zip, outcome: "duplicate", picture_id: 8 },
    ]);
    store.applyOutcomes("r1", [
      { key: c, outcome: "scrapheaped", picture_id: 9 },
    ]);

    const byName = Object.fromEntries(run.tiles.map((t) => [t.name, t]));
    expect(byName["a.png"].state).toBe("new");
    expect(byName["b.png"]).toMatchObject({ state: "duplicate", pictureId: 7 });
    expect(byName["c.png"]).toMatchObject({
      state: "scrapheaped",
      pictureId: 9,
    });
    expect(byName["pack.zip"].state).toBe("new");
    expect(run.counts).toEqual({
      added: 2,
      duplicate: 2,
      scrapheaped: 1,
      unsupported: 0,
      failed: 0,
      cancelled: 0,
    });

    // A file the server could not read is not "not supported".
    store.applyOutcomes("r1", [{ key: a, outcome: "failed", picture_id: null }]);
    expect(run.counts.failed).toBe(1);
    expect(run.counts.unsupported).toBe(0);

    store.land("r1");
    expect(byName["a.png"].state).toBe("landed");
    expect(byName["b.png"].state).toBe("duplicate");
    expect(run.stage).toBe("landed");
  });

  it("keeps the reason a file failed on its tile", () => {
    const store = useImportArrivalsStore();
    const [song, broken, ok] = store.begin("r1", [
      file("song.mkv"),
      file("broken.png"),
      file("ok.png"),
    ]);
    store.markChecking("r1");

    store.applyOutcomes("r1", [
      { key: song, outcome: "failed", picture_id: null, reason: "sound_only" },
      {
        key: broken,
        outcome: "failed",
        picture_id: null,
        reason: "unreadable",
      },
      { key: ok, outcome: "new", picture_id: null, reason: null },
    ]);

    const run = store.runs[0];
    const byName = Object.fromEntries(run.tiles.map((t) => [t.name, t]));
    expect(byName["song.mkv"]).toMatchObject({
      state: "failed",
      reason: "sound_only",
    });
    expect(byName["broken.png"].reason).toBe("unreadable");
    expect(byName["ok.png"].reason).toBeUndefined();
    expect(run.counts.failed).toBe(2);
  });

  it("turns a file the server skipped at staging into a not-supported tile", () => {
    const store = useImportArrivalsStore();
    const files = [file("ok.png"), file("bad.png")];
    const keys = store.begin("r1", files);
    store.markSkipped("r1", keys, files, ["bad.png"]);
    const run = store.runs[0];
    expect(run.tiles.map((t) => t.state)).toEqual(["uploading", "unsupported"]);
    expect(run.total).toBe(1);
    expect(run.counts.unsupported).toBe(1);
  });

  it("turns a file the browser could not read into a could-not-be-read tile", () => {
    const store = useImportArrivalsStore();
    const files = [
      file("ok.png", 10),
      file("locked.png", 30),
      file("a.txt", 5),
    ];
    const keys = store.begin("r1", files, { bytesTotal: 45 });
    store.markUnreadable("r1", [keys[1], keys[2]], [files[1], files[2]]);
    const run = store.runs[0];
    // A caption has no tile until it cannot be read: its picture lands
    // without its tags, so the receipt names it.
    expect(run.tiles.map((t) => [t.name, t.state])).toEqual([
      ["ok.png", "uploading"],
      ["locked.png", "failed"],
      ["a.txt", "failed"],
    ]);
    expect(run.total).toBe(1);
    expect(run.counts.failed).toBe(2);
    expect(run.bytesTotal).toBe(10);
  });

  it("keeps a running import on navigation and lets a receipt go", () => {
    const store = useImportArrivalsStore();
    store.begin("running", [file("a.png")]);
    store.begin("finished", [file("b.png")]);
    store.land("finished");

    store.dismissFinished();

    expect(store.runs.map((run) => run.id)).toEqual(["running"]);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:b.png");
  });

  it("replaces a finished receipt with the next import, not under it", () => {
    const store = useImportArrivalsStore();
    store.begin("running", [file("a.png")]);
    store.begin("landed", [file("b.png")]);
    store.begin("failed", [file("c.png")]);
    store.land("landed");
    store.fail("failed", "boom");
    expect(store.runs).toHaveLength(3);

    store.begin("next", [file("d.png")]);

    expect(store.runs.map((run) => run.id)).toEqual(["next", "running"]);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:b.png");
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:c.png");
  });
});
