/**
 * What a Studio card's menu does to the item behind it, by kind (#2819).
 *
 * A scene is a Studio record; a person is a character; an outfit, a location
 * and a prop are picture sets listed in the Studio. Each verb goes to the API
 * that owns that thing, so the Studio's grid does what Media's sidebar does to
 * the same person or set.
 */
import { deleteCharacter, getCharacter, patchCharacter } from "../api/characters";
import {
  bulkAddPicturesToSet,
  createPictureSet,
  deletePictureSet,
  getPictureSet,
  patchPictureSet,
} from "../api/pictureSets";
import {
  createScene,
  deleteScene,
  getScene,
  getStudioOverview,
  listSetInStudio,
  patchScene,
} from "../api/studio";
import { isPlaceholderName, nameFromDescription } from "./itemNames";
import { getEntityProjectIds } from "./projectMembership";
import { ITEM_KINDS } from "./sheetKinds";

/** A card's key in a selection: kinds share ids, so the kind is in it. */
export const cardKey = (card) => `${card.kind}:${card.id}`;

/**
 * *items* with each draw's placeholder where its item will land:
 * `[{ key, item, index }]` for an item (`index` its place in *items*),
 * `[{ key, draw }]` for a draw. The overview lists sets by name in SQLite's
 * byte order (`ORDER BY PictureSet.name`), which `<` matches for every name
 * short of rare characters past U+E000, and a draw's `name` is the one its
 * set is made with (a taken name is refused, so no draw ties a card).
 */
export function withDraws(items, draws) {
  const left = [...draws].sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  const asTile = (draw) => ({ key: `draw:${draw.key}`, draw });
  const out = [];
  items.forEach((item, index) => {
    while (left.length && left[0].name < item.name) out.push(asTile(left.shift()));
    out.push({ key: cardKey(item), item, index });
  });
  return [...out, ...left.map(asTile)];
}

const SET_KINDS = new Set(["outfit", "location", "prop"]);

/** Why a card cannot be duplicated, or "" when it can. */
export function duplicateReason(card) {
  return card.kind === "cast"
    ? "A person can't be duplicated: their faces are theirs alone."
    : "";
}

/** A name not among `taken`: "Pub copy", then "Pub copy 2", … */
export function copyName(name, taken) {
  const used = new Set(taken);
  for (let n = 1; ; n += 1) {
    const candidate = n === 1 ? `${name} copy` : `${name} copy ${n}`;
    if (!used.has(candidate)) return candidate;
  }
}

/**
 * A copy of the card's item, under a free name: a scene's cast, props,
 * setting and camera (not its takes, which are pictures of the original); a
 * set's pictures, project and description, listed in the Studio as the same
 * kind. Returns the copy's `{ id, name }`.
 */
export async function duplicateCard(card, takenNames) {
  const name = copyName(card.name, takenNames);
  if (card.kind === "scene") {
    const scene = await getScene(card.id);
    const made = await createScene({
      name,
      project_id: scene.project_id ?? null,
      location_set_id: scene.location_set_id ?? null,
    });
    try {
      await patchScene(made.id, {
        camera: scene.camera,
        setting: scene.setting,
        cast: scene.cast,
        props: scene.props,
      });
    } catch (e) {
      // Half a copy is not a copy: take the empty scene away again.
      await deleteScene(made.id).catch((err) =>
        console.warn("Couldn't remove a half-made scene copy", made.id, err),
      );
      throw e;
    }
    return { id: made.id, name };
  }
  if (!SET_KINDS.has(card.kind)) throw new Error(duplicateReason(card));
  const { picture_set: made } = await createPictureSet({
    name,
    description: card.description ?? "",
    project_ids: card.project_ids ?? [],
    ...(card.character_id != null ? { parent_character_id: card.character_id } : {}),
  });
  try {
    if (card.picture_ids?.length) await bulkAddPicturesToSet(made.id, card.picture_ids);
    await listSetInStudio(made.id, card.kind);
  } catch (e) {
    // Half a copy is not a copy: take the half-made set away again.
    await deletePictureSet(made.id).catch((err) =>
      console.warn("Couldn't remove a half-made set copy", made.id, err),
    );
    throw e;
  }
  return { id: made.id, name };
}

/** Delete the card's item: the scene, the person or the set. Pictures stay. */
export async function deleteCard(card) {
  if (card.kind === "scene") return deleteScene(card.id);
  if (card.kind === "cast") return deleteCharacter(card.id);
  return deletePictureSet(card.id);
}

/**
 * The projects the card's item is in now, not the card's own list: another
 * window may have changed them, and a save replaces the whole list.
 */
async function storedProjectIds(card) {
  if (card.kind === "cast") return getEntityProjectIds(await getCharacter(card.id));
  if (card.kind !== "scene") {
    return getEntityProjectIds(await getPictureSet(card.id, { params: { info: true } }));
  }
  // Not `getScene`: that read says how an ended shoot went, and says it once.
  const { scenes } = await getStudioOverview();
  return getEntityProjectIds(scenes.find((scene) => scene.id === card.id));
}

/**
 * Put the card's item in a project, or take it out. A scene is in one project
 * at most, so adding moves it; a person or a set can be in several.
 */
export async function setCardProject(card, projectId, add) {
  const current = await storedProjectIds(card);
  if (card.kind === "scene") {
    if (!add && !current.includes(projectId)) return;
    return patchScene(card.id, { project_id: add ? projectId : null });
  }
  const next = add
    ? [...new Set([...current, projectId])]
    : current.filter((id) => id !== projectId);
  const body = { project_ids: next };
  return card.kind === "cast" ? patchCharacter(card.id, body) : patchPictureSet(card.id, body);
}

/** The red block's count. Scenes alone have none: nothing leaves Media. */
function cardLoss(cards) {
  const kinds = new Set(cards.map((card) => card.kind));
  if (kinds.size === 1 && kinds.has("scene")) return null;
  const one = cards.length === 1;
  let label = one ? "set" : "sets";
  if (kinds.has("scene") || (kinds.has("cast") && kinds.size > 1)) label = "items";
  else if (kinds.has("cast")) label = one ? "person" : "people";
  return { count: cards.length, label };
}

/** The confirm for deleting `cards`, said by what goes and what stays. */
export function deleteWords(cards) {
  if (cards.length === 1) {
    const [card] = cards;
    const message = {
      scene: `“${card.name}” and its cast, props and setting go. Its takes stay in the library.`,
      cast: `“${card.name}” goes from the Studio and from Media. Their pictures stay in the library, no longer theirs.`,
    }[card.kind] ?? `The set “${card.name}” goes from the Studio and from Media. Its pictures stay in the library.`;
    return {
      title: card.kind === "scene" ? "Delete this scene?" : card.kind === "cast" ? "Delete this person?" : "Delete this set?",
      message,
      loss: cardLoss(cards),
      confirmLabel: "Delete",
      danger: true,
    };
  }
  return {
    title: `Delete ${cards.length} items?`,
    message:
      "Scenes go with their cast, props and setting; people and sets go from Media too. Every picture stays in the library.",
    loss: cardLoss(cards),
    confirmLabel: `Delete ${cards.length}`,
    danger: true,
  };
}

/**
 * Put an outfit in *person*'s wardrobe: one that is no one's becomes theirs;
 * another person's is copied for them, the same pictures in a set of their
 * own, so it is taken from nobody. A copy keeps the outfit's name, or names
 * the person when another set already has it. Returns the outfit's id.
 */
export async function addOutfitToWardrobe(outfit, person) {
  // An outfit still called "New outfit" is named from the words its sheet
  // was drawn from, kept as the set's description.
  const named = isPlaceholderName(outfit.name, ITEM_KINDS.outfit.newName)
    ? nameFromDescription(outfit.description) || outfit.name
    : outfit.name;
  if (outfit.character_id == null) {
    await patchPictureSet(outfit.id, {
      parent_character_id: person.id,
      ...(named !== outfit.name ? { name: named } : {}),
    });
    return outfit.id;
  }
  const body = {
    description: outfit.description ?? "",
    project_ids: outfit.project_ids ?? [],
    parent_character_id: person.id,
  };
  let made;
  try {
    ({ picture_set: made } = await createPictureSet({ ...body, name: named }));
  } catch (e) {
    if (e?.response?.status !== 409) throw e;
    ({ picture_set: made } = await createPictureSet({
      ...body,
      name: `${named} (${person.name})`,
    }));
  }
  try {
    if (outfit.picture_ids?.length) await bulkAddPicturesToSet(made.id, outfit.picture_ids);
    await listSetInStudio(made.id, "outfit");
  } catch (e) {
    // Half a copy is not a copy: take the half-made set away again.
    await deletePictureSet(made.id).catch((err) =>
      console.warn("Couldn't remove a half-made outfit copy", made.id, err),
    );
    throw e;
  }
  return made.id;
}

/** Rename the card's item: a scene, a person, or the set that is the item. */
export async function renameCard(card, name) {
  const body = { name };
  if (card.kind === "scene") return patchScene(card.id, body);
  if (card.kind === "cast") return patchCharacter(card.id, body);
  return patchPictureSet(card.id, body);
}
