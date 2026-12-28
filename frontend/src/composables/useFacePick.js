// Detail face's pick mode (the lightbox Edit tab, Quick changes).
//
// A mode the way Crop is one: pressing the tool rings the face PixlStash
// would choose, a click on another face switches, Ctrl-click adds or removes
// one and Shift-click picks every face up to it, left to right. The
// Edit tab's Detail face…, in Run edit's place, finishes the pick by opening the Run popup on a face detailer (the
// one that fits the person's LoRA best; the popup's Workflow list offers the
// others the Face detailer operation's menu lists), with that face's box as
// the selection and its person's LoRA added. While it is on, Run edit is away and More settings is greyed,
// so Detail face… is the one action on screen.

import { computed, reactive } from "vue";
import { getCharacterName } from "../api/characters";
import { listWorkflowCards } from "../api/workflows";
import { useWorkflowOperationsStore } from "../stores/useWorkflowOperationsStore";
import {
  MAX_FACES,
  defaultFace,
  detailerFamilies,
  detailerModels,
  faceBlockedReason,
  faceSelection,
  fetchFaceDetailBoxes,
  leftToRight,
  personLoraState,
} from "../utils/faceDetail";

/**
 * *pictureUrl*, optional, is the whole picture as the lightbox shows it: the
 * Run popup draws the face's box on it, which a square thumbnail cannot hold.
 * *stack*, optional, answers the Edit tab's Stack with the original.
 */
export function useFacePick({
  pictureId,
  pictureUrl,
  runDialogStore,
  beforeOpen,
  stack,
  skinDetailThen,
}) {
  const operations = useWorkflowOperationsStore();
  const state = reactive({
    active: false,
    loading: false,
    error: "",
    width: 0,
    height: 0,
    faces: [],
    names: {},
    // character id -> personLoraState's answer
    loras: {},
    // The picked faces' ids. A face that cannot be detailed is only ever
    // picked alone, for the bar to say why.
    pickedIds: [],
    // Where a Shift-click's range starts: the face last clicked without it.
    anchorId: null,
    // The detailers the Face detailer operation's menu lists, in its order.
    detailers: [],
  });
  let ask = 0;
  // What the last confirm opened the popup on, for "Pick faces again".
  let confirmed = { pictureId: null, ids: [] };

  function nameOf(face) {
    if (face?.character_id == null) return "";
    return state.names[face.character_id] || "";
  }

  /** The detailers' base models in words: "Z-Image or Krea 2". */
  const models = computed(() => detailerModels(state.detailers));

  function blockedReason(face) {
    return faceBlockedReason(
      face,
      nameOf(face),
      face?.character_id == null ? undefined : state.loras[face.character_id],
      models.value,
    );
  }

  const ordered = computed(() => leftToRight(state.faces));
  /** The picked faces, in the order they are redrawn. */
  const picked = computed(() =>
    ordered.value.filter((face) => state.pickedIds.includes(face.face_id)),
  );
  const canDetail = computed(() =>
    ordered.value.filter((face) => !blockedReason(face)),
  );
  /** Whether there is more than one face to pick. */
  const several = computed(() => canDetail.value.length > 1);

  /** Why Detail face… is greyed, or "" when it runs. */
  const confirmReason = computed(() => {
    if (state.loading) return "Finding the faces…";
    if (state.error) return state.error;
    if (!state.detailers.length) {
      return "No face detailer is listed. Choose some on the Face detailer page under Operations in Workflows.";
    }
    if (!state.faces.length) return "No faces were found on this picture.";
    if (!picked.value.length) return "Click a face on the picture.";
    if (picked.value.length > MAX_FACES) {
      return `At most ${MAX_FACES} faces can be redrawn at a time.`;
    }
    return blockedReason(picked.value[0]);
  });

  function isPicked(face) {
    return state.pickedIds.includes(face.face_id);
  }

  /**
   * A face's place in the run, or for a face not picked the place it would
   * take; 0 (no number) with one face to pick, or for one that cannot be.
   */
  function runNumber(face) {
    if (!several.value || blockedReason(face)) return 0;
    return (
      ordered.value
        .filter((other) => other.face_id === face.face_id || isPicked(other))
        .findIndex((other) => other.face_id === face.face_id) + 1
    );
  }

  function label(face) {
    const name = nameOf(face);
    if (face.character_id == null) return "Nobody named";
    const lora = state.loras[face.character_id];
    if (lora === null) return `${name || "Someone"} · no LoRA`;
    if (lora === false) {
      return `${name || "Someone"} · no ${models.value || "matching"} LoRA`;
    }
    if (lora === "unread") return `${name || "Someone"} · LoRAs unread`;
    return name || "…";
  }

  function stop() {
    ask += 1;
    state.active = false;
    state.loading = false;
  }

  /** *keep* picks the faces the last confirm was made with again. */
  async function start({ keep = false } = {}) {
    const id = Number(pictureId.value);
    if (!Number.isFinite(id) || id <= 0) return;
    const mine = ++ask;
    Object.assign(state, {
      active: true,
      loading: true,
      error: "",
      faces: [],
      names: {},
      loras: {},
      pickedIds: [],
      anchorId: null,
    });
    try {
      const [boxes, cards] = await Promise.all([
        fetchFaceDetailBoxes(id),
        listWorkflowCards(),
        operations.load(),
      ]);
      if (mine !== ask) return;
      state.width = boxes.width;
      state.height = boxes.height;
      state.faces = boxes.faces || [];
      state.detailers = operations.menu("face_detailer", cards?.cards);
      const families = detailerFamilies(state.detailers);
      const people = [
        ...new Set(
          state.faces.map((f) => f.character_id).filter((c) => c != null),
        ),
      ];
      await Promise.all(
        people.map(async (characterId) => {
          const [name, lora] = await Promise.all([
            getCharacterName(characterId)
              .then((data) => data?.name || "")
              .catch((err) => {
                console.debug(`No name for character ${characterId}`, err);
                return "";
              }),
            // One person's shelf read failing leaves only their face unread.
            personLoraState(characterId, families).catch((err) => {
              console.warn(`No LoRA state for character ${characterId}`, err);
              return "unread";
            }),
          ]);
          if (mine !== ask) return;
          state.names[characterId] = name;
          state.loras[characterId] = lora;
        }),
      );
      if (mine !== ask) return;
      const again =
        keep && confirmed.pictureId === id
          ? canDetail.value.filter((face) => confirmed.ids.includes(face.face_id))
          : [];
      const first = defaultFace(state.faces, (face) => !!blockedReason(face));
      state.pickedIds = (again.length ? again : first ? [first] : []).map(
        (face) => face.face_id,
      );
      state.anchorId = state.pickedIds[0] ?? null;
    } catch (err) {
      if (mine !== ask) return;
      console.warn("Detail face: could not read the faces", err);
      state.error =
        err?.response?.status === 503
          ? "Face detection is busy or unavailable. Try again in a moment."
          : "Could not read the faces on this picture.";
    } finally {
      if (mine === ask) state.loading = false;
    }
  }

  function toggle() {
    if (state.active) stop();
    else void start();
  }

  /**
   * A click on *face*, as in a file list: alone it is the one picked, with
   * Ctrl (or Cmd) it is added or taken off, and with Shift every face from the
   * last one clicked up to it is picked, left to right.
   */
  function pick(face, { ctrlKey = false, metaKey = false, shiftKey = false } = {}) {
    const id = face.face_id;
    const able = canDetail.value;
    if (shiftKey || ctrlKey || metaKey) {
      if (blockedReason(face)) return;
      const from = able.findIndex((other) => other.face_id === state.anchorId);
      if (shiftKey && from >= 0) {
        const to = able.findIndex((other) => other.face_id === id);
        state.pickedIds = able
          .slice(Math.min(from, to), Math.max(from, to) + 1)
          .map((other) => other.face_id);
        return;
      }
      // Only faces that can be detailed join: one picked to read why goes.
      const held = able.filter(isPicked).map((other) => other.face_id);
      state.pickedIds = held.includes(id)
        ? held.filter((other) => other !== id)
        : [...held, id];
    } else {
      state.pickedIds = [id];
    }
    state.anchorId = id;
  }

  /**
   * Open the Run popup on a detailer, the first face as the selection and
   * every face in `faceDetail.faces`. No workflow is named: the popup opens
   * on the detailer that fits the people's LoRAs best, as Create with LoRA
   * does.
   */
  function confirm() {
    if (confirmReason.value) return false;
    const [face] = picked.value;
    const id = Number(pictureId.value);
    confirmed = { pictureId: id, ids: [...state.pickedIds] };
    // Then: a skin-detail result is detailed on its original, and its skin detail rides along.
    const then = skinDetailThen?.() ?? null;
    beforeOpen?.();
    runDialogStore.openRun({
      // The picture is what is edited: its own recipe is not read.
      kind: "edit",
      pictureIds: [then?.pictureId ?? id],
      skinDetail: then?.people ?? null,
      stack: stack?.() ?? true,
      fromEditTab: true,
      selection: faceSelection(face, state.width, state.height),
      lora: {
        entityType: "character",
        entityId: face.character_id,
        name: nameOf(face),
      },
      // The picture's size as the selection's fractions measure it, for Blend.
      faceDetail: {
        name: nameOf(face),
        pictureUrl: pictureUrl?.value || "",
        width: state.width,
        height: state.height,
        faces: picked.value.map((each) => ({
          faceId: each.face_id,
          personId: each.character_id,
          name: nameOf(each),
          selection: faceSelection(each, state.width, state.height),
        })),
      },
    });
    state.active = false;
    return true;
  }

  return {
    state,
    picked,
    several,
    isPicked,
    runNumber,
    confirmReason,
    label,
    blockedReason,
    nameOf,
    start,
    stop,
    toggle,
    pick,
    confirm,
  };
}
