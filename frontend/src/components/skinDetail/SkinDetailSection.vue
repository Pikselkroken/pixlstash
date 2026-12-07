<template>
  <!-- The Edit tab's Skin detail section (design D v2): a person, then one of
       her sets, then that set's layers with a strength each. Preview and Apply
       use the chosen set for this picture only. -->
  <div class="skin-detail" data-testid="skin-detail">
    <div class="section-label section-label--on-dark">
      <span>Skin detail</span>
    </div>

    <p v-if="peopleLoading" class="skin-detail__note">Reading the people on this picture…</p>
    <p v-else-if="!people.length" class="skin-detail__note">
      No one with a face on this picture has skin detail yet.
    </p>

    <template v-else-if="person">
      <AppSelect
        v-if="people.length > 1"
        v-model="personId"
        label="Person"
        hide-label
        :options="personOptions"
        data-testid="skin-detail-person"
      />

      <SkinDetailSetBand
        ref="band"
        :sets="skin.sets.value"
        :current-id="selectedSet?.id ?? null"
        @choose="chooseSet"
        @act="onSetAct"
      />

      <p v-if="skin.loadError.value" class="skin-detail__note" role="alert">
        {{ skin.loadError.value }}
      </p>

      <template v-else-if="!skin.sets.value.length">
        <p class="skin-detail__note">
          {{ person.name }} has no skin detail sets. Her layers are kept and can go into a new one.
        </p>
        <button
          type="button"
          class="skin-detail__action"
          data-testid="skin-detail-new-set"
          @click="openSetDialog('new', null)"
        >
          New set…
        </button>
      </template>

      <template v-else-if="selectedSet">
        <ul class="skin-detail__rows" aria-label="Layers in this set">
          <li
            v-for="layer in members"
            :key="layer.id"
            class="skin-detail__row"
            data-testid="skin-detail-layer"
          >
            <v-icon size="18" class="skin-detail__glyph" aria-hidden="true">{{
              kindIcon(layer.kind)
            }}</v-icon>
            <div class="skin-detail__info">
              <span class="skin-detail__name">{{ layer.name }}</span>
              <span class="skin-detail__summary">{{ layerSummary(layer) }}</span>
            </div>
            <span v-if="otherSetsOf(layer).length" class="skin-detail__shared">
              <v-icon size="14" aria-hidden="true">mdi-link-variant</v-icon>
              also in {{ otherSetsOf(layer).length }} {{ otherSetsOf(layer).length === 1 ? "set" : "sets" }}
            </span>
            <label class="skin-detail__strength">
              <span class="skin-detail__sr">Strength of {{ layer.name }}</span>
              <input
                type="range"
                :min="rangeOf(layer.kind).min"
                :max="rangeOf(layer.kind).max"
                step="0.01"
                :value="drafts[layer.id] ?? layer.strength"
                :aria-valuetext="fmt(drafts[layer.id] ?? layer.strength)"
                :data-testid="`skin-detail-strength-${layer.id}`"
                @input="setDraft(layer.id, Number($event.target.value))"
              />
              <output>{{ fmt(drafts[layer.id] ?? layer.strength) }}</output>
            </label>
            <v-menu location="bottom end" :offset="4">
              <template #activator="{ props: menuProps }">
                <button
                  v-bind="menuProps"
                  type="button"
                  class="skin-detail__more"
                  :aria-label="`More for ${layer.name}`"
                  aria-haspopup="menu"
                >
                  <v-icon size="18" aria-hidden="true">mdi-dots-vertical</v-icon>
                </button>
              </template>
              <div class="ctx-menu" role="menu" :aria-label="layer.name" @keydown="onMenuKeydown">
                <button type="button" class="ctx-item" role="menuitem" @click="openEditor(layer)">
                  <span class="ctx-icon" aria-hidden="true"></span>
                  <span class="ctx-label-text">Edit…</span>
                </button>
                <button
                  v-if="otherSetsOf(layer).length"
                  type="button"
                  class="ctx-item"
                  role="menuitem"
                  @click="copyForSet(layer)"
                >
                  <span class="ctx-icon" aria-hidden="true"></span>
                  <span class="ctx-label-text">Make a copy for {{ selectedSet.name }} only</span>
                </button>
                <button type="button" class="ctx-item" role="menuitem" @click="removeFromSet(layer)">
                  <span class="ctx-icon" aria-hidden="true"></span>
                  <span class="ctx-label-text">Remove from set</span>
                </button>
                <div class="ctx-sep" role="separator"></div>
                <button
                  type="button"
                  class="ctx-item ctx-item--danger"
                  role="menuitem"
                  @click="deleteLayer(layer)"
                >
                  <span class="ctx-icon" aria-hidden="true"></span>
                  <span class="ctx-label-text">Delete…</span>
                </button>
              </div>
            </v-menu>
          </li>
        </ul>
        <p v-if="!members.length" class="skin-detail__note">
          {{ selectedSet.name }} has no layers yet. Add one below.
        </p>

        <div v-if="changed" class="skin-detail__changed" role="status">
          <span>Changed for this run.</span>
          <button type="button" class="skin-detail__action" data-testid="skin-detail-save-set" @click="saveDraftsToSet">
            Save to {{ selectedSet.name }}
          </button>
        </div>

        <p v-if="buildState" class="skin-detail__note" :role="buildState.status === 'failed' ? 'alert' : 'status'">
          <template v-if="buildState.status === 'failed'">{{ buildState.message }}</template>
          <template v-else>{{ buildState.message || "Mapping the freckles from this face…" }}</template>
        </p>

        <div class="skin-detail__toolbar">
          <v-menu location="bottom start" :offset="4">
            <template #activator="{ props: menuProps }">
              <button
                v-bind="menuProps"
                type="button"
                class="skin-detail__action"
                aria-haspopup="menu"
                data-testid="skin-detail-add-layer"
              >
                Add layer
              </button>
            </template>
            <div class="ctx-menu skin-detail__menu" role="menu" aria-label="Add layer" @keydown="onMenuKeydown">
              <span class="section-label" role="none">New layer in {{ selectedSet.name }}</span>
              <button type="button" class="ctx-item" role="menuitem" @click="startNewLayer('moles')">
                <span class="ctx-icon" aria-hidden="true"></span>
                <span class="ctx-label-text">Moles: circle them on this picture</span>
              </button>
              <button type="button" class="ctx-item" role="menuitem" :disabled="buildBusy" @click="startFreckles">
                <span class="ctx-icon" aria-hidden="true"></span>
                <span class="ctx-label-text">Freckles: map from this face</span>
              </button>
              <button type="button" class="ctx-item" role="menuitem" @click="startBlemishes">
                <span class="ctx-icon" aria-hidden="true"></span>
                <span class="ctx-label-text">Blemishes: a new placement</span>
              </button>
              <template v-if="otherSetLayers.length">
                <div class="ctx-sep" role="separator"></div>
                <span class="section-label" role="none">From her other sets</span>
                <button
                  v-for="layer in otherSetLayers"
                  :key="`o-${layer.id}`"
                  type="button"
                  class="ctx-item"
                  role="menuitem"
                  @click="addExisting(layer)"
                >
                  <span class="ctx-icon" aria-hidden="true"></span>
                  <span class="ctx-label-text">{{ layer.name }}</span>
                  <span class="ctx-meta">{{ layer.set_ids.length }}</span>
                </button>
              </template>
              <template v-if="unsetLayers.length">
                <div class="ctx-sep" role="separator"></div>
                <span class="section-label" role="none">Not in a set</span>
                <div v-for="layer in unsetLayers" :key="`u-${layer.id}`" class="skin-detail__unset">
                  <button type="button" class="ctx-item" role="menuitem" @click="addExisting(layer)">
                    <span class="ctx-icon" aria-hidden="true"></span>
                    <span class="ctx-label-text">{{ layer.name }}</span>
                  </button>
                  <button
                    type="button"
                    class="skin-detail__bin"
                    :aria-label="`Delete ${layer.name} for good`"
                    @click="deleteLayer(layer)"
                  >
                    <v-icon size="16" aria-hidden="true">mdi-delete-outline</v-icon>
                  </button>
                </div>
              </template>
            </div>
          </v-menu>
        </div>

        <p v-if="previewing" class="skin-detail__preview" role="status" data-testid="skin-detail-preview-label">
          Previewing {{ selectedSet.name }} · not applied
        </p>

        <AppButton
          variant="primary"
          size="sm"
          block
          icon-left="auto-fix"
          :disabled="!members.length"
          data-testid="skin-detail-apply"
          @click="apply"
        >
          Apply
        </AppButton>
      </template>

      <SkinDetailLayerEditor
        v-if="editor"
        :key="editor.key"
        :layer="editor.layer"
        :kind="editor.kind"
        :character-id="person.id"
        :picture-id="picture?.id ?? null"
        :picture-src="pictureSrc"
        :set-name="selectedSet?.name ?? ''"
        :other-sets="editor.layer ? otherSetsOf(editor.layer) : []"
        :limits="skin.limits.value"
        :strength="editor.strength"
        :saving="saving"
        @save="saveEditor"
        @copy="copyForSet(editor.layer)"
        @reshuffle="reshuffleEditor"
        @cancel="closeEditor"
      />
    </template>

    <SkinDetailSetDialog
      v-if="setDialog.open"
      :open="setDialog.open"
      :mode="setDialog.mode"
      :character-name="person?.name ?? ''"
      :set="setDialog.set"
      :copy="setDialog.copy"
      :sets="skin.sets.value"
      @close="closeSetDialog"
      @save="saveSetDialog"
      @delete="openDeleteFromEdit"
    />
    <SkinDetailDeleteSetDialog
      v-if="deleteDialog.open"
      :open="deleteDialog.open"
      :set="deleteDialog.set"
      :plan="deleteDialog.plan"
      @close="closeDeleteDialog"
      @confirm="confirmDeleteSet"
    />
  </div>
</template>

<script setup>
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import { VIcon, VMenu } from "vuetify/components";
import AppButton from "../widgets/AppButton.vue";
import AppSelect from "../widgets/AppSelect.vue";
import SkinDetailDeleteSetDialog from "./SkinDetailDeleteSetDialog.vue";
import SkinDetailLayerEditor from "./SkinDetailLayerEditor.vue";
import SkinDetailSetBand from "./SkinDetailSetBand.vue";
import SkinDetailSetDialog from "./SkinDetailSetDialog.vue";
import { useConfirm } from "../../composables/useConfirm.js";
import { pollSkinBuild, useSkinDetail } from "../../composables/useSkinDetail.js";
import { listPictureFaces, pictureMediaUrl } from "../../api/pictures.js";
import { getCharacterName } from "../../api/characters.js";
import {
  copySkinLayer,
  createSkinLayer,
  getSkinDetail,
  previewSkinDetail,
} from "../../api/skinDetail.js";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import {
  changedLayerIds,
  deletePlan,
  kindIcon,
  layerSummary,
  layersOfSet,
  otherSetsOf as otherSetsOfPure,
  peopleParam,
  strengthRange,
  strengthsOf,
} from "../../utils/skinDetail.js";
import { errorMessage } from "../../utils/apiError.js";
import { useNoticeStore } from "../../stores/useNoticeStore.js";

/**
 * @prop picture - the open picture `{id, format}`.
 * @emits run-plugin - the Lightbox's plugin request (`skin_detail`, compare).
 * @emits preview - `{url, label}` while a set is previewed, or null. The
 *   Lightbox draws it over the picture; the URL is an object URL from the api.
 */
const props = defineProps({
  picture: { type: Object, default: null },
});
const emit = defineEmits(["run-plugin", "preview"]);

const { confirm } = useConfirm();
const noticeStore = useNoticeStore();

const band = ref(null);
const people = ref([]);
const peopleLoading = ref(false);
const personId = ref(null);
const person = computed(() => people.value.find((p) => p.id === personId.value) ?? null);
const personOptions = computed(() => people.value.map((p) => ({ label: p.name, value: p.id })));

const skin = useSkinDetail(computed(() => personId.value));
const selectedSetId = ref(null);
const selectedSet = computed(() => skin.sets.value.find((s) => s.id === selectedSetId.value) ?? null);
const members = computed(() => layersOfSet(selectedSet.value, skin.layers.value));
const otherSetLayers = computed(() =>
  skin.layers.value.filter(
    (l) => l.set_ids.length && !l.set_ids.includes(selectedSetId.value),
  ),
);
const unsetLayers = computed(() => skin.layers.value.filter((l) => !l.set_ids.length));
const pictureSrc = computed(() =>
  props.picture?.id ? pictureMediaUrl(props.picture.id, props.picture.format || "jpg") : "",
);
const saving = ref(false);
const buildBusy = ref(false);
const buildState = ref(null);
const editor = ref(null);
const setDialog = ref({ open: false, mode: "new", set: null, copy: false });
const deleteDialog = ref({ open: false, set: null, plan: { surviving: [], onlyHere: [] } });

/** Strength drafts for the selected set, changed for this run only. */
const drafts = ref({});
const changed = computed(
  () => !!selectedSet.value && changedLayerIds(strengthsOf(selectedSet.value), drafts.value).length > 0,
);
const previewing = ref(false);

function rangeOf(kind) {
  return strengthRange(skin.limits.value, kind) ?? { min: 0, max: 1, default: 1 };
}
function fmt(v) {
  return v == null ? "" : Number(v).toFixed(2);
}
function otherSetsOf(layer) {
  return otherSetsOfPure(layer, selectedSetId.value, skin.sets.value);
}
function setDraft(layerId, value) {
  drafts.value = { ...drafts.value, [layerId]: value };
}

// ---- people on the picture ------------------------------------------------

// Only the newest reading of the picture's people may set them or end the loading state.
let peopleSeq = 0;

async function loadPeople() {
  const seq = (peopleSeq += 1);
  const id = props.picture?.id;
  people.value = [];
  personId.value = null;
  if (!id) {
    peopleLoading.value = false;
    return;
  }
  peopleLoading.value = true;
  try {
    const faces = await listPictureFaces(id);
    const list = Array.isArray(faces) ? faces : (faces?.faces ?? []);
    const ids = [...new Set(list.map((f) => f.character_id).filter((c) => c != null))];
    const named = await Promise.all(
      ids.map(async (cid) => {
        try {
          const data = await getCharacterName(cid);
          return { id: cid, name: data?.name || `Person ${cid}` };
        } catch (e) {
          console.error(`Couldn't read the name of person ${cid}`, e);
          return { id: cid, name: `Person ${cid}` };
        }
      }),
    );
    if (seq !== peopleSeq) return;
    people.value = named;
    personId.value = named[0]?.id ?? null;
  } catch (e) {
    if (seq !== peopleSeq) return;
    console.error("Couldn't list the faces of this picture", e);
    people.value = [];
  } finally {
    if (seq === peopleSeq) peopleLoading.value = false;
  }
}

watch(() => props.picture?.id, () => loadPeople(), { immediate: true });

// The selected set follows the person's sets: the first one when the chosen
// set is gone (deleted, or another person's).
watch(
  () => skin.sets.value,
  (sets) => {
    if (!sets.some((s) => s.id === selectedSetId.value)) {
      selectedSetId.value = sets[0]?.id ?? null;
    }
  },
  { deep: true },
);

watch(personId, () => {
  selectedSetId.value = null;
  drafts.value = {};
  editor.value = null;
});

watch(selectedSetId, () => {
  drafts.value = {};
});

// ---- set choice ------------------------------------------------------------

function chooseSet(set) {
  selectedSetId.value = set.id;
}

// ---- preview and apply -----------------------------------------------------

/** The people map for a preview or an apply: every person with a set on this
 * picture. The one in view uses her drafts; the others use their first set at
 * its saved strengths. */
async function buildPeople() {
  const picks = [];
  if (person.value && selectedSet.value) {
    picks.push({
      characterId: person.value.id,
      set: { ...selectedSet.value, layers: membersWithDrafts() },
    });
  }
  for (const p of people.value) {
    if (p.id === person.value?.id) continue;
    const data = await getSkinDetail(p.id);
    const first = data.sets?.[0];
    if (first) picks.push({ characterId: p.id, set: first });
  }
  return peopleParam(picks);
}

function membersWithDrafts() {
  return (selectedSet.value?.layers ?? []).map((ref) => ({
    layer_id: ref.layer_id,
    strength: drafts.value[ref.layer_id] ?? ref.strength,
  }));
}

let previewUrl = null;
let previewSeq = 0;
let previewTimer = null;

function clearPreview() {
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  previewing.value = false;
  emit("preview", null);
}

async function refreshPreview() {
  const seq = (previewSeq += 1);
  if (!props.picture?.id || !selectedSet.value || !members.value.length) {
    clearPreview();
    return;
  }
  try {
    const people = await buildPeople();
    const answer = await previewSkinDetail(props.picture.id, people);
    if (seq !== previewSeq) return;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = URL.createObjectURL(answer.blob);
    previewing.value = true;
    emit("preview", { url: previewUrl, label: selectedSet.value.name });
  } catch (e) {
    if (seq !== previewSeq) return;
    console.error("Couldn't preview the skin detail set", e);
    noticeStore.error(`Couldn't preview ${selectedSet.value?.name ?? "the set"}. ${errorMessage(e, "Please try again.")}`, {
      key: "skin-detail-preview",
    });
    clearPreview();
  }
}

watch(
  () => [props.picture?.id, personId.value, selectedSetId.value, JSON.stringify(drafts.value), skin.layers.value],
  () => {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(refreshPreview, 250);
  },
  { deep: true },
);

async function apply() {
  if (!props.picture?.id || !members.value.length) return;
  let people;
  try {
    people = await buildPeople();
  } catch (e) {
    console.error("Couldn't read the skin detail sets to apply", e);
    noticeStore.error(`Couldn't apply ${selectedSet.value?.name ?? "the set"}. ${errorMessage(e, "Please try again.")}`, {
      key: "skin-detail-apply",
    });
    return;
  }
  emit("run-plugin", {
    pluginName: "skin_detail",
    pictureIds: [props.picture.id],
    parameters: { people: JSON.stringify(people) },
    stack: true,
    compare: true,
  });
}

onUnmounted(() => {
  clearTimeout(previewTimer);
  // A preview still in flight must not land (and leak its object URL) after this.
  previewSeq += 1;
  clearPreview();
});

// ---- strengths -------------------------------------------------------------

async function saveDraftsToSet() {
  const set = selectedSet.value;
  if (!set) return;
  const ok = await runSave(() =>
    skin.saveSet(set.id, {
      layers: members.value.map((l) => ({
        layer_id: l.id,
        strength: drafts.value[l.id] ?? l.strength,
      })),
    }),
  );
  if (ok) drafts.value = {};
}

/** Saves a membership change, keeping the user's message on failure. */
async function runSave(run) {
  saving.value = true;
  try {
    await run();
    return true;
  } catch (e) {
    console.error("Couldn't save the skin detail change", e);
    noticeStore.error(errorMessage(e, "Couldn't save that. Please try again."), { key: "skin-detail-save" });
    return false;
  } finally {
    saving.value = false;
  }
}

function membershipWith(layerId, strength) {
  const rest = members.value.filter((l) => l.id !== layerId);
  return [
    ...rest.map((l) => ({ layer_id: l.id, strength: drafts.value[l.id] ?? l.strength })),
    { layer_id: layerId, strength },
  ];
}

// ---- layer editor ----------------------------------------------------------

function openEditor(layer) {
  editor.value = {
    key: `layer-${layer.id}-${Date.now()}`,
    layer,
    kind: layer.kind,
    strength: drafts.value[layer.id] ?? layer.strength,
  };
}

function startNewLayer(kind) {
  editor.value = {
    key: `new-${kind}-${Date.now()}`,
    layer: null,
    kind,
    strength: rangeOf(kind).default,
  };
}

function closeEditor() {
  editor.value = null;
  focusBand();
}

async function saveEditor({ body, strength }) {
  const current = editor.value;
  if (!current) return;
  const set = selectedSet.value;
  const ok = await runSave(async () => {
    let layer;
    if (current.layer) {
      layer = await skin.saveLayer(current.layer.id, body);
    } else {
      // Made in the set in one request, so a failure below never leaves it outside.
      layer = await skin.addLayer({ kind: current.kind, ...body, set_id: set.id });
    }
    try {
      await skin.saveSet(set.id, { layers: membershipWith(layer.id, strength) });
    } catch (e) {
      // The layer exists now: a retry must save it again, not make a second one.
      if (editor.value === current) editor.value = { ...current, layer };
      throw e;
    }
  });
  if (ok) {
    drafts.value = {};
    editor.value = null;
    focusBand();
  }
}

async function reshuffleEditor() {
  const layer = editor.value?.layer;
  if (!layer) return;
  await runSave(() => skin.saveLayer(layer.id, { reshuffle: true }));
}

async function copyForSet(layer) {
  const set = selectedSet.value;
  if (!layer || !set) return;
  let copy = null;
  const ok = await runSave(async () => {
    copy = await copySkinLayer(personId.value, layer.id, { replaceInSet: set.id });
    await skin.load();
  });
  if (ok && copy) {
    editor.value = {
      key: `layer-${copy.id}-${Date.now()}`,
      layer: copy,
      kind: copy.kind,
      strength: strengthsOf(selectedSet.value)[copy.id] ?? rangeOf(copy.kind).default,
    };
  }
}

// ---- membership ------------------------------------------------------------

function removeFromSet(layer) {
  const set = selectedSet.value;
  runSave(() =>
    skin.saveSet(set.id, {
      layers: members.value
        .filter((l) => l.id !== layer.id)
        .map((l) => ({ layer_id: l.id, strength: drafts.value[l.id] ?? l.strength })),
    }),
  );
}

async function addExisting(layer) {
  const set = selectedSet.value;
  if (!set) return;
  const strength = rangeOf(layer.kind).default;
  await runSave(() => skin.saveSet(set.id, { layers: membershipWith(layer.id, strength) }));
}

async function startBlemishes() {
  const ok = await runSave(async () => {
    // The server puts it in the set at the kind's default strength.
    await skin.addLayer({ kind: "blemishes", set_id: selectedSet.value.id });
  });
  return ok;
}

/**
 * Freckles are built from this face: a 202 with a build id, polled until the
 * map is done or fails. The server adds the new layer to the set the build was
 * started from, so switching person or set while it runs changes nothing.
 */
async function startFreckles() {
  if (buildBusy.value || !props.picture?.id || !person.value) return;
  const set = selectedSet.value;
  buildBusy.value = true;
  buildState.value = { status: "running", message: "Mapping the freckles from this face…" };
  try {
    const answer = await createSkinLayer(personId.value, {
      kind: "freckles",
      picture_id: props.picture.id,
      set_id: set.id,
    });
    const buildId = answer?.build_id;
    if (buildId == null) throw new Error("The server did not start a freckle build.");
    const final = await pollSkinBuild(personId.value, buildId, {
      onProgress: (s) => {
        buildState.value = { status: "running", message: s.progress || "Mapping the freckles from this face…" };
      },
    });
    if (final.status === "done" && final.layer_id != null) {
      buildState.value = null;
    } else {
      buildState.value = {
        status: "failed",
        message: final.message || "The freckle map could not be built.",
      };
    }
  } catch (e) {
    console.error("Couldn't build the freckle map", e);
    buildState.value = { status: "failed", message: errorMessage(e, "The freckle map could not be built.") };
  } finally {
    buildBusy.value = false;
    await skin.load();
  }
}

// ---- set dialogs and delete ------------------------------------------------

/** Focus goes back to the set band when a dialog or the editor closes. */
function focusBand() {
  nextTick(() => band.value?.focusTrigger?.());
}

/** `copy` true: the new set starts as a copy of `set`. */
function openSetDialog(mode, set, copy = false) {
  setDialog.value = { open: true, mode, set, copy };
}

function closeSetDialog() {
  setDialog.value = { ...setDialog.value, open: false };
  focusBand();
}

async function saveSetDialog(body) {
  const { mode, set } = setDialog.value;
  let created = null;
  const ok = await runSave(async () => {
    if (mode === "new") {
      created = await skin.createSet(body);
    } else {
      await skin.saveSet(set.id, body);
    }
  });
  if (!ok) return;
  setDialog.value = { ...setDialog.value, open: false };
  if (created?.id) selectedSetId.value = created.id;
  focusBand();
}

function openDeleteFromEdit() {
  const set = setDialog.value.set;
  setDialog.value = { ...setDialog.value, open: false };
  openDelete(set);
}

function openDelete(set) {
  deleteDialog.value = {
    open: true,
    set,
    plan: deletePlan(set, skin.layers.value),
  };
}

function closeDeleteDialog() {
  deleteDialog.value = { ...deleteDialog.value, open: false };
  focusBand();
}

async function confirmDeleteSet({ deleteLayers }) {
  const set = deleteDialog.value.set;
  const ok = await runSave(() => skin.removeSet(set.id, { deleteLayers }));
  if (!ok) return;
  deleteDialog.value = { ...deleteDialog.value, open: false };
  if (selectedSetId.value === set.id) {
    selectedSetId.value = skin.sets.value[0]?.id ?? null;
  }
  focusBand();
}

function onSetAct(verb, set) {
  if (verb === "new") openSetDialog("new", null);
  else if (verb === "duplicate") openSetDialog("new", set, true);
  else if (verb === "edit") openSetDialog("edit", set);
  else if (verb === "delete") openDelete(set);
}

async function deleteLayer(layer) {
  const ok = await confirm({
    title: `Delete “${layer.name}”?`,
    message: "It leaves every set. Pictures already drawn with it keep it.",
    confirmLabel: "Delete layer",
    danger: true,
  });
  if (ok) await runSave(() => skin.removeLayer(layer.id));
}

// Keep the list's deep watcher from holding a stale editor.
watch(
  () => skin.layers.value,
  () => {
    if (editor.value?.layer && !skin.layers.value.some((l) => l.id === editor.value.layer.id)) {
      editor.value = null;
    }
  },
);

defineExpose({ apply, chooseSet, buildPeople, drafts });
</script>

<!-- Not scoped: the preview is drawn by the Lightbox, over its picture. -->
<style>
.skin-detail-preview {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  object-fit: contain;
}
</style>

<style scoped>
.skin-detail {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.skin-detail__note,
.skin-detail__preview {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: rgb(var(--v-theme-on-surface));
  opacity: var(--opacity-text-secondary);
}

.skin-detail__sr {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
}

/* The set's colour, worn quietly over its layers (a 3 % wash). */
.skin-detail__rows {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
  background: color-mix(in srgb, var(--set-colour, transparent) var(--set-row-wash), transparent);
}

.skin-detail__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2) var(--space-3);
  min-height: 56px;
  padding: var(--space-2) var(--space-3);
}

.skin-detail__glyph {
  flex-shrink: 0;
  opacity: var(--opacity-text-secondary);
}

.skin-detail__info {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.skin-detail__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
}

.skin-detail__summary,
.skin-detail__shared {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.skin-detail__shared {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
}

.skin-detail__strength {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  width: 100%;
  font-size: var(--text-xs);
}

.skin-detail__strength input {
  flex: 1;
}

.skin-detail__strength output {
  width: 2.5em;
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.skin-detail__more,
.skin-detail__bin {
  flex-shrink: 0;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
}

.skin-detail__changed {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: var(--text-xs);
}

.skin-detail__toolbar {
  display: flex;
  gap: var(--space-2);
}

.skin-detail__action {
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-xs);
  text-decoration: underline;
  cursor: pointer;
}

.skin-detail__menu {
  min-width: 260px;
}

.skin-detail__unset {
  display: flex;
  align-items: center;
}

.skin-detail__unset .ctx-item {
  flex: 1;
}

.skin-detail__action:focus-visible,
.skin-detail__more:focus-visible,
.skin-detail__bin:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}
</style>
