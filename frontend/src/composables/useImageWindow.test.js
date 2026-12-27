// The lightbox's off-screen pictures (#3879): loaded in order, two at a time,
// joined rather than fetched twice, and cancelled once out of reach. jsdom
// loads no images, so `Image` is a fake the test finishes by hand.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useImageWindow } from "./useImageWindow";

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

let images = [];
class FakeImage {
  constructor() {
    this.decode = vi.fn(async () => {});
  }
  set src(url) {
    this.current = url;
    if (!url) return;
    this.url = url;
    images.push(this);
  }
  get src() {
    return this.current;
  }
}

const started = () => images.map((img) => img.url);
const cancelled = () =>
  images.filter((img) => img.src === "").map((img) => img.url);
const imageOf = (url) => images.findLast((img) => img.url === url);
const finish = async (url) => {
  imageOf(url).onload();
  await flush();
};
const want = (...urls) => urls.map((url) => ({ url, decode: false }));

let imageWindow;
let warn;
beforeEach(() => {
  images = [];
  vi.stubGlobal("Image", FakeImage);
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  imageWindow = useImageWindow({ parallel: 2 });
});
afterEach(() => {
  vi.unstubAllGlobals();
  warn.mockRestore();
});

describe("useImageWindow", () => {
  it("loads the neighbours in order, two at a time, once started", async () => {
    imageWindow.plan("now", want("a", "b", "c", "d"));
    expect(started()).toEqual([]);
    imageWindow.start();
    expect(started()).toEqual(["a", "b"]);
    // Again, with two running: nothing more, and nothing twice.
    imageWindow.start();
    expect(started()).toEqual(["a", "b"]);
    await finish("b");
    expect(started()).toEqual(["a", "b", "c"]);
    await finish("a");
    await finish("c");
    await finish("d");
    imageWindow.plan("now", want("a", "b", "c", "d"));
    imageWindow.start();
    expect(started()).toEqual(["a", "b", "c", "d"]);
  });

  it("starts nothing more between a new plan and its start", async () => {
    imageWindow.plan("now", want("a", "b", "c"));
    imageWindow.start();
    imageWindow.plan("next", want("a", "b", "c"));
    await finish("a");
    expect(started()).toEqual(["a", "b"]);
    imageWindow.start();
    expect(started()).toEqual(["a", "b", "c"]);
  });

  it("cancels what left the window and keeps the rest", () => {
    imageWindow.ready("now", 1000);
    imageWindow.plan("now", want("a", "b"));
    imageWindow.start();
    imageWindow.plan("now", want("b", "c"));
    expect(cancelled()).toEqual(["a"]);
    imageWindow.start();
    expect(started()).toEqual(["now", "a", "b", "c"]);
  });

  it("puts a picture passed before it loaded back in the queue", () => {
    for (const url of ["p1", "p2", "p3", "now"]) imageWindow.ready(url, 1000);
    imageWindow.plan("now", want("p3", "p2", "p1"));
    expect(cancelled()).toEqual(["p1", "p2", "p3"]);
    imageWindow.start();
    expect(started().slice(4)).toEqual(["p3", "p2"]);
  });

  it("joins a load in progress, and decodes before it is ready", async () => {
    imageWindow.plan("now", want("a"));
    imageWindow.start();
    const done = vi.fn();
    imageWindow.ready("a", 1000).then(done);
    expect(started()).toEqual(["a"]);
    let decoded;
    imageOf("a").decode = vi.fn(() => new Promise((r) => (decoded = r)));
    await finish("a");
    expect(done).not.toHaveBeenCalled();
    decoded();
    await flush();
    expect(done).toHaveBeenCalled();
  });

  it("is ready on an error, a cancel and a timeout too", async () => {
    const failing = imageWindow.ready("broken", 60_000);
    imageOf("broken").onerror();
    await failing;

    const dropped = imageWindow.ready("passed", 60_000);
    imageWindow.plan("now", []);
    await dropped;
    expect(cancelled()).toEqual(["passed"]);

    // Still loading, so the picture can arrive after the caller gave up.
    await imageWindow.ready("slow", 1);
    expect(imageOf("slow").src).toBe("slow");
    await imageWindow.ready("", 60_000);
  });

  it("decodes only what is marked, also when it is marked later", async () => {
    imageWindow.plan("now", [
      { url: "a", decode: true },
      { url: "b", decode: false },
    ]);
    imageWindow.start();
    await finish("a");
    await finish("b");
    expect(imageOf("a").decode).toHaveBeenCalledTimes(1);
    expect(imageOf("b").decode).not.toHaveBeenCalled();

    const both = ["a", "b"].map((url) => ({ url, decode: true }));
    for (let i = 0; i < 2; i += 1) {
      imageWindow.plan("now", both);
      imageWindow.start();
    }
    expect(imageOf("a").decode).toHaveBeenCalledTimes(1);
    expect(imageOf("b").decode).toHaveBeenCalledTimes(1);
    expect(started()).toEqual(["a", "b"]);

    // After a step, again, as the browser may have dropped the pixels: but
    // only once the picture stepped to is up.
    imageWindow.plan("now", [...both, ...want("c")]);
    imageWindow.start();
    imageWindow.plan("next", [...both, ...want("c")]);
    await finish("c");
    expect(imageOf("a").decode).toHaveBeenCalledTimes(1);
    imageWindow.start();
    expect(imageOf("a").decode).toHaveBeenCalledTimes(2);
  });

  it("names the picture it could not decode", async () => {
    const err = new Error("bad data");
    imageWindow.plan("now", [{ url: "a", decode: true }]);
    imageWindow.start();
    imageOf("a").decode = vi.fn(async () => {
      throw err;
    });
    await finish("a");
    expect(warn).toHaveBeenCalledWith(expect.any(String), "a", err);
  });

  it("goes on past a failed load, and tries it again after a step", () => {
    imageWindow.plan("now", want("a", "b", "c"));
    imageWindow.start();
    imageOf("a").onerror();
    expect(started()).toEqual(["a", "b", "c"]);
    imageOf("b").onload();
    imageOf("c").onload();
    // The same picture is open: a load that just failed is left alone.
    imageWindow.plan("now", want("a", "b", "c"));
    imageWindow.start();
    expect(started()).toEqual(["a", "b", "c"]);
    imageWindow.plan("next", want("a", "b", "c"));
    imageWindow.start();
    expect(started()).toEqual(["a", "b", "c", "a"]);
  });

  it("lets go of everything on clear", async () => {
    const waiting = imageWindow.ready("now", 60_000);
    imageWindow.plan("now", want("a", "b", "c"));
    imageWindow.start();
    imageWindow.clear();
    await waiting;
    expect(cancelled()).toEqual(["now", "a", "b"]);
    imageWindow.start();
    expect(started()).toEqual(["now", "a", "b"]);
  });
});
