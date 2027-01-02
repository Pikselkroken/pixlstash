// VideoStoryboard - a clip's eleven frames in the lightbox's band (#2147).

import { describe, it, expect, vi } from "vitest";
import { mount } from "@vue/test-utils";

import VideoStoryboard from "./VideoStoryboard.vue";

const SRC = "/api/v1/pictures/storyboards/7.webp";

function mountBoard(props = {}) {
  return mount(VideoStoryboard, {
    props: { src: SRC, length: 5, origin: 0, media: video(), ...props },
  });
}

function video() {
  return document.createElement("video");
}

async function playTo(wrapper, seconds) {
  const media = wrapper.props("media");
  media.currentTime = seconds;
  media.dispatchEvent(new Event("timeupdate"));
  await wrapper.vm.$nextTick();
}

async function loadSprite(wrapper, width = 11 * 320, height = 180) {
  const probe = wrapper.find("img.storyboard-probe");
  Object.defineProperty(probe.element, "naturalWidth", { value: width });
  Object.defineProperty(probe.element, "naturalHeight", { value: height });
  await probe.trigger("load");
}

describe("VideoStoryboard", () => {
  it("draws eleven tiles, and tile i seeks the video to length * i / 10", async () => {
    const w = mountBoard({ length: 5 });
    const media = w.props("media");
    const tiles = w.findAll("button.storyboard-tile");
    expect(tiles).toHaveLength(11);
    const seeks = [];
    for (const i of [0, 6, 10]) {
      await tiles[i].trigger("click");
      seeks.push(media.currentTime);
    }
    expect(seeks).toEqual([0, 3, 5]);
    expect(tiles[6].attributes("aria-label")).toBe("Seek to 0:03.0");
  });

  it("counts a clip that starts after 0 s from its first frame", async () => {
    // The browser keeps the stream's own times: this clip's first frame is
    // at 5 s and its last at 15 s, and a seek to t shows the frame at t.
    const w = mountBoard({ length: 10, origin: 5 });
    const media = w.props("media");
    const tiles = w.findAll("button.storyboard-tile");
    const seeks = [];
    for (const i of [0, 6, 10]) {
      await tiles[i].trigger("click");
      seeks.push(media.currentTime);
    }
    expect(seeks).toEqual([5, 11, 15]);
    expect(tiles[6].attributes("aria-label")).toBe("Seek to 0:06");
    await playTo(w, 9.6);
    const current = tiles.findIndex(
      (t) => t.attributes("aria-current") === "true",
    );
    expect(current).toBe(5);
    expect(w.find(".storyboard-playhead").attributes("style")).toContain(
      `--at: ${4.6 / 10}`,
    );
  });

  it("spaces the tiles over the server's length, not the browser's duration", async () => {
    // The browser can report a clip short of its end until it has played;
    // the tiles were made over the whole clip.
    const w = mountBoard({ length: 10, origin: 5 });
    const media = w.props("media");
    Object.defineProperty(media, "duration", { value: 10 });
    await w.findAll("button.storyboard-tile")[10].trigger("click");
    expect(media.currentTime).toBe(15);
  });

  it("does not seek until the video has shown its first frame", async () => {
    const w = mountBoard({ length: 10, origin: null });
    const tiles = w.findAll("button.storyboard-tile");
    await tiles[4].trigger("click");
    expect(w.props("media").currentTime).toBe(0);
    expect(tiles[4].attributes("aria-disabled")).toBe("true");
    await w.setProps({ origin: 5 });
    await tiles[4].trigger("click");
    expect(w.props("media").currentTime).toBe(9);
  });

  it("marks the tile nearest the playing time as current", async () => {
    const w = mountBoard({ length: 10 });
    const current = () =>
      w
        .findAll("button.storyboard-tile")
        .findIndex((t) => t.attributes("aria-current") === "true");
    expect(current()).toBe(0);
    await playTo(w, 4.6);
    expect(current()).toBe(5);
    await playTo(w, 10);
    expect(current()).toBe(10);
  });

  it("does not seek, focus or mark a tile while the clip has no length", async () => {
    const w = mountBoard({ length: null });
    const tiles = w.findAll("button.storyboard-tile");
    await tiles[4].trigger("click");
    expect(w.props("media").currentTime).toBe(0);
    expect(tiles[4].attributes("tabindex")).toBe("-1");
    expect(tiles[4].attributes("aria-disabled")).toBe("true");
    expect(tiles.some((t) => t.attributes("aria-current"))).toBe(false);
    expect(w.find(".storyboard-playhead").exists()).toBe(false);
  });

  it("hides the whole strip and says so when the storyboard 404s", async () => {
    const w = mountBoard();
    await w.find("img.storyboard-probe").trigger("error");
    expect(w.find(".storyboard").exists()).toBe(false);
    expect(w.emitted("unavailable")).toHaveLength(1);
  });

  it("takes the frame's shape from the sprite and draws frames only once loaded", async () => {
    const w = mountBoard();
    expect(w.find(".storyboard-frame").exists()).toBe(false);
    await loadSprite(w, 11 * 320, 180);
    expect(w.findAll(".storyboard-frame")).toHaveLength(11);
    const style = w.find(".storyboard").attributes("style");
    expect(style).toContain(`--frame-aspect: ${320 / 180}`);
    expect(style).toContain(SRC);
  });

  it("lifts the hovered tile's whole frame with its time and place", async () => {
    const w = mountBoard({ length: 5 });
    await loadSprite(w);
    await w.findAll("button.storyboard-tile")[8].trigger("mouseenter");
    const preview = w.find(".storyboard-preview");
    expect(preview.text()).toContain("Seek to 0:04");
    expect(preview.text()).toContain("9 / 11");
    await w.findAll("button.storyboard-tile")[8].trigger("mouseleave");
    expect(w.find(".storyboard-preview").exists()).toBe(false);
  });

  it("names a different moment on every tile of a short clip, the one it seeks to", async () => {
    const labels = (w) =>
      w.findAll("button.storyboard-tile").map((t) => t.attributes("aria-label"));
    const twoSeconds = mountBoard({ length: 2 });
    expect(labels(twoSeconds)).toEqual(
      [0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20].map(
        (tenths) => `Seek to 0:${String(Math.floor(tenths / 10)).padStart(2, "0")}.${tenths % 10}`,
      ),
    );
    await loadSprite(twoSeconds);
    await twoSeconds.findAll("button.storyboard-tile")[7].trigger("mouseenter");
    expect(twoSeconds.find(".storyboard-preview").text()).toContain("Seek to 0:01.4");
    // Under a second the tiles are hundredths apart; float error (a 0.7 s
    // clip's second tile is at 0.0699... s) does not cost a step.
    expect(labels(mountBoard({ length: 0.7 })).slice(0, 4)).toEqual([
      "Seek to 0:00.00",
      "Seek to 0:00.07",
      "Seek to 0:00.14",
      "Seek to 0:00.21",
    ]);
    for (const length of [0.7, 2.5, 9, 10, 75]) {
      expect(new Set(labels(mountBoard({ length }))).size).toBe(11);
    }
    // A second or more apart, the tiles keep whole seconds.
    expect(labels(mountBoard({ length: 10 }))[6]).toBe("Seek to 0:06");
  });

  it("stops following a video it no longer has", async () => {
    const w = mountBoard({ length: 10 });
    const old = w.props("media");
    await w.setProps({ media: video() });
    old.currentTime = 9;
    old.dispatchEvent(new Event("timeupdate"));
    await w.vm.$nextTick();
    const current = w
      .findAll("button.storyboard-tile")
      .findIndex((t) => t.attributes("aria-current") === "true");
    expect(current).toBe(0);
  });

  describe("the waveform lane (#2807)", () => {
    // Four audio seconds of a ten-second clip: the peaks span 40% of the lane.
    const WAVE = { duration: 4, peaks: Array.from({ length: 512 }, () => 0.5) };
    const lane = (w) => w.find(".storyboard-lane");

    function laneAt(w, left, width) {
      lane(w).element.getBoundingClientRect = () => ({ left, width });
    }

    it("seeks the video to the clicked point of the clip's length", async () => {
      const w = mountBoard({ length: 10, waveform: WAVE });
      laneAt(w, 100, 500);
      await lane(w).trigger("click", { clientX: 225 });
      expect(w.props("media").currentTime).toBe(2.5);
    });

    it("counts the lane from the first frame of a clip that starts after 0 s", async () => {
      const w = mountBoard({ length: 10, origin: 5, waveform: WAVE });
      laneAt(w, 100, 500);
      await lane(w).trigger("click", { clientX: 225 });
      expect(w.props("media").currentTime).toBe(7.5);
      await lane(w).trigger("keydown", { key: "ArrowRight" });
      expect(w.props("media").currentTime).toBe(8.5);
      await lane(w).trigger("keydown", { key: "End" });
      expect(w.props("media").currentTime).toBe(15);
      await lane(w).trigger("keydown", { key: "Home" });
      expect(w.props("media").currentTime).toBe(5);
      await playTo(w, 11);
      expect(lane(w).attributes()).toMatchObject({
        "aria-valuenow": "6",
        "aria-valuemax": "10",
        "aria-valuetext": "0:06",
      });
    });

    it("steps a second with the arrows, and the keys stop at the lane", async () => {
      const w = mountBoard({ length: 10, waveform: WAVE });
      await playTo(w, 3);
      const right = new KeyboardEvent("keydown", {
        key: "ArrowRight",
        bubbles: true,
        cancelable: true,
      });
      // The lightbox steps through the set on a window-level arrow.
      const stepped = vi.fn();
      document.body.appendChild(w.element);
      window.addEventListener("keydown", stepped);
      lane(w).element.dispatchEvent(right);
      window.removeEventListener("keydown", stepped);
      w.element.remove();
      expect(w.props("media").currentTime).toBe(4);
      expect(right.defaultPrevented).toBe(true);
      expect(stepped).not.toHaveBeenCalled();
      await lane(w).trigger("keydown", { key: "ArrowLeft" });
      await lane(w).trigger("keydown", { key: "ArrowLeft" });
      expect(w.props("media").currentTime).toBe(2);
      await lane(w).trigger("keydown", { key: "End" });
      expect(w.props("media").currentTime).toBe(10);
    });

    it("is a slider that says where the clip is, as m:ss", async () => {
      const w = mountBoard({ length: 75, waveform: WAVE });
      await playTo(w, 62);
      expect(lane(w).attributes()).toMatchObject({
        role: "slider",
        "aria-valuenow": "62",
        "aria-valuemax": "75",
        "aria-valuetext": "1:02",
        tabindex: "0",
      });
    });

    it("spans the audio's share of the video's length, played bars first", async () => {
      const w = mountBoard({ length: 10, waveform: WAVE });
      await playTo(w, 2);
      expect(w.find("svg.storyboard-wave").attributes("style")).toContain("width: 40%");
      const bars = w.findAll("svg.storyboard-wave rect");
      expect(bars).toHaveLength(128);
      // 2 s of 4 audio seconds: the first half of the bars has played.
      expect(bars.filter((b) => b.classes("played"))).toHaveLength(64);
    });

    it("draws no lane, and still the frames, for a silent or unread clip", () => {
      for (const waveform of [
        null,
        { duration: null, peaks: null },
        { duration: 4, peaks: null },
        { duration: 4, peaks: [] },
      ]) {
        const w = mountBoard({ waveform });
        expect(lane(w).exists()).toBe(false);
        expect(w.findAll("button.storyboard-tile")).toHaveLength(11);
      }
    });

    it("draws a refused clip's lane on its copy's length, and never seeks", async () => {
      const w = mountBoard({
        length: null,
        origin: null,
        clipLength: 8,
        waveform: WAVE,
      });
      expect(lane(w).attributes("aria-disabled")).toBe("true");
      expect(w.find("svg.storyboard-wave").attributes("style")).toContain("width: 50%");
      laneAt(w, 0, 100);
      await lane(w).trigger("click", { clientX: 50 });
      await lane(w).trigger("keydown", { key: "ArrowRight" });
      expect(w.props("media").currentTime).toBe(0);
    });
  });
});
