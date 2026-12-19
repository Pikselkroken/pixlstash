// Pure helpers for the Skin detail UI: colours, labels, strength ranges and the
// facts a dialog states before it changes anything. No API calls here.

import { SET_COLORS } from "./setAppearance";

/** The layer kinds, in the order the Add layer menu lists them. */
export const SKIN_KINDS = ["moles", "freckles", "blemishes"];

const KIND_LABEL = { moles: "Moles", freckles: "Freckles", blemishes: "Blemishes" };
const KIND_ICON = {
  moles: "mdi-circle-outline",
  freckles: "mdi-dots-grid",
  blemishes: "mdi-blur",
};

/** The human label of a kind ("Moles"). */
export function kindLabel(kind) {
  return KIND_LABEL[kind] ?? String(kind);
}

/** The icon of a kind (a Material Design Icons name). */
export function kindIcon(kind) {
  return KIND_ICON[kind] ?? "mdi-help-circle-outline";
}

/**
 * The palette colour of a set. Sets cycle through the same palette projects
 * use, by the set's colour index (the server stores the index).
 * @param {number} index
 * @returns {string} a colour value from SET_COLORS.
 */
export function setColour(index) {
  const n = SET_COLORS.length;
  const i = (((Number(index) || 0) % n) + n) % n;
  return SET_COLORS[i].value;
}

/**
 * The colour index a new set should be given: the next in the cycle after the
 * person's existing sets, so the pre-picked colour is the one the server would
 * pick on its own.
 * @param {Array<{colour: number}>} sets
 * @returns {number}
 */
export function nextSetColourIndex(sets) {
  return (sets?.length ?? 0) % SET_COLORS.length;
}

/**
 * The strength range of a layer kind, from the GET's `limits`:
 * `{min, max, default}`. Never hard-coded: the limits come from the server.
 * @param {Object} limits - the `limits` object of the GET.
 * @param {string} kind
 * @returns {{min: number, max: number, default: number}|null} null when the
 *   server gave no range for the kind.
 */
export function strengthRange(limits, kind) {
  const row = limits?.strength?.[kind];
  if (!Array.isArray(row) || row.length < 3) return null;
  return { min: row[0], max: row[1], default: row[2] };
}

/** The set a layer belongs to, read from the set's own membership list. */
export function layersOfSet(set, layers) {
  if (!set) return [];
  const byId = new Map((layers ?? []).map((l) => [l.id, l]));
  return (set.layers ?? [])
    .map((ref) => ({ ...byId.get(ref.layer_id), strength: ref.strength }))
    .filter((l) => l.id != null);
}

/** Strengths of a set as `{layer_id: strength}`, the shape the preview takes. */
export function strengthsOf(set) {
  const out = {};
  for (const ref of set?.layers ?? []) out[ref.layer_id] = ref.strength;
  return out;
}

/** The other sets a layer is in, besides `setId`. */
export function otherSetsOf(layer, setId, sets) {
  const byId = new Map((sets ?? []).map((s) => [s.id, s]));
  return (layer?.set_ids ?? [])
    .filter((id) => id !== setId)
    .map((id) => byId.get(id))
    .filter(Boolean);
}

/** A short line for a layer row: what it holds, not its name. */
export function layerSummary(layer) {
  if (!layer) return "";
  if (layer.kind === "freckles") {
    return `amount ${fmt(layer.amount)} · nose ${fmt(layer.nose)}`;
  }
  if (layer.kind === "moles") {
    const n = layer.moles?.length ?? 0;
    return `${n} ${n === 1 ? "mole" : "moles"}`;
  }
  if (layer.kind === "blemishes") {
    const n = layer.blemishes?.length ?? 0;
    return `${n} ${n === 1 ? "mark" : "marks"}`;
  }
  return "";
}

function fmt(v) {
  return v == null ? "" : Number(v).toFixed(2);
}

/**
 * What deleting a set would do to its layers, for the confirm dialog.
 * `surviving` layers are also used by another set and stay; `onlyHere` layers
 * belong to this set alone and are kept unless the user ticks delete.
 * @param {Object} set
 * @param {Array<Object>} layers - the person's layers.
 * @returns {{surviving: Array<Object>, onlyHere: Array<Object>}}
 */
export function deletePlan(set, layers) {
  const members = layersOfSet(set, layers);
  const surviving = [];
  const onlyHere = [];
  for (const layer of members) {
    const others = (layer.set_ids ?? []).filter((id) => id !== set.id);
    (others.length ? surviving : onlyHere).push(layer);
  }
  return { surviving, onlyHere };
}

/**
 * The picture-side request body for a preview or an apply: the chosen set and
 * its strengths, per person, as the plugin's `people` parameter expects.
 * @param {Array<{characterId: number, set: Object}>} picks
 * @returns {Object<string, {set_id: number, strengths: Object<string, number>}>}
 */
export function peopleParam(picks) {
  const out = {};
  for (const { characterId, set } of picks) {
    out[String(characterId)] = { set_id: set.id, strengths: strengthsOf(set) };
  }
  return out;
}

/**
 * The strengths a user changed for a run: only the rows that differ from the
 * saved value. Empty when nothing changed.
 * @param {Object<string, number>} saved
 * @param {Object<string, number>} current
 * @returns {Array<number>} the layer ids whose strength changed.
 */
export function changedLayerIds(saved, current) {
  return Object.keys(current ?? {})
    .filter((id) => Number(current[id]) !== Number(saved?.[id]))
    .map(Number);
}

/**
 * A short name for each version in a comparison: "Original", then the strength of the one layer that sets the
 * results apart ("0.55"), or "Try 1", "Try 2" when they differ in more than that, or in something else.
 * @param {Array<{picture_id: number, strengths: Object<string, number>|null}>} versions - in the order they were made.
 * @param {number|null} originalId
 * @returns {Map<number, string>} picture id to name.
 */
export function versionNames(versions, originalId) {
  const results = versions.filter((v) => v.picture_id !== originalId);
  const layers = [...new Set(results.flatMap((v) => Object.keys(v.strengths ?? {})))];
  const apart =
    results.length < 2
      ? layers
      : layers.filter((id) => results.some((v) => v.strengths?.[id] !== results[0].strengths?.[id]));
  const values = results.map((v) => v.strengths?.[apart[0]]);
  // A result from before strengths were kept has none to tell.
  const told =
    apart.length === 1 && results.every((v) => v.strengths) && new Set(values.map(fmt)).size === values.length;
  const names = new Map(versions.map((v) => [v.picture_id, "Original"]));
  results.forEach((v, i) =>
    names.set(v.picture_id, told ? fmt(values[i]) || "None" : `Try ${i + 1}`),
  );
  return names;
}
