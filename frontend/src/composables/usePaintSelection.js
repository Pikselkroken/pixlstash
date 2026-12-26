// The Edit tab's Paint tools: a selection on the open picture, kept as the
// steps the owner took rather than as a bitmap.
//
// The steps ARE the selection (`{version, steps, refine}`, the JSON
// `pixlstash/services/edit_selection.py` reads), so an edit can be saved as a
// small document and repeated. Geometry is in fractions of the picture, a brush
// radius a fraction of its shorter side, refine values in the picture's pixels.
//
// What is drawn is never rendered here: the server renders the mask
// (`POST /pictures/{id}/mask`) with the same code a run uses, so the wash and
// the marching ants show exactly the MASK the workflow gets. The gesture in
// progress is drawn as a plain shape until it is committed.

import { computed, onScopeDispose, reactive, ref, watch } from "vue";
import { renderPictureMask } from "../api/pictures";

/** The toolbox, in its order, with each tool's key. */
export const PAINT_TOOLS = [
  { id: "wand", label: "Colour wand", key: "W", icon: "mdi-auto-fix" },
  { id: "rect", label: "Rectangle", key: "R", icon: "mdi-selection" },
  { id: "ellipse", label: "Ellipse", key: "O", icon: "mdi-selection-ellipse" },
  { id: "lasso", label: "Lasso", key: "L", icon: "mdi-lasso" },
  { id: "brush", label: "Brush", key: "B", icon: "mdi-brush" },
  { id: "eraser", label: "Eraser", key: "E", icon: "mdi-eraser" },
  { id: "extend", label: "Extend", key: "X", icon: "mdi-arrow-expand-all" },
  { id: "crop", label: "Crop", key: "C", icon: "mdi-crop" },
];

/** New / Add / Subtract / Intersect, the selection tools' combine modes. */
export const PAINT_MODES = [
  { id: "new", label: "New", icon: "mdi-checkbox-blank-outline" },
  { id: "add", label: "Add", icon: "mdi-plus-box-multiple-outline" },
  { id: "subtract", label: "Subtract", icon: "mdi-minus-box-multiple-outline" },
  { id: "intersect", label: "Intersect", icon: "mdi-vector-intersection" },
];

/** The tools the combine mode applies to. A brush adds, an eraser takes away. */
export const MODE_TOOLS = new Set(["wand", "rect", "ellipse", "lasso"]);

/** The tools that take a size, and the size slider's ends in pixels. */
export const SIZED_TOOLS = new Set(["brush", "eraser"]);
export const BRUSH_MIN = 1;
export const BRUSH_MAX = 200;

/** Extend's sides, the grid they snap to, and the feather it starts with. */
export const EXTEND_SIDES = ["left", "top", "right", "bottom"];
export const EXTEND_STEP = 8;
export const EXTEND_FEATHER = 40;
export const EXTEND_FEATHER_MAX = 200;
/** Each side adds at most this many times the picture's size on its axis. */
export const EXTEND_FACTOR = 3;
/** The extended canvas's largest area, in pixels. */
export const EXTENDED_PIXELS_MAX = 64 * 1024 * 1024;
/** ComfyUI's pad takes at most this on a side. */
export const EXTEND_SIDE_MAX = 16384;

/**
 * The sides of an extension a press at `p` takes hold of: an edge of the
 * extended frame, or two at a corner, within `tol` (fractions per axis).
 * `p` and the frame are in fractions of the picture, so the frame runs from
 * `-left / width` to `1 + right / width`. Empty when the press is on no edge.
 */
export function extendSidesAt(p, extension, natural, tol) {
  const x0 = -extension.left / natural.width;
  const x1 = 1 + extension.right / natural.width;
  const y0 = -extension.top / natural.height;
  const y1 = 1 + extension.bottom / natural.height;
  const inX = p.x >= x0 - tol.x && p.x <= x1 + tol.x;
  const inY = p.y >= y0 - tol.y && p.y <= y1 + tol.y;
  const sides = [];
  if (inY && Math.abs(p.x - x0) <= tol.x) sides.push("left");
  else if (inY && Math.abs(p.x - x1) <= tol.x) sides.push("right");
  if (inX && Math.abs(p.y - y0) <= tol.y) sides.push("top");
  else if (inX && Math.abs(p.y - y1) <= tol.y) sides.push("bottom");
  return sides;
}

const PREVIEW_DELAY_MS = 120;
// A path point closer than this to the last one (a fraction of the picture)
// adds nothing a mask could show, and a long stroke stays a short document.
const MIN_POINT_STEP = 0.002;
// Tolerance gained by dragging the wand across the whole picture.
const WAND_DRAG_RANGE = 255;
// Grow, feather and fill holes until the owner moves one, as fractions of the
// picture's shorter side with a floor, so a 512px and a 4000px picture both get
// a mask that blends: a seam a little outside the edge, softened over about as
// much, and a speckled wand pick closed. Capped at the sliders' ends.
const REFINE_DEFAULTS = {
  grow: { share: 0.01, floor: 4, max: 100 },
  feather: { share: 0.01, floor: 4, max: 100 },
  fill_holes: { share: 0.02, floor: 8, max: 200 },
};

function round(value) {
  return Math.round(value * 10000) / 10000;
}

function point(p) {
  return [round(p.x), round(p.y)];
}

// The mask is read back for its bounds at most this many pixels on a side, so
// a large picture's box costs no second full-size buffer. The decode itself is
// full size either way.
// ponytail: a selection thinner than about one read-back pixel (4 px on an
// 8000px picture) can be missed; read at full size if that ever matters.
const BOUNDS_READ_MAX = 2048;

/**
 * The box around a mask's selected pixels (the marching ants' edge, level 128
 * and up), as `[left, top, width, height]` in fractions, or `null` when none is
 * selected. `data` is RGBA, as `getImageData` gives it.
 */
export function maskBounds(data, width, height) {
  let left = width;
  let top = height;
  let right = -1;
  let bottom = -1;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      if (data[(y * width + x) * 4] < 128) continue;
      if (x < left) left = x;
      if (x > right) right = x;
      if (y < top) top = y;
      if (y > bottom) bottom = y;
    }
  }
  if (right < 0) return null;
  return [
    round(left / width),
    round(top / height),
    round((right + 1 - left) / width),
    round((bottom + 1 - top) / height),
  ];
}

async function readMaskBounds(url) {
  const image = new Image();
  image.src = url;
  await image.decode();
  const scale = Math.min(
    1,
    BOUNDS_READ_MAX / Math.max(image.naturalWidth, image.naturalHeight),
  );
  const width = Math.max(1, Math.round(image.naturalWidth * scale));
  const height = Math.max(1, Math.round(image.naturalHeight * scale));
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d", { willReadFrequently: true });
  context.drawImage(image, 0, 0, width, height);
  return maskBounds(context.getImageData(0, 0, width, height).data, width, height);
}

/**
 * @param {Object} deps
 * @param {import("vue").Ref<number|string|null>} deps.pictureId - the open picture.
 * @param {import("vue").Ref<{naturalWidth: number, naturalHeight: number}>} deps.dims
 *   - the picture's pixel size, for the brush radius.
 */
export function usePaintSelection({ pictureId, dims }) {
  // The tool in hand, or `null` with none: then the lightbox pans and zooms,
  // and H is the favourite key again.
  const tool = ref(null);
  const mode = ref("new");
  // The brush's radius in the picture's pixels; sent as a fraction.
  const brushSize = ref(24);
  const tolerance = ref(32);
  const steps = ref([]);
  // Steps taken back, latest last, for redo; a new step forgets them.
  const undone = ref([]);
  const refine = reactive({ grow: 0, feather: 0, fill_holes: 0 });
  // Once the owner sets one, the values are theirs and stop following the size.
  let refineSet = false;
  // The gesture in progress, in fractions: `{tool, start, end}` or `{tool, points}`.
  const draft = ref(null);
  // The crop frame the owner is setting, `[left, top, width, height]`.
  const cropBox = ref(null);
  // Crop was just taken up and may still start its frame from the selection.
  let seedCrop = false;
  // `maskUrl` is the mask of the selection as it stands, not one being replaced.
  let maskCurrent = false;
  // The eye: the mask shown in black and white, as MASK receives it.
  const showMask = ref(false);
  // The server's rendering of the selection, as an object URL.
  const maskUrl = ref("");
  const maskError = ref("");
  // Extend: how far each side of the picture grows, in its pixels, and the
  // blend into the original (`RunRequest.extend`). Never with a selection.
  const extension = reactive({
    left: 0,
    top: 0,
    right: 0,
    bottom: 0,
    feather: EXTEND_FEATHER,
  });

  const hasSelection = computed(() => steps.value.length > 0);
  const hasExtension = computed(() =>
    EXTEND_SIDES.some((side) => extension[side] > 0),
  );
  // The extended canvas is on screen: Extend in hand, or an extension made.
  const extending = computed(
    () => tool.value === "extend" || hasExtension.value,
  );
  const natural = computed(() => ({
    width: Math.max(1, dims.value?.naturalWidth || 1),
    height: Math.max(1, dims.value?.naturalHeight || 1),
  }));
  // Each side grows by at most EXTEND_FACTOR times the picture's size on its
  // axis, on the 8 px grid the server rounds to, so nothing allowed here is
  // refused there.
  const extendCap = computed(() => ({
    width:
      Math.floor((EXTEND_FACTOR * natural.value.width) / EXTEND_STEP) *
      EXTEND_STEP,
    height:
      Math.floor((EXTEND_FACTOR * natural.value.height) / EXTEND_STEP) *
      EXTEND_STEP,
  }));
  /** The size a run with this extension makes. */
  const extendedSize = computed(() => ({
    width: natural.value.width + extension.left + extension.right,
    height: natural.value.height + extension.top + extension.bottom,
  }));
  /** What a run sends as `extend`, or null with no extension. */
  const extend = computed(() =>
    hasExtension.value ? { ...extension } : null,
  );
  const canRedo = computed(() => undone.value.length > 0);
  const selection = computed(() => ({
    version: 1,
    steps: steps.value,
    refine: { ...refine },
  }));

  function shorterSide() {
    const { naturalWidth = 1, naturalHeight = 1 } = dims.value || {};
    return Math.max(1, Math.min(naturalWidth, naturalHeight));
  }

  function stepMode(modifiers = {}) {
    if (modifiers.shift) return "add";
    if (modifiers.alt) return "subtract";
    return mode.value;
  }

  // A new gesture is drawn to be seen on the picture, so it leaves the
  // black-and-white view; the eye is a look, not a mode.
  function commit(step) {
    steps.value = [...steps.value, step];
    undone.value = [];
    showMask.value = false;
    // One run inpaints or outpaints, never both.
    clearExtension();
  }

  /**
   * A pointer went down at `p` (fractions) with the tool in hand. Extend
   * reads `modifiers.tolerance`, `{x, y}` in fractions, for how near an edge
   * the press must be to take hold of it.
   */
  function begin(p, modifiers = {}) {
    const chosen = tool.value;
    if (!chosen) return;
    if (chosen === "extend") {
      const tol = modifiers.tolerance || { x: 0.02, y: 0.02 };
      const sides = extendSidesAt(p, extension, natural.value, tol);
      if (sides.length) {
        draft.value = { tool: "extend", sides, start: p, from: { ...extension } };
      }
      return;
    }
    if (chosen === "wand") {
      commit({
        tool: "wand",
        mode: stepMode(modifiers),
        point: point(p),
        tolerance: tolerance.value,
      });
      // As in GIMP: dragging on from the click retunes that region's
      // tolerance, right or down for more, left or up for less.
      draft.value = { tool: "wand", start: p, tolerance: tolerance.value };
      return;
    }
    if (chosen === "rect" || chosen === "ellipse" || chosen === "crop") {
      draft.value = { tool: chosen, start: p, end: p, mode: stepMode(modifiers) };
    } else {
      draft.value = { tool: chosen, points: [p], mode: stepMode(modifiers) };
    }
  }

  function move(p) {
    const current = draft.value;
    if (!current) return;
    if (current.tool === "extend") {
      const dx = (p.x - current.start.x) * natural.value.width;
      const dy = (p.y - current.start.y) * natural.value.height;
      const grow = { left: -dx, right: dx, top: -dy, bottom: dy };
      for (const side of current.sides) {
        // A drag snaps to the nearest 8; a typed side rounds up.
        const px = current.from[side] + grow[side];
        setExtension(side, Math.round(px / EXTEND_STEP) * EXTEND_STEP);
      }
      return;
    }
    if (current.tool === "wand") {
      const drag = p.x - current.start.x + (p.y - current.start.y);
      const retuned = Math.max(
        0,
        Math.min(255, Math.round(current.tolerance + drag * WAND_DRAG_RANGE)),
      );
      const last = steps.value[steps.value.length - 1];
      if (last?.tool !== "wand" || last.tolerance === retuned) return;
      tolerance.value = retuned;
      steps.value = [...steps.value.slice(0, -1), { ...last, tolerance: retuned }];
      return;
    }
    if (current.points) {
      const last = current.points[current.points.length - 1];
      if (Math.hypot(p.x - last.x, p.y - last.y) < MIN_POINT_STEP) return;
      draft.value = { ...current, points: [...current.points, p] };
    } else {
      draft.value = { ...current, end: p };
    }
  }

  function end() {
    const current = draft.value;
    draft.value = null;
    if (!current || current.tool === "wand" || current.tool === "extend") return;
    if (current.start) {
      const box = [
        round(Math.min(current.start.x, current.end.x)),
        round(Math.min(current.start.y, current.end.y)),
        round(Math.abs(current.end.x - current.start.x)),
        round(Math.abs(current.end.y - current.start.y)),
      ];
      // A click without a drag draws nothing.
      if (box[2] < 0.005 || box[3] < 0.005) return;
      if (current.tool === "crop") {
        seedCrop = false;
        cropBox.value = box;
        return;
      }
      commit({ tool: current.tool, mode: current.mode, box });
      return;
    }
    if (current.tool === "lasso") {
      if (current.points.length < 3) return;
      commit({ tool: "lasso", mode: current.mode, points: current.points.map(point) });
      return;
    }
    commit({
      tool: "brush",
      mode: current.tool === "eraser" ? "subtract" : "add",
      // Never past the server's ceiling: the whole shorter side.
      radius: Math.min(1, round(brushSize.value / shorterSide()) || 0.0001),
      points: current.points.map(point),
    });
  }

  function cancel() {
    // A drag of Extend's frame applies as it goes: called off, it goes back.
    if (draft.value?.tool === "extend") Object.assign(extension, draft.value.from);
    draft.value = null;
  }

  // Setters, so the components handed this state change it through it.
  function setTool(id) {
    tool.value = id;
  }

  function setMode(id) {
    mode.value = id;
  }

  function setBrushSize(px) {
    brushSize.value = Number(px);
  }

  /** One step of − / +: finer at small sizes, so 1 px to 200 px is ~20 presses. */
  function stepBrushSize(direction) {
    const size = brushSize.value;
    const step = size < 10 ? 1 : size < 50 ? 5 : 10;
    brushSize.value = Math.min(
      BRUSH_MAX,
      Math.max(BRUSH_MIN, size + Math.sign(direction) * step),
    );
  }

  function setTolerance(value) {
    tolerance.value = Number(value);
  }

  function setRefine(key, value) {
    refineSet = true;
    refine[key] = Number(value);
  }

  function setCropBox(box) {
    seedCrop = false;
    cropBox.value = box;
  }

  /**
   * One side of the extension, in the picture's pixels: snapped to the 8 px
   * grid and held to EXTEND_FACTOR times the picture's size on its axis, and
   * to what keeps the canvas within EXTENDED_PIXELS_MAX.
   */
  function setExtension(side, px) {
    const horizontal = side === "left" || side === "right";
    const opposite = { left: "right", right: "left", top: "bottom", bottom: "top" }[
      side
    ];
    const size = horizontal ? natural.value.width : natural.value.height;
    const across = horizontal
      ? extendedSize.value.height
      : extendedSize.value.width;
    const areaRoom =
      Math.floor(
        (EXTENDED_PIXELS_MAX / across - size - extension[opposite]) /
          EXTEND_STEP,
      ) * EXTEND_STEP;
    const cap = Math.min(
      horizontal ? extendCap.value.width : extendCap.value.height,
      areaRoom,
      EXTEND_SIDE_MAX,
    );
    // Up, as the server rounds: a typed 4 is 8, never 0. The cap is already
    // a multiple of 8, so clamping to it after keeps it on the grid.
    const snapped = Math.ceil((Number(px) || 0) / EXTEND_STEP) * EXTEND_STEP;
    extension[side] = Math.max(0, Math.min(cap, snapped));
    if (extension[side] > 0 && steps.value.length) {
      steps.value = [];
      undone.value = [];
    }
  }

  function setExtendFeather(px) {
    extension.feather = Math.max(
      0,
      Math.min(EXTEND_FEATHER_MAX, Math.round(Number(px) || 0)),
    );
  }

  function clearExtension() {
    for (const side of EXTEND_SIDES) extension[side] = 0;
    if (draft.value?.tool === "extend") draft.value = null;
  }

  function toggleMask() {
    showMask.value = !showMask.value;
  }

  function invert() {
    commit({ tool: "invert" });
  }

  /** Puts a saved selection document back as the mark (the body area's Edit area). */
  function loadSelection(doc) {
    steps.value = Array.isArray(doc?.steps) ? [...doc.steps] : [];
    undone.value = [];
    refineSet = true;
    for (const key of ["grow", "feather", "fill_holes"]) {
      refine[key] = Number(doc?.refine?.[key] ?? 0);
    }
  }

  function undo() {
    if (!steps.value.length) return;
    undone.value = [...undone.value, steps.value[steps.value.length - 1]];
    steps.value = steps.value.slice(0, -1);
  }

  function redo() {
    if (!undone.value.length) return;
    steps.value = [...steps.value, undone.value[undone.value.length - 1]];
    undone.value = undone.value.slice(0, -1);
  }

  function clear() {
    steps.value = [];
    undone.value = [];
    draft.value = null;
    showMask.value = false;
    clearExtension();
  }

  /**
   * The Edit work not yet applied, as JSON: the tool in hand, the selection
   * with its undo, the crop frame and the extension. The detached Lightbox
   * keeps it over a reload onto a new listing. A gesture still in progress
   * is not in it.
   */
  function draftState() {
    return {
      tool: tool.value,
      mode: mode.value,
      brushSize: brushSize.value,
      tolerance: tolerance.value,
      steps: steps.value,
      undone: undone.value,
      refine: { ...refine },
      refineSet,
      cropBox: cropBox.value,
      extension: { ...extension },
      showMask: showMask.value,
    };
  }

  /** Puts back what `draftState` gave, on the picture it was taken on. */
  function restoreDraft(state) {
    if (!state) return;
    // The tool first: taking Extend up drops a selection set before it.
    tool.value = state.tool ?? null;
    mode.value = state.mode ?? "new";
    brushSize.value = Number(state.brushSize ?? brushSize.value);
    tolerance.value = Number(state.tolerance ?? tolerance.value);
    steps.value = Array.isArray(state.steps) ? [...state.steps] : [];
    undone.value = Array.isArray(state.undone) ? [...state.undone] : [];
    refineSet = Boolean(state.refineSet);
    Object.assign(refine, state.refine);
    cropBox.value = Array.isArray(state.cropBox) ? [...state.cropBox] : null;
    // As it was, not through `setExtension`: the sides were already held to
    // this picture, whose size may not be known yet.
    Object.assign(extension, state.extension);
    showMask.value = Boolean(state.showMask);
  }

  // Taking Extend up drops the selection (the key sets `tool` directly, so
  // this watches rather than living in `setTool`).
  watch(
    tool,
    (now) => {
      if (now !== "extend" || !steps.value.length) return;
      steps.value = [];
      undone.value = [];
      showMask.value = false;
    },
    { flush: "sync" },
  );

  watch(
    () => [dims.value?.naturalWidth, dims.value?.naturalHeight],
    () => {
      if (refineSet) return;
      const side = shorterSide();
      for (const [key, { share, floor, max }] of Object.entries(REFINE_DEFAULTS)) {
        refine[key] = Math.min(max, Math.max(floor, Math.round(side * share)));
      }
    },
    { immediate: true },
  );

  // A hand selection belongs to the picture it was drawn on.
  watch(pictureId, () => {
    clear();
    cropBox.value = null;
  });

  // Crop keeps a frame of its own, but taken up over a selection it starts
  // around that selection: the owner who marked a face and pressed Crop meant
  // the face. Once per taking up, from the selection as it stands (waiting for
  // its mask if one is on the way); a frame set or dragged first is left alone,
  // and one cleared with Esc stays cleared.
  watch([tool, maskUrl], async ([id, url], [was]) => {
    if (id !== was) seedCrop = id === "crop";
    if (!seedCrop || !url || !maskCurrent || !hasSelection.value || cropBox.value) {
      return;
    }
    let box;
    try {
      box = await readMaskBounds(url);
    } catch (err) {
      // A mask replaced meanwhile is revoked under the read: nothing to say.
      if (maskUrl.value === url) {
        console.warn(`Could not read the selection's bounds for crop (${url}):`, err);
      }
      return;
    }
    if (tool.value !== "crop" || maskUrl.value !== url || cropBox.value) return;
    seedCrop = false;
    if (box) cropBox.value = box;
  });

  // ── the preview: the server's mask, a moment after the last change ──────
  let previewTimer = null;
  let previewAbort = null;

  function dropMask() {
    if (maskUrl.value) URL.revokeObjectURL(maskUrl.value);
    maskUrl.value = "";
  }

  async function fetchMask(id, body) {
    previewAbort?.abort();
    const abort = new AbortController();
    previewAbort = abort;
    try {
      const blob = await renderPictureMask(id, body, { signal: abort.signal });
      if (abort.signal.aborted) return;
      dropMask();
      maskCurrent = true;
      maskUrl.value = URL.createObjectURL(blob);
      maskError.value = "";
    } catch (err) {
      if (abort.signal.aborted) return;
      console.warn(`Could not render the selection on picture ${id}:`, err);
      // The last mask is of another selection: not shown beside the error.
      dropMask();
      maskError.value = "Could not show the selection.";
    }
  }

  watch(
    selection,
    (body) => {
      clearTimeout(previewTimer);
      maskCurrent = false;
      const id = Number(pictureId.value);
      if (!body.steps.length || !Number.isFinite(id) || id <= 0) {
        previewAbort?.abort();
        dropMask();
        maskError.value = "";
        return;
      }
      previewTimer = setTimeout(() => fetchMask(id, body), PREVIEW_DELAY_MS);
    },
    { deep: true },
  );

  onScopeDispose(() => {
    clearTimeout(previewTimer);
    previewAbort?.abort();
    dropMask();
  });

  return {
    tool,
    mode,
    brushSize,
    tolerance,
    steps,
    refine,
    draft,
    cropBox,
    showMask,
    maskUrl,
    maskError,
    hasSelection,
    canRedo,
    selection,
    extension,
    hasExtension,
    extending,
    extendCap,
    extendedSize,
    extend,
    begin,
    move,
    end,
    cancel,
    setTool,
    stepBrushSize,
    setMode,
    setBrushSize,
    setTolerance,
    setRefine,
    setCropBox,
    setExtension,
    setExtendFeather,
    clearExtension,
    loadSelection,
    toggleMask,
    invert,
    undo,
    redo,
    clear,
    draftState,
    restoreDraft,
  };
}
