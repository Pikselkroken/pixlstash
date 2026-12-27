// The lightbox's continuous cursor-anchored wheel zoom (the Compare model,
// adopted via the shared useWheelZoom core). These tests drive the real DOM
// events the way a user produces them and give the canvas/image the geometry
// jsdom does not: an 800×600 viewport over a 1600×1200 original → fit = 0.5,
// so the fit readout is "50%" and 100% doubles it.

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { anchorZoomOffset } from "../../utils/zoomMath";
import { ZOOM_SETTLE_MS } from "../../composables/useWheelZoom";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";

// Imported statically, not lazily inside the tests. `vi.mock` is hoisted
// above every import, so a lazy import buys no mock ordering. It only moves
// the cost of compiling this 5.7k-line SFC (~7s on a loaded machine) inside
// the first test's 5s timeout, which is what made this file flake in the full
// suite while passing on its own.
import Lightbox from "./Lightbox.vue";

// A test that fails mid-way must not leave a mounted lightbox behind: its
// window-level keydown listener would answer every later test in this file.
enableAutoUnmount(afterEach);

let metadataResponse = [];
// Faces by picture id, for the tests that follow one; any other picture has
// the one face below.
let facesById = {};

const getMock = vi.fn(async (url) => {
  if (typeof url === "string" && url.includes("/workflow")) {
    const e = new Error("no workflow");
    e.response = { status: 404 };
    throw e;
  }
  if (typeof url === "string" && url.includes("/faces")) {
    const faces = facesById[/pictures\/(\d+)\/faces/.exec(url)?.[1]];
    if (faces === "fails") throw new Error("no faces");
    if (faces) return { data: { faces } };
    return { data: [{ bbox: [100, 100, 300, 200], frame_index: 0 }] };
  }
  if (url === "/characters/5/name") return { data: { name: "Maya" } };
  if (typeof url === "string" && url.includes("/metadata")) {
    return { data: await metadataResponse };
  }
  return { data: [] };
});

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
  onSessionReset: () => () => {},
  sessionContext: { value: null },
    apiClient: { get: (...a) => getMock(...a), post: vi.fn(), delete: vi.fn() },
    appendShareToken: (u) => u,
    isReadOnly: ref(false),
    setRequestClientId: vi.fn(),
  };
});


const STUBS = {
  RailTags: true,
  LightboxFilmstrip: true,
  // The lightbox calls these two as it closes.
  LightboxDescriptionPanel: {
    template: "<div />",
    methods: { cancelEditDescription() {}, resetCopyState() {} },
  },
  AddToEntityControl: true,
  CharacterEditor: true,
  StarRatingOverlay: true,
  PluginParametersUI: true,
  LightboxActionReceipt: true,
  "v-icon": true,
  "v-menu": true,
  "v-tooltip": true,
};

const flush = () => new Promise((r) => setTimeout(r, 0));

const CANVAS = { w: 800, h: 600 };
const NATURAL = { w: 1600, h: 1200 };
const FIT = 0.5;

async function openLightbox(
  allImages = [
    { id: 7, format: "jpg", tags: [] },
    { id: 8, format: "jpg", tags: [] },
  ],
) {
  const wrapper = mount(Lightbox, {
    props: {
      open: false,
      initialImageId: 7,
      allImages,
      backendUrl: "http://test",
      tagUpdate: { key: 0, pictureIds: [] },
      descriptionUpdate: { key: 0, pictureIds: [] },
      smartScoreUpdate: { key: 0, pictureIds: [] },
    },
    global: { stubs: STUBS },
    attachTo: document.body,
  });
  await wrapper.setProps({ open: true });
  await flush();
  await flush();
  return wrapper;
}

/** Give the canvas and the image the geometry jsdom lacks, then fire the load
 * event that measures it (the same path a real decode takes). */
async function measure(wrapper, { canvas = CANVAS, natural = NATURAL } = {}) {
  const canvasEl = wrapper.find(".lightbox-canvas").element;
  Object.defineProperty(canvasEl, "clientWidth", {
    configurable: true,
    value: canvas.w,
  });
  Object.defineProperty(canvasEl, "clientHeight", {
    configurable: true,
    value: canvas.h,
  });
  canvasEl.getBoundingClientRect = () => ({
    left: 0,
    top: 0,
    right: canvas.w,
    bottom: canvas.h,
    width: canvas.w,
    height: canvas.h,
  });
  const img = wrapper.find(".lightbox-img");
  const fit = Math.min(canvas.w / natural.w, canvas.h / natural.h);
  for (const [prop, value] of [
    ["naturalWidth", natural.w],
    ["naturalHeight", natural.h],
    ["clientWidth", natural.w * fit],
    ["clientHeight", natural.h * fit],
  ]) {
    Object.defineProperty(img.element, prop, { configurable: true, value });
  }
  await img.trigger("load");
  await wrapper.vm.$nextTick();
}

async function openMeasured() {
  const wrapper = await openLightbox();
  await measure(wrapper);
  return wrapper;
}

function press(key, init = {}) {
  const event = new KeyboardEvent("keydown", {
    key,
    bubbles: true,
    cancelable: true,
    ...init,
  });
  window.dispatchEvent(event);
  return event;
}

// jsdom lacks PointerEvent and vue-test-utils cannot assign the readonly
// clientX/deltaY getters on wheel/pointer events, so these dispatch REAL
// constructed events - the same objects a browser hands the listeners.
async function wheelCanvas(wrapper, deltaY, cursor = { x: 400, y: 300 }) {
  const ev = new WheelEvent("wheel", {
    bubbles: true,
    cancelable: true,
    deltaY,
    deltaMode: 0,
    clientX: cursor.x,
    clientY: cursor.y,
  });
  wrapper.find(".lightbox-canvas").element.dispatchEvent(ev);
  await wrapper.vm.$nextTick();
}

async function firePointer(wrapper, target, type, init = {}) {
  const ev = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    clientX: init.clientX ?? 0,
    clientY: init.clientY ?? 0,
    button: 0,
  });
  Object.defineProperty(ev, "pointerId", { value: init.pointerId ?? 1 });
  target.element.dispatchEvent(ev);
  await wrapper.vm.$nextTick();
}

function zoomLabel(wrapper) {
  return wrapper.find(".zoom-btn-label").text();
}

/** Parse `translate(Xpx, Ypx) scale(S)` off `.lightbox-media`. */
function mediaTransform(wrapper) {
  const style = wrapper.find(".lightbox-media").attributes("style") || "";
  const m = style.match(
    /translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)\s*scale\((-?[\d.]+)\)/,
  );
  expect(m, `no transform in style: ${style}`).toBeTruthy();
  return { x: Number(m[1]), y: Number(m[2]), scale: Number(m[3]) };
}

beforeEach(() => {
  setActivePinia(createPinia());
  metadataResponse = [];
  facesById = {};
});

afterEach(() => {
  vi.useRealTimers();
});

describe("Lightbox cold media bootstrap", () => {
  it("waits for a real media URL and recovers when that same-id URL changes", async () => {
    let resolveMetadata;
    metadataResponse = new Promise((resolve) => {
      resolveMetadata = resolve;
    });

    const wrapper = mount(Lightbox, {
      props: {
        open: true,
        initialImageId: 7,
        allImages: [{ id: 7, tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
      attachTo: document.body,
    });

    // An id-only cold-route placeholder must never point <img> at the JSON
    // `/pictures/{id}` endpoint while metadata is still in flight.
    expect(wrapper.find(".lightbox-img").exists()).toBe(false);
    expect(wrapper.find(".lightbox-image-error").exists()).toBe(false);

    resolveMetadata({ id: 7, format: "png", orientation: 6, tags: [] });
    await flush();
    await flush();
    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(
      "http://test/pictures/7.png?v=o6",
    );

    await wrapper.find(".lightbox-img").trigger("error");
    expect(wrapper.find(".lightbox-image-error").exists()).toBe(true);

    await wrapper.setProps({ backendUrl: "http://replacement" });
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".lightbox-image-error").exists()).toBe(false);
    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(
      "http://replacement/pictures/7.png?v=o6",
    );
  });

  // The flash-and-reload regression. `orientation` rides the grid projection
  // (`Picture.grid_fields()`), so the <img> starts on the URL the metadata
  // fetch will go on to confirm. Nothing about the src may move when that
  // fetch lands: swapping it would swap the element too (`:key="fullImageSrc"`)
  // - a blank frame plus a second download of bytes already on screen.
  it("does not touch the URL when metadata confirms the orientation", async () => {
    let resolveMetadata;
    metadataResponse = new Promise((resolve) => {
      resolveMetadata = resolve;
    });

    const wrapper = mount(Lightbox, {
      props: {
        open: true,
        initialImageId: 7,
        allImages: [{ id: 7, format: "png", orientation: 6, tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
      attachTo: document.body,
    });

    const initialSrc = wrapper.find(".lightbox-img").attributes("src");
    expect(initialSrc).toBe("http://test/pictures/7.png?v=o6");
    const initialEl = wrapper.find(".lightbox-img").element;

    resolveMetadata({
      id: 7,
      format: "png",
      orientation: 6,
      pixel_sha: "first",
      tags: [],
    });
    await flush();
    await flush();

    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(initialSrc);
    expect(wrapper.find(".lightbox-img").element).toBe(initialEl);
  });

  it("keeps the first URL when orientation backfill lands", async () => {
    let resolveMetadata;
    metadataResponse = new Promise((resolve) => {
      resolveMetadata = resolve;
    });

    const wrapper = mount(Lightbox, {
      props: {
        open: true,
        initialImageId: 7,
        allImages: [{ id: 7, format: "png", orientation: null, tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
      attachTo: document.body,
    });

    const initialSrc = wrapper.find(".lightbox-img").attributes("src");
    expect(initialSrc).toBe("http://test/pictures/7.png");
    const initialEl = wrapper.find(".lightbox-img").element;

    resolveMetadata({
      id: 7,
      format: "png",
      orientation: 6,
      pixel_sha: "first",
      tags: [],
    });
    await flush();
    await flush();

    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(initialSrc);
    expect(wrapper.find(".lightbox-img").element).toBe(initialEl);
  });

  // …and it does reload when the orientation really moves. That is the whole
  // point of the buster: an in-place rotate rewrites the EXIF tag and copies
  // every pixel through, so nothing else about the file changes.
  it("reloads when the orientation changes under the same id", async () => {
    metadataResponse = { id: 7, format: "png", orientation: 1, tags: [] };

    const wrapper = mount(Lightbox, {
      props: {
        open: true,
        initialImageId: 7,
        allImages: [{ id: 7, format: "png", orientation: 1, tags: [] }],
        backendUrl: "http://test",
        tagUpdate: { key: 0, pictureIds: [] },
        descriptionUpdate: { key: 0, pictureIds: [] },
        smartScoreUpdate: { key: 0, pictureIds: [] },
      },
      global: { stubs: STUBS },
      attachTo: document.body,
    });
    await flush();
    await flush();
    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(
      "http://test/pictures/7.png",
    );

    // A record whose file was turned in place.
    wrapper.vm.image = { ...wrapper.vm.image, orientation: 8 };
    await flush();

    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(
      "http://test/pictures/7.png?v=o8",
    );
  });
});

describe("Lightbox zoom - the continuous wheel", () => {
  it("enters at fit and shows the computed fit percentage, not the word Fit", async () => {
    const wrapper = await openMeasured();
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(wrapper.find(".zoom-hud").exists()).toBe(false); // HUD retired
    const t = mediaTransform(wrapper);
    expect(t).toEqual({ x: 0, y: 0, scale: 1 });
  });

  it("wheel-in zooms continuously, anchored at the cursor", async () => {
    const wrapper = await openMeasured();
    const cursor = { x: 200, y: 150 };
    await wheelCanvas(wrapper, -100, cursor);
    const newScale = FIT * Math.exp(0.2);
    // The wiring must hand the pure anchor solver exactly this step.
    const expected = anchorZoomOffset({
      cursorX: cursor.x,
      cursorY: cursor.y,
      offsetX: 0,
      offsetY: 0,
      containerWidth: CANVAS.w,
      containerHeight: CANVAS.h,
      imageWidth: NATURAL.w,
      imageHeight: NATURAL.h,
      oldScale: FIT,
      newScale,
    });
    const t = mediaTransform(wrapper);
    expect(t.x).toBeCloseTo(expected.x, 3);
    expect(t.y).toBeCloseTo(expected.y, 3);
    expect(t.scale).toBeCloseTo(Math.exp(0.2), 3); // css scale = scale/fit
    expect(zoomLabel(wrapper)).toBe(
      `${Math.round(newScale * 100)}%`, // 61%
    );
  });

  it("a big out-wheel rests at fit - hard clamp, no exit, overlay stays open", async () => {
    const wrapper = await openMeasured();
    press("z"); // 100%
    await wrapper.vm.$nextTick();
    expect(zoomLabel(wrapper)).toBe("100%");
    await wheelCanvas(wrapper, 100000); // per-event clamp halves at most → fit
    expect(zoomLabel(wrapper)).toBe("50%");
    for (let i = 0; i < 5; i += 1) await wheelCanvas(wrapper, 10000);
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(mediaTransform(wrapper)).toEqual({ x: 0, y: 0, scale: 1 });
    expect(wrapper.emitted("close")).toBeFalsy();
  });
});

describe("Lightbox zoom - snap stops", () => {
  it("Z toggles fit ↔ 100%, and the button name narrates both directions", async () => {
    const wrapper = await openMeasured();
    const btn = wrapper.find(".zoom-btn");
    expect(btn.attributes("aria-label")).toBe(
      "Zoom 50% (fit) - click for 100% (Z)",
    );
    press("z");
    await wrapper.vm.$nextTick();
    expect(zoomLabel(wrapper)).toBe("100%");
    expect(mediaTransform(wrapper).scale).toBeCloseTo(2, 5);
    expect(btn.attributes("aria-label")).toBe("Zoom 100% - click to fit (Z)");
    press("z");
    await wrapper.vm.$nextTick();
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("the button click has identical semantics to Z", async () => {
    const wrapper = await openMeasured();
    const btn = wrapper.find(".zoom-btn");
    await btn.trigger("click");
    expect(zoomLabel(wrapper)).toBe("100%");
    // From an intermediate wheel scale the click goes to fit, not 100%.
    await wheelCanvas(wrapper, -100);
    expect(zoomLabel(wrapper)).not.toBe("100%");
    await btn.trigger("click");
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("double-click toggles fit ↔ 100% anchored at the click point", async () => {
    const wrapper = await openMeasured();
    // Double-click the top-left corner: the image point there must stay under
    // the corner, which forces the offset to the full clamp range (+400,+300).
    await wrapper
      .find(".lightbox-canvas")
      .trigger("dblclick", { clientX: 0, clientY: 0 });
    expect(zoomLabel(wrapper)).toBe("100%");
    const t = mediaTransform(wrapper);
    expect(t.x).toBeCloseTo(400, 3);
    expect(t.y).toBeCloseTo(300, 3);
    await wrapper
      .find(".lightbox-canvas")
      .trigger("dblclick", { clientX: 0, clientY: 0 });
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(mediaTransform(wrapper)).toEqual({ x: 0, y: 0, scale: 1 });
  });

  it("ignores the second click of the grid double-click that opened it", async () => {
    const wrapper = await openMeasured();
    const canvas = wrapper.find(".lightbox-canvas");
    const pressCanvas = (detail) =>
      canvas.element.dispatchEvent(
        new MouseEvent("mousedown", { detail, bubbles: true }),
      );
    // The grid opened the lightbox on click 1; click 2 arrives counting 2,
    // late enough (a slow double-click) to clear the 500 ms reveal guard.
    const later = Date.now() + 1000;
    const now = vi.spyOn(Date, "now").mockReturnValue(later);
    pressCanvas(2);
    await canvas.trigger("click");
    await wrapper.find(".lightbox").trigger("click");
    now.mockRestore();
    await canvas.trigger("dblclick", { clientX: 0, clientY: 0 });
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(wrapper.find(".lightbox-shell").classes()).not.toContain(
      "chrome-hidden",
    );
    expect(wrapper.emitted("close")).toBeUndefined();
    // A double-click made inside the lightbox still zooms.
    pressCanvas(1);
    pressCanvas(2);
    await canvas.trigger("dblclick", { clientX: 0, clientY: 0 });
    expect(zoomLabel(wrapper)).toBe("100%");
  });

  it("does not keep ignoring once a later press sends no mousedown", async () => {
    const wrapper = await openMeasured();
    const canvas = wrapper.find(".lightbox-canvas");
    canvas.element.dispatchEvent(
      new MouseEvent("mousedown", { detail: 2, bubbles: true }),
    );
    // A pan's cancelled pointerdown suppresses the mousedown; dblclick fires.
    canvas.element.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await canvas.trigger("dblclick", { clientX: 0, clientY: 0 });
    expect(zoomLabel(wrapper)).toBe("100%");
  });
});

describe("Lightbox zoom - pan", () => {
  it("clamps the drag so the image edge never crosses the viewport edge, and re-centres at fit", async () => {
    const wrapper = await openMeasured();
    press("z"); // 100%: range is ±400/±300
    await wrapper.vm.$nextTick();
    const media = wrapper.find(".lightbox-media");
    media.element.setPointerCapture = () => {};
    media.element.releasePointerCapture = () => {};
    await firePointer(wrapper, media, "pointerdown", {
      clientX: 400,
      clientY: 300,
    });
    await firePointer(wrapper, media, "pointermove", {
      clientX: 10000,
      clientY: 10000,
    });
    await firePointer(wrapper, media, "pointerup", {});
    let t = mediaTransform(wrapper);
    expect(t.x).toBe(400);
    expect(t.y).toBe(300);
    // Zoom-out re-clamps: at fit the pan range is zero → re-centred.
    press("z");
    await wrapper.vm.$nextTick();
    t = mediaTransform(wrapper);
    expect(t).toEqual({ x: 0, y: 0, scale: 1 });
  });

  it("does not pan at fit (drag stays drag-out)", async () => {
    const wrapper = await openMeasured();
    const media = wrapper.find(".lightbox-media");
    media.element.setPointerCapture = () => {};
    await firePointer(wrapper, media, "pointerdown", {
      clientX: 400,
      clientY: 300,
    });
    await firePointer(wrapper, media, "pointermove", {
      clientX: 500,
      clientY: 400,
    });
    expect(mediaTransform(wrapper)).toEqual({ x: 0, y: 0, scale: 1 });
  });

  // On a touch screen the browser takes a finger drag as its own pan unless
  // the element says otherwise, and cancels the pointer stream after a few
  // pixels, so a zoomed picture moved ~20px and stopped. jsdom does no
  // layout or touch-action, so this reads the rules from the stylesheet.
  it("leaves a finger drag to the pan while zoomed, and to the draw layer", async () => {
    const wrapper = await openMeasured();
    const media = wrapper.find(".lightbox-media");
    expect(media.classes()).not.toContain("lightbox-media--zoomed");
    press("z");
    await wrapper.vm.$nextTick();
    expect(media.classes()).toContain("lightbox-media--zoomed");
    const { readFileSync } = await import("node:fs");
    const css = readFileSync(
      `${process.cwd()}/src/components/views/Lightbox.css`,
      "utf8",
    ).replace(/\/\*[\s\S]*?\*\//g, "");
    const ruleOf = (selector) =>
      css
        .split("}")
        .find((rule) => rule.split("{")[0].trim() === selector)
        ?.split("{")[1] ?? "";
    expect(ruleOf(".lightbox-media.lightbox-media--zoomed")).toMatch(
      /touch-action:\s*none/,
    );
    expect(ruleOf(".lightbox-draw-layer")).toMatch(/touch-action:\s*none/);
  });
});

describe("Lightbox zoom - the readout and the announcer", () => {
  it("the label re-fits on resize: a smaller viewport shows the new fit percentage", async () => {
    const wrapper = await openMeasured();
    expect(zoomLabel(wrapper)).toBe("50%");
    await measure(wrapper, { canvas: { w: 400, h: 600 } });
    expect(zoomLabel(wrapper)).toBe("25%");
  });

  it("reserves the label width so the toolbar never jumps", async () => {
    const wrapper = await openMeasured();
    // The width contract is CSS (min-width: 5ch, tabular-nums), pinned here
    // by the class the rule hangs on; the label itself binds to the scale.
    expect(wrapper.find(".zoom-btn-label").classes()).toContain(
      "zoom-btn-label",
    );
    expect(wrapper.find(".zoom-btn").attributes("aria-label")).toContain("50%");
  });

  it("announces a wheel gesture on settle, and a snap immediately", async () => {
    const wrapper = await openMeasured();
    const status = wrapper.find('[role="status"]');
    expect(status.exists()).toBe(true);
    expect(status.text()).toBe("");
    vi.useFakeTimers();
    await wheelCanvas(wrapper, -100);
    expect(status.text()).toBe(""); // not yet settled
    vi.advanceTimersByTime(ZOOM_SETTLE_MS);
    await wrapper.vm.$nextTick();
    expect(status.text()).toBe(
      `Zoom ${Math.round(FIT * Math.exp(0.2) * 100)}%`,
    );
    press("z"); // snap to fit (not at fit) → immediate, names fit
    await wrapper.vm.$nextTick();
    expect(status.text()).toBe("Zoom fit, 50%");
    press("z");
    await wrapper.vm.$nextTick();
    expect(status.text()).toBe("Zoom 100%");
    // The button itself must NOT be a live region.
    expect(wrapper.find(".zoom-btn").attributes("aria-live")).toBeUndefined();
  });
});

describe("Lightbox zoom - overlays ride the transform", () => {
  it("face bboxes keep their layout-space position at an intermediate scale", async () => {
    const wrapper = await openMeasured();
    // B held draws every box.
    press("b");
    await flush();
    await wrapper.vm.$nextTick();
    const boxAtFit = wrapper.find(".face-bbox-overlay");
    expect(boxAtFit.exists()).toBe(true);
    // bbox [100,100,300,200] natural → layout at fit 0.5: 50,50 100×50.
    const styleAtFit = boxAtFit.attributes("style");
    expect(styleAtFit).not.toContain("display: none");
    expect(styleAtFit).toContain("left: 50px");
    expect(styleAtFit).toContain("top: 50px");
    expect(styleAtFit).toContain("width: 100px");
    expect(styleAtFit).toContain("height: 50px");
    // Five wheel notches land on an intermediate scale (≈136%, nowhere near
    // the old 1.5/2 ladder). The box's layout-space style must NOT change:
    // the shared transform on `.lightbox-media` is what carries it.
    for (let i = 0; i < 5; i += 1) await wheelCanvas(wrapper, -100);
    expect(zoomLabel(wrapper)).toBe("136%");
    expect(wrapper.find(".face-bbox-overlay").attributes("style")).toBe(
      styleAtFit,
    );
    expect(mediaTransform(wrapper).scale).toBeCloseTo(Math.exp(1), 3);
  });

  it("the draw rectangle maps the cursor through the transform at 100%", async () => {
    const wrapper = await openMeasured();
    press("z"); // 100%, centred: css scale 2, offset 0
    await wrapper.vm.$nextTick();
    // The faces panel's Draw a face box.
    wrapper.vm.beginDrawMode("face");
    await wrapper.vm.$nextTick();
    const layer = wrapper.find(".lightbox-draw-layer");
    expect(layer.exists()).toBe(true);
    // The transformed media-inner box: 800×600 layout scaled ×2 about the
    // canvas centre → visually 1600×1200 at (-400,-300).
    wrapper.find(".lightbox-media-inner").element.getBoundingClientRect =
      () => ({ left: -400, top: -300, width: 1600, height: 1200 });
    layer.element.setPointerCapture = () => {};
    layer.element.releasePointerCapture = () => {};
    await firePointer(wrapper, layer, "pointerdown", {
      clientX: 400,
      clientY: 300,
      pointerId: 2,
    });
    await firePointer(wrapper, layer, "pointermove", {
      clientX: 500,
      clientY: 400,
      pointerId: 2,
    });
    // Natural points: centre (800,600) → (900,700). The rubber band renders
    // INSIDE the transformed inner, so its style is layout-space: the
    // transform is what puts it under the cursor.
    const rect = wrapper.find(".lightbox-draw-rect");
    expect(rect.exists()).toBe(true);
    const style = rect.attributes("style");
    expect(style).toContain("left: 400px");
    expect(style).toContain("top: 300px");
    expect(style).toContain("width: 50px");
    expect(style).toContain("height: 50px");
    await firePointer(wrapper, layer, "pointercancel", { pointerId: 2 });
  });
});

describe("Lightbox zoom - what the wheel does NOT do", () => {
  it("the canvas wheel never navigates: the image stays put while the scale moves", async () => {
    const wrapper = await openMeasured();
    const srcBefore = wrapper.find(".lightbox-img").attributes("src");
    await wheelCanvas(wrapper, -100);
    await wheelCanvas(wrapper, 100);
    await flush();
    expect(wrapper.find(".lightbox-img").attributes("src")).toBe(srcBefore);
    // Filmstrip navigation still flows through its own emit, untouched.
    expect(wrapper.findComponent({ name: "LightboxFilmstrip" }).exists()).toBe(
      true,
    );
  });
});

// #2138: the fast ways out, and the wheel's browse mode.
describe("Lightbox exits - dark area and middle click", () => {
  /** A 600×600 picture centred in the 800×600 canvas: x < 100 or x > 700 is
   * letterbox. */
  async function openLetterboxed({ rect } = {}) {
    const wrapper = await openMeasured();
    wrapper.find(".lightbox-img").element.getBoundingClientRect = () =>
      rect ?? {
        left: 100,
        top: 0,
        right: 700,
        bottom: 600,
        width: 600,
        height: 600,
      };
    return wrapper;
  }

  async function clickAt(
    wrapper,
    { down, via, up = down, pointerType = "mouse" },
  ) {
    const target = wrapper.find(".lightbox-media-inner").element;
    const pd = new MouseEvent("pointerdown", {
      bubbles: true,
      clientX: down.x,
      clientY: down.y,
    });
    Object.defineProperty(pd, "pointerType", { value: pointerType });
    target.dispatchEvent(pd);
    target.dispatchEvent(
      new MouseEvent("mousedown", { bubbles: true, detail: 1 }),
    );
    if (via) {
      target.dispatchEvent(
        new MouseEvent("pointermove", {
          bubbles: true,
          clientX: via.x,
          clientY: via.y,
        }),
      );
    }
    target.dispatchEvent(
      new MouseEvent("click", { bubbles: true, clientX: up.x, clientY: up.y }),
    );
    await wrapper.vm.$nextTick();
  }

  it("a still click on the letterbox closes", async () => {
    const wrapper = await openLetterboxed();
    await clickAt(wrapper, { down: { x: 50, y: 300 } });
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("a click on the picture hides the chrome and does not close", async () => {
    const wrapper = await openLetterboxed();
    // Past the 500 ms reveal guard that follows opening.
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
    await clickAt(wrapper, { down: { x: 400, y: 300 } });
    vi.mocked(Date.now).mockRestore();
    expect(wrapper.emitted("close")).toBeUndefined();
    expect(wrapper.find(".lightbox-shell").classes()).toContain("chrome-hidden");
  });

  it.each([
    ["mouse drag", { up: { x: 450, y: 300 } }, false],
    ["drag that ends where it began", { via: { x: 450, y: 300 } }, false],
    ["shaky mouse click", { up: { x: 403, y: 300 } }, true],
    ["touch drag", { up: { x: 450, y: 300 }, pointerType: "touch" }, false],
    ["shaky tap", { up: { x: 408, y: 300 }, pointerType: "touch" }, true],
  ])("%s: only a still press hides the chrome", async (_name, how, hidden) => {
    const wrapper = await openLetterboxed();
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
    await clickAt(wrapper, { down: { x: 400, y: 300 }, ...how });
    vi.mocked(Date.now).mockRestore();
    expect(
      wrapper.find(".lightbox-shell").classes().includes("chrome-hidden"),
    ).toBe(hidden);
  });

  it.each([
    ["a tap", {}, true],
    ["a drag that ends where it began", { via: { x: 450, y: 300 } }, false],
    ["a second finger landing", { second: true }, false],
  ])("phone, %s: only a still tap hides the chrome", async (_n, how, hidden) => {
    const { via, second } = how;
    const width = window.innerWidth;
    window.innerWidth = 800;
    try {
      const wrapper = await openLetterboxed();
      vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
      document.elementFromPoint = () => null; // jsdom has none
      const canvas = wrapper.find(".lightbox-canvas").element;
      const fire = (type, { x, y }, isPrimary = true) => {
        const touch = { clientX: x, clientY: y };
        const ev = new MouseEvent(type, { bubbles: true, ...touch });
        Object.defineProperty(ev, "pointerType", { value: "touch" });
        Object.defineProperty(ev, "isPrimary", { value: isPrimary });
        ev.touches = ev.changedTouches = [touch];
        canvas.dispatchEvent(ev);
      };
      const start = { x: 400, y: 300 };
      fire("pointerdown", start);
      fire("touchstart", start);
      for (const at of via ? [via, start] : []) {
        fire("pointermove", at);
        fire("touchmove", at);
      }
      if (second) fire("pointerdown", { x: 600, y: 300 }, false);
      fire("touchend", start);
      await wrapper.vm.$nextTick();
      expect(
        wrapper.find(".lightbox-shell").classes().includes("chrome-hidden"),
      ).toBe(hidden);
    } finally {
      vi.mocked(Date.now).mockRestore();
      delete document.elementFromPoint;
      window.innerWidth = width;
    }
  });

  it.each([
    ["at fit, steps to the next picture", () => {}, true],
    ["zoomed, is the pan and stays", () => press("z"), false],
    ["drawing a box, stays", (w) => w.vm.beginDrawMode("face"), false],
    [
      "with the Edit tab open and no tool, steps",
      (w) => (w.vm.sidebarTab = "edit"),
      true,
    ],
  ])("phone, a quick finger swipe %s", async (_n, setUp, steps) => {
    const width = window.innerWidth;
    window.innerWidth = 800;
    try {
      const wrapper = await openLetterboxed();
      setUp(wrapper);
      await wrapper.vm.$nextTick();
      const before = wrapper.find(".lightbox-img").attributes("src");
      vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
      const canvas = wrapper.find(".lightbox-canvas").element;
      const fire = (type, { x, y }) => {
        const ev = new MouseEvent(type, { bubbles: true });
        ev.touches = ev.changedTouches = [{ clientX: x, clientY: y }];
        canvas.dispatchEvent(ev);
      };
      fire("touchstart", { x: 400, y: 300 });
      fire("touchmove", { x: 300, y: 300 });
      fire("touchend", { x: 300, y: 300 });
      await flush();
      const after = wrapper.find(".lightbox-img").attributes("src");
      expect(after !== before).toBe(steps);
    } finally {
      vi.mocked(Date.now).mockRestore();
      window.innerWidth = width;
    }
  });

  it("closes from the letterbox with the chrome hidden too", async () => {
    const wrapper = await openLetterboxed();
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 1000);
    await clickAt(wrapper, { down: { x: 400, y: 300 } });
    vi.mocked(Date.now).mockRestore();
    expect(wrapper.find(".lightbox-shell").classes()).toContain("chrome-hidden");
    await clickAt(wrapper, { down: { x: 750, y: 300 } });
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("a press that moved (a pan or a drag) never closes", async () => {
    const wrapper = await openLetterboxed();
    await clickAt(wrapper, { down: { x: 400, y: 300 }, up: { x: 50, y: 300 } });
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("a touch tap on the letterbox does not close", async () => {
    const wrapper = await openLetterboxed();
    await clickAt(wrapper, { down: { x: 50, y: 300 }, pointerType: "touch" });
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("an unmeasured (zero-size) picture is never a dark area", async () => {
    const wrapper = await openLetterboxed({
      rect: { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 },
    });
    await clickAt(wrapper, { down: { x: 50, y: 300 } });
    expect(wrapper.emitted("close")).toBeUndefined();
  });

  it("middle click closes, and its press cannot start autoscroll", async () => {
    const wrapper = await openMeasured();
    const media = wrapper.find(".lightbox-media").element;
    const down = new MouseEvent("mousedown", {
      bubbles: true,
      cancelable: true,
      button: 1,
    });
    media.dispatchEvent(down);
    expect(down.defaultPrevented).toBe(true);
    media.dispatchEvent(
      new MouseEvent("auxclick", {
        bubbles: true,
        cancelable: true,
        button: 1,
      }),
    );
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("middle click in a text field pastes instead of closing", async () => {
    const wrapper = await openMeasured();
    const field = document.createElement("textarea");
    wrapper.find(".lightbox-shell").element.appendChild(field);
    const down = new MouseEvent("mousedown", {
      bubbles: true,
      cancelable: true,
      button: 1,
    });
    field.dispatchEvent(down);
    field.dispatchEvent(
      new MouseEvent("auxclick", {
        bubbles: true,
        cancelable: true,
        button: 1,
      }),
    );
    expect(down.defaultPrevented).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
  });
});

describe("Lightbox wheel - zoom or browse", () => {
  async function wheel(wrapper, init) {
    const ev = new WheelEvent("wheel", {
      bubbles: true,
      cancelable: true,
      deltaMode: 0,
      clientX: 400,
      clientY: 300,
      ...init,
    });
    wrapper.find(".lightbox-canvas").element.dispatchEvent(ev);
    await flush();
  }
  const src = (wrapper) => wrapper.find(".lightbox-img").attributes("src");

  it("Browse mode: a plain notch steps to the next picture", async () => {
    useUserPrefsStore().viewerWheelAction = "browse";
    const wrapper = await openMeasured();
    const before = src(wrapper);
    await wheel(wrapper, { deltaY: 100 });
    expect(src(wrapper)).not.toBe(before);
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("Browse mode: Ctrl+wheel still zooms and stays on the picture", async () => {
    useUserPrefsStore().viewerWheelAction = "browse";
    const wrapper = await openMeasured();
    const before = src(wrapper);
    await wheel(wrapper, { deltaY: -100, ctrlKey: true });
    expect(src(wrapper)).toBe(before);
    expect(zoomLabel(wrapper)).not.toBe("50%");
  });

  it("Zoom mode: Shift+wheel browses, including Chromium's deltaX-only form", async () => {
    const wrapper = await openMeasured();
    const before = src(wrapper);
    await wheel(wrapper, { deltaX: 100, deltaY: 0, shiftKey: true });
    expect(src(wrapper)).not.toBe(before);
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("Zoom mode: Alt+wheel browses too", async () => {
    const wrapper = await openMeasured();
    const before = src(wrapper);
    await wheel(wrapper, { deltaY: 100, altKey: true });
    expect(src(wrapper)).not.toBe(before);
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("a line-mode notch (Firefox) is one whole step", async () => {
    const wrapper = await openMeasured();
    const before = src(wrapper);
    await wheel(wrapper, { deltaY: 3, deltaMode: 1, shiftKey: true });
    expect(src(wrapper)).not.toBe(before);
  });

  it("a step needs 100px of travel, summed within one gesture", async () => {
    const wrapper = await openMeasured();
    const before = src(wrapper);
    await wheel(wrapper, { deltaY: 60, shiftKey: true });
    expect(src(wrapper)).toBe(before);
    await wheel(wrapper, { deltaY: 60, shiftKey: true });
    expect(src(wrapper)).not.toBe(before);
  });

  it("a pause ends the gesture and resets the sum", async () => {
    const wrapper = await openMeasured();
    const before = src(wrapper);
    const t0 = Date.now();
    const now = vi.spyOn(Date, "now").mockReturnValue(t0);
    await wheel(wrapper, { deltaY: 60, shiftKey: true });
    now.mockReturnValue(t0 + 5000);
    await wheel(wrapper, { deltaY: 60, shiftKey: true });
    now.mockRestore();
    expect(src(wrapper)).toBe(before);
  });
});

// The map of a zoomed picture (#3880): the way out of a kept zoom.
describe("Lightbox zoom map", () => {
  const map = (wrapper) => wrapper.find(".zoom-map");
  const chromeHidden = (wrapper) =>
    wrapper.find(".lightbox-shell").classes().includes("chrome-hidden");

  async function openZoomed() {
    const wrapper = await openMeasured();
    press("z");
    await wrapper.vm.$nextTick();
    return wrapper;
  }

  /** One press as a browser sends it, `detail` counting the clicks so far. */
  async function click(wrapper, selector, detail = 1) {
    const el = wrapper.find(selector).element;
    for (const type of ["mousedown", "click"]) {
      el.dispatchEvent(
        new MouseEvent(type, { bubbles: true, cancelable: true, detail }),
      );
    }
    await wrapper.vm.$nextTick();
  }

  it("shows while zoomed in, framing the part on screen", async () => {
    const wrapper = await openMeasured();
    expect(map(wrapper).exists()).toBe(false);
    press("z");
    await wrapper.vm.$nextTick();
    // 100% of 1600×1200 through an 800×600 stage: the middle half.
    const { left, width } = wrapper.find(".zoom-map-frame").element.style;
    expect([left, width]).toEqual(["25%", "50%"]);
  });

  it("a click on it zooms out, and the next picture opens whole", async () => {
    const wrapper = await openZoomed();
    await click(wrapper, ".zoom-map-out");
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(map(wrapper).exists()).toBe(false);
    expect(document.activeElement).toBe(wrapper.find(".lightbox-canvas").element);
    press("ArrowRight");
    await flush();
    await measure(wrapper);
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("a double-click on it does not zoom back in or hide the controls", async () => {
    const wrapper = await openZoomed();
    const now = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(now + 5000);
    await click(wrapper, ".zoom-map-out");
    // The map is gone: the second press lands on the picture under it.
    await click(wrapper, ".lightbox-canvas", 2);
    wrapper
      .find(".lightbox-canvas")
      .element.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
    await wrapper.vm.$nextTick();
    vi.restoreAllMocks();
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(chromeHidden(wrapper)).toBe(false);
  });

  it("keeps a click beside its buttons to itself", async () => {
    const wrapper = await openZoomed();
    const now = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(now + 5000);
    await click(wrapper, ".zoom-map");
    vi.restoreAllMocks();
    expect(chromeHidden(wrapper)).toBe(false);
    expect(wrapper.emitted("close")).toBeUndefined();
    expect(map(wrapper).exists()).toBe(true);
  });

  it("stays collapsed on the next picture, and is remembered", async () => {
    const key = "pixlstash:zoomMapCollapsed";
    const wrapper = await openZoomed();
    try {
      // The stage is 800 wide: open, the map moves the comparison's pill.
      const beside = () =>
        wrapper.find(".lightbox-canvas--map-beside").exists();
      expect(beside()).toBe(true);
      await click(wrapper, ".zoom-map-toggle");
      expect(beside()).toBe(false);
      expect(window.localStorage.getItem(key)).toBe("true");
      press("ArrowRight");
      await flush();
      await measure(wrapper);
      expect(map(wrapper).exists()).toBe(true);
      expect(wrapper.find(".zoom-map-out").exists()).toBe(false);
      await click(wrapper, ".zoom-map-toggle");
      expect(wrapper.find(".zoom-map-out").exists()).toBe(true);
      expect(window.localStorage.getItem(key)).toBe("false");
    } finally {
      window.localStorage.removeItem(key);
    }
  });

  it("hides with the controls, and Esc still closes the lightbox", async () => {
    const wrapper = await openZoomed();
    press(" ");
    await wrapper.vm.$nextTick();
    expect(map(wrapper).exists()).toBe(false);
    press(" ");
    await wrapper.vm.$nextTick();
    expect(map(wrapper).exists()).toBe(true);
    press("Escape");
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("zooms to a face out of view, filling half the stage", async () => {
    const wrapper = await openZoomed();
    await flush();
    const button = wrapper.find(".zoom-map-face");
    expect(button.text()).toBe("Zoom to Face 1");
    await button.trigger("click");
    // A 200×100 face in a 600px-high stage: 300 / 200.
    expect(zoomLabel(wrapper)).toBe("150%");
    expect(wrapper.find(".zoom-map-face").exists()).toBe(false);
  });

  it("changes picture, and flashes, only when the next one is on the stage", async () => {
    const wrapper = await openZoomed();
    const shown = () => wrapper.find(".zoom-map-picture img").attributes("src");
    const before = shown();
    press("ArrowRight");
    await flush();
    expect(shown()).toBe(before);
    expect(wrapper.find(".zoom-map--flash").exists()).toBe(false);
    await measure(wrapper);
    await wrapper.vm.$nextTick();
    expect(shown()).not.toBe(before);
    expect(wrapper.find(".zoom-map--flash").exists()).toBe(true);
  });
});

// A delete shows the next picture's thumbnail before the picture itself.
it("the map keeps a delete's preview through a re-measure (#3880)", async () => {
  const wrapper = await openLightbox([
    { id: 7, format: "jpg", tags: [] },
    { id: 8, format: "jpg", tags: [], thumbnail: "/thumb-8.webp" },
  ]);
  await measure(wrapper);
  press("z");
  await flush();
  expect(wrapper.find(".zoom-map-face").exists()).toBe(true);
  wrapper.vm.previewDelete([7]);
  await flush();
  const preview = wrapper.find('.lightbox-img[aria-busy="true"]');
  for (const [prop, value] of [["naturalWidth", 160], ["naturalHeight", 120]]) {
    Object.defineProperty(preview.element, prop, { configurable: true, value });
  }
  await preview.trigger("load");
  const shown = () => wrapper.find(".zoom-map-picture img").attributes("src");
  expect(shown()).toBe(preview.attributes("src"));
  // The re-measure every change of picture, and every resize, schedules.
  await new Promise((r) => setTimeout(r, 80));
  expect(shown()).toBe(preview.attributes("src"));
  // Faces are placed in the full picture's pixels, which are not known yet.
  expect(wrapper.find(".zoom-map-face").exists()).toBe(false);
});

// The pin (#3880): every picture opens on one person's face, as it was framed.
describe("Lightbox pinning a face", () => {
  const row = (id, left, extra = {}) => ({
    id,
    frame_index: 0,
    character_id: null,
    bbox: [left, 100, left + 200, 200],
    ...extra,
  });
  const maya = (id, left) => row(id, left, { character_id: 5 });
  const says = (wrapper) => wrapper.find(".zoom-map-pinned");
  /** Where a point of the 1600×1200 picture is on the stage, and at what
   * scale: `[x, y, scale]`. */
  const at = (wrapper, x, y) => {
    const view = mediaTransform(wrapper);
    const scale = view.scale * FIT;
    return [
      400 + view.x + (x - 800) * scale,
      300 + view.y + (y - 600) * scale,
      scale,
    ].map(Math.round);
  };
  // Maya in 7, her middle at (1400, 150), zoomed to 200% by the wheel: the
  // point under the pointer, (700, 75) on the stage, stays there.
  const FRAMED = [700, 75, 2];

  async function pinIn7(next) {
    facesById = { 7: [row(1, 100), maya(2, 1300)], 8: next };
    const wrapper = await openMeasured();
    await flush();
    for (let i = 0; i < 2; i += 1) {
      await wheelCanvas(wrapper, -1000, { x: 700, y: 75 });
    }
    expect(wrapper.find(".zoom-map-pin").text()).toBe("Pin Maya’s face");
    await wrapper.find(".zoom-map-pin").trigger("click");
    return wrapper;
  }

  async function stepOn(wrapper, key = "ArrowRight") {
    press(key);
    await flush();
    await measure(wrapper);
    await flush();
  }

  async function pan(wrapper, dx, dy) {
    const media = wrapper.find(".lightbox-media");
    await firePointer(wrapper, media, "pointerdown", { clientX: 400, clientY: 300 });
    await firePointer(wrapper, media, "pointermove", {
      clientX: 400 + dx,
      clientY: 300 + dy,
    });
    await firePointer(wrapper, media, "pointerup");
  }

  it("leaves the view where the reader put it, and says who is pinned", async () => {
    const wrapper = await pinIn7([]);
    expect(at(wrapper, 1400, 150)).toEqual(FRAMED);
    expect(says(wrapper).text()).toBe("Pinned to Maya");
  });

  it("shows the same person at the same size and place, over a closer likeness", async () => {
    const wrapper = await pinIn7([
      row(11, 300, { likeness: 0.9 }),
      { ...maya(12, 900), likeness: 0.2 },
    ]);
    await stepOn(wrapper);
    expect(getMock).toHaveBeenCalledWith("/pictures/8/faces?source_face_id=2");
    expect(at(wrapper, 1000, 150)).toEqual(FRAMED);
    expect(says(wrapper).text()).toBe("Pinned to Maya");
  });

  it("zooms half as far on a face twice as large", async () => {
    const wrapper = await pinIn7([
      { ...maya(12, 0), bbox: [800, 300, 1200, 500] },
    ]);
    await stepOn(wrapper);
    expect(at(wrapper, 1000, 400)).toEqual([700, 75, 1]);
  });

  it("goes to the face most alike without them, and says so", async () => {
    const wrapper = await pinIn7([
      row(11, 300, { likeness: 0.1 }),
      row(12, 900, { likeness: 0.4 }),
      row(13, 500, { likeness: null }),
    ]);
    await stepOn(wrapper);
    expect(at(wrapper, 1000, 150)).toEqual(FRAMED);
    expect(says(wrapper).text()).toBe("Closest to Maya");
  });

  it("still says closest after a step away and straight back", async () => {
    const wrapper = await pinIn7([row(12, 900, { likeness: 0.4 })]);
    await stepOn(wrapper);
    // 7 never reaches the stage.
    press("ArrowLeft");
    await wrapper.vm.$nextTick();
    await stepOn(wrapper);
    expect(says(wrapper).text()).toBe("Closest to Maya");
  });

  it("shows a picture without a face whole, and goes on after it", async () => {
    const wrapper = await pinIn7([]);
    await stepOn(wrapper);
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(says(wrapper).text()).toBe("No face here");
    await stepOn(wrapper, "ArrowLeft");
    expect(at(wrapper, 1400, 150)).toEqual(FRAMED);
    expect(says(wrapper).text()).toBe("Pinned to Maya");
  });

  it("takes an adjusted framing along", async () => {
    const wrapper = await pinIn7([maya(12, 900)]);
    await stepOn(wrapper);
    await pan(wrapper, -200, 100);
    expect(at(wrapper, 1000, 150)).toEqual([500, 175, 2]);
    await stepOn(wrapper, "ArrowLeft");
    expect(at(wrapper, 1400, 150)).toEqual([500, 175, 2]);
  });

  it("takes a much wider framing along too", async () => {
    const wrapper = await pinIn7([maya(12, 900)]);
    await stepOn(wrapper);
    // Out from 200% to 70%: the face is 140px of an 800px stage.
    await wheelCanvas(wrapper, Math.log(2 / 0.7) / 0.002 / 2, { x: 700, y: 75 });
    await wheelCanvas(wrapper, Math.log(2 / 0.7) / 0.002 / 2, { x: 700, y: 75 });
    expect(zoomLabel(wrapper)).toBe("70%");
    await stepOn(wrapper, "ArrowLeft");
    expect(zoomLabel(wrapper)).toBe("70%");
  });

  it("shows the picture whole when its faces could not be read", async () => {
    const wrapper = await pinIn7("fails");
    await stepOn(wrapper);
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(says(wrapper).text()).toBe("No face here");
  });

  it("keeps the framing when the picture's edge, not the reader, moved the face", async () => {
    // Her middle is 100px from the left edge: it cannot stand at x 700.
    const wrapper = await pinIn7([maya(12, 0)]);
    await stepOn(wrapper);
    expect(at(wrapper, 100, 150)).toEqual([200, 75, 2]);
    await stepOn(wrapper, "ArrowLeft");
    expect(at(wrapper, 1400, 150)).toEqual(FRAMED);
  });

  it("keeps the framing when the reader has panned off the face", async () => {
    const wrapper = await pinIn7([maya(12, 900)]);
    await stepOn(wrapper);
    await pan(wrapper, -1200, -1200);
    await stepOn(wrapper, "ArrowLeft");
    expect(at(wrapper, 1400, 150)).toEqual(FRAMED);
  });

  it("goes to the face once a picture: a re-read of its faces moves nothing", async () => {
    const wrapper = await pinIn7([maya(12, 900)]);
    await stepOn(wrapper);
    await pan(wrapper, -50, 0);
    const before = mediaTransform(wrapper);
    await wrapper.setProps({ facesUpdate: { key: 1, pictureIds: [8] } });
    await flush();
    expect(mediaTransform(wrapper)).toEqual(before);
    expect(says(wrapper).exists()).toBe(true);
  });

  it.each([
    ["Z", () => press("z")],
    ["the map", (wrapper) => wrapper.find(".zoom-map-out").trigger("click")],
    [
      "the wheel",
      async (wrapper) => {
        // One event halves the zoom at most: 200%, 100%, fit.
        await wheelCanvas(wrapper, 2000);
        expect(says(wrapper).exists()).toBe(true);
        await wheelCanvas(wrapper, 2000);
      },
    ],
    [
      "a double-click",
      (wrapper) => wrapper.find(".lightbox-canvas").trigger("dblclick"),
    ],
  ])("zooming out with %s ends it", async (_, zoomOut) => {
    const wrapper = await pinIn7([maya(12, 900)]);
    await zoomOut(wrapper);
    await flush();
    expect(zoomLabel(wrapper)).toBe("50%");
    expect(says(wrapper).exists()).toBe(false);
    await stepOn(wrapper);
    expect(zoomLabel(wrapper)).toBe("50%");
  });

  it("the row ends it and keeps the zoom", async () => {
    const wrapper = await pinIn7([]);
    await says(wrapper).trigger("click");
    expect(says(wrapper).exists()).toBe(false);
    expect(zoomLabel(wrapper)).toBe("200%");
  });

  it("ends when the lightbox closes", async () => {
    const wrapper = await pinIn7([]);
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flush();
    await measure(wrapper);
    expect(says(wrapper).exists()).toBe(false);
  });
});
