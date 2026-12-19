// The operations whose menu lists workflows, and which workflows fit each.
//
// One rule, read in two places: the operation's page in the Workflows screen
// (`OperationWorkflowsPanel`), where the owner chooses what a menu lists, and
// the dialog that shows the menu (the sheets step, the Edit tab). Each
// dialog still asks ComfyUI whether its listed workflows run; it no longer
// asks about every workflow in the library.
//
// What a menu lists: PixlStash's own workflows that fit, unless the owner
// switched one off, then the owner's own ticked ones in their order. The
// default, when one is set and still listed, comes first, so a dialog that
// starts on its first workflow starts on it. With none, an operation's
// `prefer` picks which comes first.

import {
  MISSING_MODELS,
  MISSING_NODES,
  MODELS_DOWNLOADING,
  PACK_OUTDATED,
  PICTURE_INPUT_UNFILLED,
  UNCHECKED_CODES,
  readReason,
} from "./runReasons";
import { DETAILER_TYPES } from "./faceDetail";

const KLEIN = /klein/i;

/** The diffusion-model families a sheet can be drawn on, by engine key. */
const SHEET_FAMILIES = {
  moss: "moss_image",
  krea: "krea2",
  qwen: "qwen",
  klein: "flux2",
  minimax: "minimax_h3",
  minimaxImage: "minimax_h3_image",
};

/** The engines that keep the person in a reference picture. */
const REFERENCE_ENGINES = ["qwen", "klein", "minimax", "minimaxImage"];

/**
 * The key of the engine *card* draws a sheet with, or null. Read off its
 * diffusion model only: a Krea 2, MOSS-Image or Z-Image graph loads a Qwen
 * text encoder, and matching on that is how Krea 2's style reference got
 * listed. FLUX.2 counts only as Klein.
 *
 * @param {Object} card
 * @returns {?string}
 */
export function sheetEngineKey(card) {
  const model = (card?.models || []).find((m) =>
    ["unet", "checkpoint"].includes(m.kind),
  );
  const family = model?.base_model_family;
  if (family === "flux2") {
    return KLEIN.test(`${model.base_model || ""} ${model.filename || ""}`)
      ? "klein"
      : null;
  }
  return (
    Object.keys(SHEET_FAMILIES).find((key) => SHEET_FAMILIES[key] === family) ||
    null
  );
}

/** Whether *card* can draw a character sheet from a reference picture. */
export function drawsFromReference(card) {
  return (
    card?.reference_inputs > 0 &&
    REFERENCE_ENGINES.includes(sheetEngineKey(card))
  );
}

/** Whether *card* draws a character sheet from words alone. */
export function drawsCharacterSheet(card) {
  return (
    card?.type === "txt2img" &&
    !card.reference_inputs &&
    Boolean(card.sheet_layout || sheetEngineKey(card))
  );
}

/** Whether *card* draws an object sheet: prose only, never MOSS-Image. */
export function drawsObjectSheet(card) {
  const engine = sheetEngineKey(card);
  return (
    card?.type === "txt2img" &&
    !card.reference_inputs &&
    !card.sheet_layout &&
    Boolean(engine) &&
    engine !== "moss"
  );
}

/** The few words a row gives for a type that is not the operation's. */
function wrongType(card, wanted) {
  if (card?.type === "video") return "Makes a video";
  if (card?.type === "txt2img") return "No picture input";
  return `Not ${wanted}`;
}

/**
 * Each operation: its id (the server's), its words, its sidebar glyph, where
 * its menu is, its entry in the Guide's *Build your own workflows*, and `whyNot(card)`, "" when the card fits and otherwise the
 * few words its row says instead of "Fits".
 */
export const OPERATIONS = [
  {
    id: "character_sheet",
    label: "Character sheet",
    icon: "mdi-account-box-multiple-outline",
    where: "The Character sheets dialog",
    guide: "character-sheet-workflow",
    sheet: true,
    whyNot(card) {
      if (drawsCharacterSheet(card) || drawsFromReference(card)) return "";
      if (card?.type === "video") return "Makes a video";
      if (card?.reference_inputs > 0) return "Model can't keep the person";
      if (card?.type !== "txt2img") return "Not text to image";
      return "Model not supported";
    },
  },
  {
    id: "object_sheet",
    label: "Object sheet",
    icon: "mdi-cube-outline",
    where: "The Object sheets dialog",
    guide: "item-sheet-workflow",
    sheet: true,
    // No object sheet has been probed on any other model yet, so with no
    // default chosen the menu starts on MiniMax H3 Image.
    prefer: (card) => sheetEngineKey(card) === "minimaxImage",
    whyNot(card) {
      if (drawsObjectSheet(card)) return "";
      if (card?.type === "video") return "Makes a video";
      if (card?.reference_inputs > 0) return "Takes a picture";
      if (card?.type !== "txt2img") return "Not text to image";
      if (card.sheet_layout || sheetEngineKey(card) === "moss") {
        return "Draws people only";
      }
      return "Model not supported";
    },
  },
  {
    id: "img2img",
    label: "Image to Image",
    icon: "mdi-image-edit-outline",
    where: "The Edit tab, with no selection and not extending,",
    guide: "image-to-image",
    whyNot: (card) =>
      card?.type === "img2img" ? "" : wrongType(card, "image to image"),
  },
  {
    id: "inpaint",
    label: "Inpaint",
    icon: "mdi-brush-outline",
    where: "The Edit tab, with a selection,",
    guide: "inpaint",
    whyNot: (card) => (card?.type === "inpaint" ? "" : wrongType(card, "inpaint")),
  },
  {
    id: "outpaint",
    label: "Outpaint",
    icon: "mdi-arrow-expand-all",
    where: "The Edit tab, when extending a picture,",
    guide: "outpaint",
    whyNot: (card) =>
      card?.type === "outpaint" ? "" : wrongType(card, "outpaint"),
  },
  {
    id: "face_detailer",
    label: "Face detailer",
    icon: "mdi-face-recognition",
    where: "Detail faces, in the Edit tab,",
    guide: "face-detailer",
    whyNot: (card) =>
      DETAILER_TYPES.has(card?.type) ? "" : wrongType(card, "a face detailer"),
  },
];

/** The route of an operation's entry in the Guide. */
export function guideRoute(op) {
  return {
    path: "/guide/build-workflows",
    query: { view: "docs", task: op.guide },
  };
}

/** Where the operation pages keep what each workflow's check answered. */
export const FIT_CACHE_KEY = "pixlstash:operationFits:v2";
/** Where they keep the workflows Convert could not change, and why. */
export const TRIED_KEY = "pixlstash:operationTried:v1";

/** @returns {?Object} the operation with this id. */
export function operationById(id) {
  return OPERATIONS.find((op) => op.id === id) || null;
}

const nameCollator = new Intl.Collator(undefined, { numeric: true });
const byName = (a, b) => nameCollator.compare(a.name ?? "", b.name ?? "");

/**
 * The cards an operation's menu lists, in menu order.
 *
 * @param {Object} op - an `OPERATIONS` entry.
 * @param {Array<Object>} cards - every workflow card.
 * @param {?{listed: string[], off: string[], default_id: ?string}} choice
 * @returns {Array<Object>}
 */
export function operationMenu(op, cards, choice) {
  const fits = (cards || []).filter((card) => !op.whyNot(card));
  const byId = new Map(fits.map((card) => [card.id, card]));
  const off = new Set(choice?.off || []);
  const own = [...new Set(choice?.listed || [])]
    .map((id) => byId.get(id))
    .filter((card) => card && !card.built_in);
  const menu = [
    ...fits.filter((card) => card.built_in && !off.has(card.id)).sort(byName),
    ...own,
  ];
  let at = menu.findIndex((card) => card.id === choice?.default_id);
  if (at < 0 && op.prefer) at = menu.findIndex(op.prefer);
  if (at > 0) menu.unshift(...menu.splice(at, 1));
  return menu;
}

/** The few words for a pre-flight code, as a row's status. */
const SHORT = {
  [MISSING_MODELS]: "Missing model",
  [MISSING_NODES]: "Missing nodes",
  [MODELS_DOWNLOADING]: "Model downloading",
  [PACK_OUTDATED]: "Needs a node update",
};

/**
 * A row's fit, read off a pre-flight answer. A picture input with nothing in
 * it is no objection: the dialog fills it. `checked: false` means ComfyUI
 * never answered, so nothing is known and nothing is remembered.
 *
 * `pictureInput: false` is a text-only sheet, which puts no picture in: an
 * empty picture input is then a refusal, as the sheets step reads it.
 *
 * @param {{groups?: Array<Object>}} answer
 * @param {{pictureInput?: boolean}} [options]
 * @returns {{fits: boolean, checked: boolean, text: string, tip: string,
 *   missing?: boolean, download?: string[]}}
 */
export function fitFromPreflight(answer, { pictureInput = true } = {}) {
  const reasons = (answer?.groups || [])
    .flatMap((group) => group.reasons || [])
    .filter(
      (reason) => !(pictureInput && reason?.code === PICTURE_INPUT_UNFILLED),
    );
  const unchecked = reasons.find((r) => UNCHECKED_CODES.includes(r.code));
  if (unchecked) {
    return {
      fits: false,
      checked: false,
      text: "Not checked",
      tip: readReason(unchecked).text,
    };
  }
  if (!reasons.length) return { fits: true, checked: true, text: "Fits", tip: "" };
  const fit = {
    fits: false,
    checked: true,
    text: SHORT[reasons[0].code] || "Will not run",
    tip: readReason(reasons[0]).text,
    // Only something this machine lacks: a model, a node, a pack update.
    missing: reasons.every((reason) => reason.code in SHORT),
  };
  // Only models stand in its way: `download` lists the missing files
  // PixlStash knows where to get (maybe none), so the row can offer them and
  // be checked again when one lands.
  const MODEL_CODES = [MISSING_MODELS, MODELS_DOWNLOADING];
  if (reasons.every((reason) => MODEL_CODES.includes(reason.code))) {
    fit.download = reasons
      .filter((reason) => reason.code === MISSING_MODELS)
      .flatMap((reason) => reason.models || [])
      .filter((model) => model?.file && model.downloadable)
      .map((model) => String(model.file));
  }
  return fit;
}

/**
 * What a sheet also needs, past running at all: a picture size to set and,
 * drawn from a reference, a picture input to put it in and a prompt to write
 * the sheet into. The sheets step's own rule (`checkCard`). Null when it has
 * all of them.
 *
 * @param {?Object} full - the workflow's detail card, with its `defaults`.
 * @param {{groups?: Array<Object>}} answer - its pre-flight.
 * @param {boolean} reference - drawn from a reference picture.
 * @returns {?{fits: false, checked: true, text: string, tip: string}}
 */
export function sheetFit(full, answer, reference) {
  const no = (text, tip) => ({ fits: false, checked: true, text, tip });
  const sizes = (full?.defaults || []).some((d) =>
    ["width", "height"].includes(d.input_name),
  );
  if (!sizes) {
    return no(
      "No picture size",
      "It has no width or height to set, so it can't draw a sheet.",
    );
  }
  if (!reference) return null;
  const groups = answer?.groups || [];
  const inputs = groups
    .flatMap((g) => g.picture_inputs || [])
    .filter((input) => input.mode !== "fixed");
  if (!inputs.length) {
    return no("No picture input", "It has no picture input to put the reference in.");
  }
  if (!groups.some((g) => g.prompt?.positive_settable)) {
    return no(
      "No prompt to write",
      "It has no prompt PixlStash can write the sheet into.",
    );
  }
  return null;
}
