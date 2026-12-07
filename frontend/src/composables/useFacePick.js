// Detail face's pick mode (the lightbox Edit tab, Quick changes).
//
// A mode the way Crop is one: pressing the tool rings the face PixlStash
// would choose, a click on another face switches, and the bar over the
// picture finishes the pick by opening the Run popup on the face-detailer
// built-in, with that face's box as the selection and its person's LoRA
// added. While it is on, Run edit and More settings wait (the Edit tab greys
// them), so the bar's Detail face… is the one action on screen.

import { computed, reactive } from "vue";
import { getCharacterName } from "../api/characters";
import { listWorkflowCards } from "../api/workflows";
import {
  defaultFace,
  faceBlockedReason,
  faceSelection,
  fetchFaceDetailBoxes,
  findFaceDetailer,
  personLoraState,
} from "../utils/faceDetail";

/**
 * *pictureUrl*, optional, is the whole picture as the lightbox shows it: the
 * Run popup draws the face's box on it, which a square thumbnail cannot hold.
 */
export function useFacePick({ pictureId, pictureUrl, runDialogStore, beforeOpen }) {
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
    pickedId: null,
    detailer: null,
  });
  let ask = 0;

  function nameOf(face) {
    if (face?.character_id == null) return "";
    return state.names[face.character_id] || "";
  }

  function blockedReason(face) {
    return faceBlockedReason(
      face,
      nameOf(face),
      face?.character_id == null ? undefined : state.loras[face.character_id],
    );
  }

  const picked = computed(
    () => state.faces.find((face) => face.face_id === state.pickedId) || null,
  );

  /** Why the bar's Detail face… is greyed, or "" when it runs. */
  const confirmReason = computed(() => {
    if (state.loading) return "Finding the faces…";
    if (state.error) return state.error;
    if (!state.detailer) {
      return "The Z-Image Face Detailer workflow is not on the Workflows page. Add it back from Workflows to detail faces.";
    }
    if (!state.faces.length) return "No faces were found on this picture.";
    if (!picked.value) return "Click a face on the picture.";
    return blockedReason(picked.value);
  });

  function label(face) {
    const name = nameOf(face);
    if (face.character_id == null) return "Nobody named";
    const lora = state.loras[face.character_id];
    if (lora === null) return `${name || "Someone"} · no LoRA`;
    if (lora === false) return `${name || "Someone"} · no Z-Image LoRA`;
    if (lora === "unread") return `${name || "Someone"} · LoRAs unread`;
    return name || "…";
  }

  function stop() {
    ask += 1;
    state.active = false;
    state.loading = false;
  }

  async function start() {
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
      pickedId: null,
    });
    try {
      const [boxes, cards] = await Promise.all([
        fetchFaceDetailBoxes(id),
        listWorkflowCards(),
      ]);
      if (mine !== ask) return;
      state.width = boxes.width;
      state.height = boxes.height;
      state.faces = boxes.faces || [];
      state.detailer = findFaceDetailer(cards?.cards);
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
            personLoraState(characterId).catch((err) => {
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
      state.pickedId =
        defaultFace(state.faces, (face) => !!blockedReason(face))?.face_id ??
        null;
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

  function pick(face) {
    state.pickedId = face.face_id;
  }

  /** Open the Run popup on the detailer, this face as the selection. */
  function confirm() {
    if (confirmReason.value) return false;
    const face = picked.value;
    const id = Number(pictureId.value);
    beforeOpen?.();
    runDialogStore.openRun({
      // The picture is what is edited: its own recipe is not read.
      kind: "edit",
      pictureIds: [id],
      workflowId: state.detailer.id,
      stack: true,
      fromEditTab: true,
      selection: faceSelection(face, state.width, state.height),
      lora: {
        entityType: "character",
        entityId: face.character_id,
        name: nameOf(face),
      },
      faceDetail: { name: nameOf(face), pictureUrl: pictureUrl?.value || "" },
    });
    state.active = false;
    return true;
  }

  return {
    state,
    picked,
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
