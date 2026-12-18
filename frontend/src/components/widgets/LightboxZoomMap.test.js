// The lightbox's map of a zoomed picture (#3880): which face its button
// offers, when the button holds back, and the flash on landing on a picture.

import { afterEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import LightboxZoomMap from "./LightboxZoomMap.vue";

enableAutoUnmount(afterEach);
afterEach(() => vi.useRealTimers());

const PICTURE = { id: "7", src: "/7.jpg", width: 1600, height: 1200 };
const ALL = { left: 0, top: 0, right: 1, bottom: 1 };
const MIDDLE = { left: 0.4, top: 0.4, right: 0.6, bottom: 0.6 };

const face = (label, left, size = 0.1, named = false) => ({
  label,
  named,
  box: { left, top: 0, right: left + size, bottom: size },
});

function mountMap(props = {}) {
  return mount(LightboxZoomMap, {
    props: {
      shown: true,
      picture: PICTURE,
      frame: MIDDLE,
      faces: [],
      stageHeight: 700,
      ...props,
    },
    attachTo: document.body,
    global: { stubs: { "v-icon": true, Tooltip: true } },
  });
}

const offer = (w) => w.find(".zoom-map-face");
const arrow = (w, name) => w.find(`button[aria-label="${name}"]`);

describe("LightboxZoomMap", () => {
  it("shows only while zoomed, and asks to zoom out on a click", async () => {
    const w = mountMap({ shown: false });
    expect(w.find(".zoom-map").exists()).toBe(false);
    await w.setProps({ shown: true });
    await w.find(".zoom-map-out").trigger("click");
    expect(w.emitted("zoom-out")).toHaveLength(1);
  });

  it("frames the part on screen", () => {
    const style = mountMap().find(".zoom-map-frame").element.style;
    expect(parseFloat(style.left)).toBeCloseTo(40);
    expect(parseFloat(style.width)).toBeCloseTo(20);
  });

  it("offers the largest face of a person before a larger unnamed one", () => {
    const w = mountMap({
      faces: [
        face("Face 1", 0, 0.3),
        face("Ingrid’s face", 0.3, 0.05, true),
        face("Maya’s face", 0.7, 0.1, true),
      ],
    });
    expect(offer(w).text()).toBe("Zoom to Maya’s face");
  });

  it("offers the largest face when nobody is named", () => {
    const w = mountMap({ faces: [face("Face 1", 0), face("Face 2", 0.7, 0.2)] });
    expect(offer(w).text()).toBe("Zoom to Face 2");
  });

  it("offers a face under 75% on screen, and not one at 75%", async () => {
    const w = mountMap({ faces: [face("Face 1", 0, 0.4)] });
    await w.setProps({ frame: { ...ALL, left: 0.1 } });
    expect(offer(w).exists()).toBe(false);
    await w.setProps({ frame: { ...ALL, left: 0.11 } });
    expect(offer(w).exists()).toBe(true);
  });

  it("the arrows step left to right, round the end, and need two faces", async () => {
    // Numbered out of their order on the picture, which is 1, 3, 2.
    const faces = [face("Face 1", 0), face("Face 2", 0.8), face("Face 3", 0.5, 0.2)];
    const w = mountMap({ faces });
    const seen = [offer(w).text()];
    for (let i = 0; i < 3; i += 1) {
      await arrow(w, "Next face").trigger("click");
      seen.push(offer(w).text());
    }
    expect(seen.map((text) => text.at(-1))).toEqual(["3", "2", "1", "3"]);
    await arrow(w, "Previous face").trigger("click");
    expect(offer(w).text()).toBe("Zoom to Face 1");

    await w.setProps({ faces: faces.slice(0, 1) });
    expect(offer(w).exists()).toBe(true);
    expect(arrow(w, "Next face").exists()).toBe(false);
  });

  it("offers the next face along once the one zoomed to is on screen", async () => {
    const faces = [face("Face 1", 0), face("Face 2", 0.4, 0.2), face("Face 3", 0.8)];
    const w = mountMap({ faces, frame: { left: 0, top: 0.9, right: 1, bottom: 1 } });
    await offer(w).trigger("click");
    expect(w.emitted("zoom-to-face")).toEqual([[1]]);
    await w.setProps({ frame: { left: 0.35, top: 0, right: 0.65, bottom: 0.3 } });
    expect(offer(w).text()).toBe("Zoom to Face 3");
  });

  it("offers to pin the face zoomed in on, not the larger or named one away", async () => {
    const faces = [face("Face 1", 0.45, 0.1), face("Maya’s face", 0, 0.3, true)];
    const w = mountMap({
      faces,
      frame: { left: 0.4, top: 0, right: 0.6, bottom: 0.2 },
    });
    expect(offer(w).text()).toBe("Zoom to Maya’s face");
    const pin = w.find(".zoom-map-pin");
    expect(pin.text()).toBe("Pin Face 1");
    await pin.trigger("click");
    expect(w.emitted("pin")).toEqual([[0]]);
  });

  it("offers no pin with no face zoomed in on", () => {
    const w = mountMap({ faces: [face("Face 1", 0)] });
    expect(w.find(".zoom-map-pin").exists()).toBe(false);
  });

  it("while pinned the row says who, and a press on it ends it", async () => {
    const w = mountMap({
      faces: [face("Face 1", 0)],
      frame: { left: 0, top: 0, right: 0.2, bottom: 0.2 },
      pinned: "Pinned to Maya",
    });
    const row = w.find(".zoom-map-pinned");
    expect(row.text()).toBe("Pinned to Maya");
    expect(w.find(".zoom-map-pin").exists()).toBe(false);
    await row.trigger("click");
    expect(w.emitted("unpin")).toHaveLength(1);
  });

  it("keeps the way off at fit, with no map and no Zoom out", () => {
    const w = mountMap({ zoomed: false, pinned: "No face here" });
    expect(w.find(".zoom-map-pinned").exists()).toBe(true);
    expect(w.find(".zoom-map-out").exists()).toBe(false);
  });

  it("hands focus back when the last face's button goes", async () => {
    const w = mountMap({
      faces: [face("Face 1", 0)],
      "onZoom-to-face": () => w.setProps({ frame: ALL }),
    });
    offer(w).element.focus();
    await offer(w).trigger("click");
    await vi.waitFor(() => expect(w.emitted("focus-lost")).toHaveLength(1));
  });

  it("waits for the faces, keeping its width, then offers them", async () => {
    const w = mountMap({ faces: [face("Face 1", 0)] });
    expect(w.find(".zoom-map--wide").exists()).toBe(true);
    await w.setProps({ faces: null });
    expect(offer(w).exists()).toBe(false);
    expect(w.find(".zoom-map--wide").exists()).toBe(true);
    await w.setProps({ faces: [] });
    expect(w.find(".zoom-map--wide").exists()).toBe(false);
  });

  it("collapsed, only its button is left, and it keeps the keyboard", async () => {
    const w = mountMap({ faces: [face("Face 1", 0)] });
    const toggle = arrow(w, "Collapse the map");
    toggle.element.focus();
    await toggle.trigger("click");
    expect(w.emitted("toggle")).toHaveLength(1);
    await w.setProps({ collapsed: true });
    expect(w.findAll("button")).toHaveLength(1);
    const expand = arrow(w, "Show the map");
    expect(expand.attributes("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(expand.element);
    expect(w.emitted("focus-lost")).toBeUndefined();
    expand.element.dispatchEvent(new MouseEvent("click", { detail: 1 }));
    expect(w.emitted("focus-lost")).toHaveLength(1);
  });

  it("collapsed, the button still says who is pinned", () => {
    const w = mountMap({ collapsed: true, pinned: "Pinned to Maya" });
    expect(arrow(w, "Pinned to Maya. Show the map").exists()).toBe(true);
    expect(w.find(".zoom-map-pin-mark").exists()).toBe(true);
  });

  it("collapsed, landing on another picture does not flash", async () => {
    const w = mountMap({ collapsed: true });
    await w.setProps({ picture: { ...PICTURE, id: "8" } });
    expect(w.find(".zoom-map--flash").exists()).toBe(false);
  });

  it("has no map on a video, just the way out", () => {
    const w = mountMap({ picture: { ...PICTURE, src: "", video: true } });
    expect(w.find(".zoom-map-picture").exists()).toBe(false);
    expect(w.find(".zoom-map-out").text()).toContain("Zoom out");
  });

  it("flashes once per landing, and stepping on does not restart it", async () => {
    vi.useFakeTimers();
    const w = mountMap();
    const lit = () => w.find(".zoom-map--flash").exists();
    expect(lit()).toBe(false);
    await w.setProps({ picture: { ...PICTURE, id: "8" } });
    expect(lit()).toBe(true);
    await vi.advanceTimersByTimeAsync(300);
    await w.setProps({ picture: { ...PICTURE, id: "9" } });
    await vi.advanceTimersByTimeAsync(210);
    expect(lit()).toBe(false);
  });

  it("does not flash for the same picture turned, or one landing unzoomed", async () => {
    const w = mountMap();
    await w.setProps({ picture: { ...PICTURE, src: "/7.jpg?v=o6" } });
    expect(w.find(".zoom-map--flash").exists()).toBe(false);
    await w.setProps({ shown: false, picture: { ...PICTURE, id: "8" } });
    await w.setProps({ shown: true });
    expect(w.find(".zoom-map--flash").exists()).toBe(false);
  });
});
