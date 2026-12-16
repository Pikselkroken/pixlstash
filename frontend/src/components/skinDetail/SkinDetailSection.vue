<template>
  <!-- The Edit tab's Skin detail section (design D v2): a person, then one of
       their sets, then that set's layers with a visibility each. Preview and Apply
       use the chosen set for this picture only. -->
  <div ref="root" class="skin-detail" data-testid="skin-detail">
    <div class="section-label section-label--on-dark skin-detail__title">
      <span>Skin detail</span>
      <v-menu v-if="canAddLayer" location="bottom end" :offset="4">
        <template #activator="{ props: menuProps }">
          <button
            v-bind="menuProps"
            type="button"
            class="skin-detail__add"
            aria-haspopup="menu"
            data-testid="skin-detail-add-layer"
          >
            <v-icon size="14" aria-hidden="true">mdi-plus</v-icon>
            Add layer
          </button>
        </template>
        <div class="ctx-menu skin-detail__menu" role="menu" aria-label="Add layer" @keydown="onMenuKeydown">
          <span class="section-label" role="none">New layer in {{ selectedSet.name }}</span>
          <button type="button" class="ctx-item" role="menuitem" @click="startMoles">
            <span class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">Moles: circle them on this picture</span>
          </button>
          <button type="button" class="ctx-item" role="menuitem" @click="startFreckles">
            <span class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">Freckles: a new map</span>
          </button>
          <button type="button" class="ctx-item" role="menuitem" @click="startBlemishes">
            <span class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">Blemishes: a new placement</span>
          </button>
          <template v-if="otherSetLayers.length">
            <div class="ctx-sep" role="separator"></div>
            <span class="section-label" role="none">From other sets</span>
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
              <span class="ctx-meta">in {{ layer.set_ids.length }} {{ layer.set_ids.length === 1 ? "set" : "sets" }}</span>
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

    <p v-if="peopleLoading" class="skin-detail__note">Reading the people on this picture…</p>
    <template v-else-if="!people.length">
      <!-- Skin detail is kept per person, so a face nobody is named on cannot take it. -->
      <p class="skin-detail__note" data-testid="skin-detail-no-person">{{ noPersonText }}</p>
      <button
        v-if="faceCount != null && work?.id === picture?.id"
        type="button"
        class="skin-detail__action"
        data-testid="skin-detail-name-faces"
        @click="emit('name-faces')"
      >
        {{ faceCount ? "Name the person…" : "Add a face…" }}
      </button>
    </template>

    <template v-else-if="person">
      <!-- A native select answers in text; person ids are numbers. -->
      <AppSelect
        v-if="people.length > 1"
        :model-value="personId"
        label="Person"
        hide-label
        :options="personOptions"
        data-testid="skin-detail-person"
        @update:model-value="(value) => (personId = Number(value))"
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
          {{ person.name }} has no skin detail sets. Any layers already made are kept and can go into a new one.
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
        <ul class="skin-detail__rows" aria-label="Layers in this set" :aria-busy="previewBusy ? 'true' : 'false'">
          <li
            v-for="layer in members"
            :key="layer.id"
            class="skin-detail__row"
            data-testid="skin-detail-layer"
          >
            <div class="skin-detail__head">
              <v-icon size="18" class="skin-detail__glyph" aria-hidden="true">{{
                kindIcon(layer.kind)
              }}</v-icon>
              <span class="skin-detail__label">
                <span class="skin-detail__name">{{ layer.name }}</span>
                <!-- Takes back the last saved visibility change of this layer. -->
                <button
                  v-if="undoable[layer.id]"
                  type="button"
                  class="skin-detail__edit"
                  :aria-label="`Undo ${layer.name} visibility, back to ${fmt(undoable[layer.id].before)}`"
                  :data-testid="`skin-detail-undo-${layer.id}`"
                  @click="undoStrength(undoable[layer.id])"
                >
                  <v-icon size="16" aria-hidden="true">mdi-undo-variant</v-icon>
                  Undo
                  <Tooltip :text="`Back to ${fmt(undoable[layer.id].before)}`" activator="parent" :describe="false" />
                </button>
              </span>
              <span v-if="otherSetsOf(layer).length" class="skin-detail__shared">
                <v-icon size="14" aria-hidden="true">mdi-link-variant</v-icon>
                also in {{ otherSetsOf(layer).length }} {{ otherSetsOf(layer).length === 1 ? "set" : "sets" }}
              </span>
              <button
                type="button"
                class="skin-detail__edit"
                :aria-expanded="editor?.layer.id === layer.id ? 'true' : 'false'"
                :aria-label="`Edit ${layer.name}`"
                :data-testid="`skin-detail-edit-${layer.id}`"
                @click="toggleEditor(layer)"
              >
                <v-icon size="16" aria-hidden="true">mdi-pencil-outline</v-icon>
                Edit
              </button>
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
            </div>
            <!-- The whole layer's slider: how much of it shows (for moles, their darkness). The eye
                 switches the layer off for this run's preview and Apply, keeping its strength. -->
            <div class="skin-detail__strength">
              <button
                type="button"
                class="skin-detail__eye"
                :aria-pressed="isHidden(layer) ? 'true' : 'false'"
                :aria-label="`Hide ${layer.name}`"
                :data-testid="`skin-detail-eye-${layer.id}`"
                @click="toggleHidden(layer.id)"
              >
                <v-icon size="16" aria-hidden="true">{{
                  isHidden(layer) ? "mdi-eye-off-outline" : "mdi-eye-outline"
                }}</v-icon>
                <Tooltip
                  :text="isHidden(layer) ? 'Show this layer' : 'Hide this layer'"
                  activator="parent"
                  :describe="false"
                />
              </button>
              <label class="skin-detail__slider">
                <Tooltip text="Visibility of the whole layer" activator="parent" :describe="false" />
                <span class="skin-detail__sr">Visibility of {{ layer.name }}</span>
                <input
                  type="range"
                  :min="rangeOf(layer.kind).min"
                  :max="rangeOf(layer.kind).max"
                  step="0.01"
                  :value="drafts[layer.id] ?? layer.strength"
                  :aria-valuetext="fmt(drafts[layer.id] ?? layer.strength)"
                  :disabled="isHidden(layer)"
                  :data-testid="`skin-detail-strength-${layer.id}`"
                  @input="setDraft(layer.id, Number($event.target.value))"
                  @change="commitStrength(layer, Number($event.target.value))"
                />
                <output>{{ fmt(drafts[layer.id] ?? layer.strength) }}</output>
              </label>
            </div>
            <SkinDetailLayerEditor
              v-if="editor?.layer.id === layer.id"
              :key="editor.key"
              :layer="editor.layer"
              :kind="editor.layer.kind"
              :character-id="person.id"
              :picture-id="work?.id ?? null"
              :picture-src="pictureSrc"
              :set-name="selectedSet.name"
              :other-sets="otherSetsOf(editor.layer)"
              :limits="skin.limits.value"
              :saving="saving"
              @draft="onEditorDraft"
              @save="saveEditor"
              @copy="copyForSet(editor.layer)"
              @reshuffle="reshuffleEditor"
              @cancel="closeEditor"
            />
          </li>
        </ul>
        <p v-if="!members.length" class="skin-detail__note">
          {{ selectedSet.name }} has no layers yet. Use Add layer at the top to add one.
        </p>

        <p v-if="previewing" class="skin-detail__preview" role="status" data-testid="skin-detail-preview-label">
          Previewing {{ selectedSet.name }} · not applied
        </p>

        <!-- Layers this picture already has: Apply leaves them out unless the user asks again. -->
        <template v-if="alreadyOn.length">
          <p class="skin-detail__note" data-testid="skin-detail-already-on">
            {{ alreadyOnText }}
          </p>
          <label class="skin-detail__check">
            <input v-model="reapply" type="checkbox" data-testid="skin-detail-reapply" />
            Draw {{ alreadyOn.length === 1 ? "it" : "them" }} again
          </label>
        </template>

        <AppButton
          variant="primary"
          size="sm"
          block
          icon-left="auto-fix"
          :disabled="!members.length || (!toDraw.length && people.length < 2)"
          data-testid="skin-detail-apply"
          @click="apply"
        >
          Apply
        </AppButton>
      </template>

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
import Tooltip from "../widgets/Tooltip.vue";
import SkinDetailDeleteSetDialog from "./SkinDetailDeleteSetDialog.vue";
import SkinDetailLayerEditor from "./SkinDetailLayerEditor.vue";
import SkinDetailSetBand from "./SkinDetailSetBand.vue";
import SkinDetailSetDialog from "./SkinDetailSetDialog.vue";
import { useConfirm } from "../../composables/useConfirm.js";
import { useSkinDetail } from "../../composables/useSkinDetail.js";
import { listPictureFaces, pictureMediaUrl } from "../../api/pictures.js";
import { getCharacterName } from "../../api/characters.js";
import {
  copySkinLayer,
  getSkinDetail,
  getSkinDetailOriginal,
  previewSkinDetail,
} from "../../api/skinDetail.js";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import {
  deletePlan,
  kindIcon,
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
 * @prop facesKey - the Lightbox's faces on the picture, as `faceId:personId`
 *   joined by commas. A face drawn, named or unnamed there reads the people again.
 * @emits run-plugin - the Lightbox's plugin request (`skin_detail`, compare).
 * @emits preview - `{url, label}` while a set is previewed, or null. The
 *   Lightbox draws it over the picture; the URL is an object URL from the api.
 * @emits preview-busy - true while a preview is being drawn, false once it
 *   lands, fails or is no longer wanted. The Lightbox shows it over the picture.
 * @emits name-faces - the person asked to name a face, or add one. The
 *   Lightbox opens its faces panel.
 */
const props = defineProps({
  picture: { type: Object, default: null },
  facesKey: { type: String, default: "" },
});
const emit = defineEmits(["run-plugin", "preview", "preview-busy", "name-faces"]);

const { confirm } = useConfirm();
const noticeStore = useNoticeStore();

const band = ref(null);
const people = ref([]);
const peopleLoading = ref(false);
/** Faces found on the picture drawn on, named or not; null when they could not be read. */
const faceCount = ref(null);
const noPersonText = computed(() => {
  if (faceCount.value == null) return "Couldn't read the faces on this picture.";
  if (!faceCount.value) return "No face was found on this picture. Skin detail needs a face that belongs to a person.";
  // A skin-detail result is drawn on its original, whose faces the Lightbox does not show here.
  if (work.value?.id !== props.picture?.id) return "Skin detail belongs to a person. Name the person on a face of the original picture to add it.";
  return `Skin detail belongs to a person. Name the person on ${faceCount.value === 1 ? "this face" : "a face"} to add it.`;
});
const personId = ref(null);
const person = computed(() => people.value.find((p) => p.id === personId.value) ?? null);
const personOptions = computed(() => people.value.map((p) => ({ label: p.name, value: p.id })));

const skin = useSkinDetail(computed(() => personId.value));
const selectedSetId = ref(null);
const selectedSet = computed(() => skin.sets.value.find((s) => s.id === selectedSetId.value) ?? null);
const members = computed(() => layersOfSet(selectedSet.value, skin.layers.value));
// Add layer sits in the section's heading, so it shows only where the layer rows do.
const canAddLayer = computed(() => !peopleLoading.value && !!person.value && !skin.loadError.value && !!selectedSet.value);
const otherSetLayers = computed(() =>
  skin.layers.value.filter(
    (l) => l.set_ids.length && !l.set_ids.includes(selectedSetId.value),
  ),
);
const unsetLayers = computed(() => skin.layers.value.filter((l) => !l.set_ids.length));
/** The picture the section draws on: the original when the open picture is a skin-detail result, so a change
 * is drawn on the original and not over the old marks. Null until it is known. */
const work = ref(null);
const pictureSrc = computed(() =>
  work.value?.id ? pictureMediaUrl(work.value.id, work.value.format || "jpg") : "",
);
const saving = ref(false);
const root = ref(null);
/** The layer open for editing: {key, layer, fresh}. `fresh` is a layer just added, which Cancel takes back. */
const editor = ref(null);
/** The open layer's unsaved settings, drawn by the preview: {layerId, settings}. */
const layerDraft = ref(null);
const setDialog = ref({ open: false, mode: "new", set: null, copy: false });
const deleteDialog = ref({ open: false, set: null, plan: { surviving: [], onlyHere: [] } });

/** Strengths the slider shows ahead of the set: while it is dragged, and until its save lands. */
const drafts = ref({});
/** The last saved strength change per layer of the selected set, for its row's Undo: layerId -> save. */
const undoable = ref({});
const previewing = ref(false);
/** A preview is asked for and has not landed yet. */
const previewBusy = ref(false);
/** Layers switched off for this run with the eye: left out of the preview and Apply, strengths kept. */
const hidden = ref([]);
/** The layer ids already on this picture, as the last preview reported them. */
const applied = ref([]);
/** The user asked to draw the layers already on the picture again. */
const reapply = ref(false);
const alreadyOn = computed(() => members.value.filter((l) => applied.value.includes(l.id)));
const alreadyOnText = computed(() => {
  const names = alreadyOn.value.map((l) => l.name);
  const list = names.length > 1 ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}` : names[0];
  if (reapply.value) return `${list} ${names.length > 1 ? "are" : "is"} already on this picture. Apply draws ${names.length > 1 ? "them" : "it"} again.`;
  return `${list} ${names.length > 1 ? "are" : "is"} already on this picture, so Apply leaves ${names.length > 1 ? "them" : "it"} out.`;
});
/** The layers Apply would draw for the person in view. With nothing left, Apply is off unless
 * another person on the picture may still be drawn. */
const toDraw = computed(() =>
  members.value.filter((l) => !isHidden(l) && (reapply.value || !applied.value.includes(l.id))),
);
// Drawing again is asked for one picture, person and set at a time.
watch(
  () => [props.picture?.id, personId.value, selectedSetId.value],
  () => {
    reapply.value = false;
    applied.value = [];
  },
);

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
function isHidden(layer) {
  return hidden.value.includes(layer.id);
}
function toggleHidden(layerId) {
  hidden.value = hidden.value.includes(layerId)
    ? hidden.value.filter((id) => id !== layerId)
    : [...hidden.value, layerId];
}

// ---- people on the picture ------------------------------------------------

// Only the newest reading of the picture's people may set them or end the loading state.
let peopleSeq = 0;
/** A face changed in the Lightbox while the people were being read: read them again once that lands. */
let rereadAfterLoad = false;

/** A face change may read the same picture's people again: once they were read
 * for the picture on screen (not a result's original), or the last read failed. */
function mayReread() {
  return faceCount.value == null || work.value?.id === props.picture?.id;
}

/** `again` reads the same picture's people once more: what is on screen stays
 * until the answer lands, and the person in view stays chosen if still there. */
async function loadPeople(again = false) {
  const seq = (peopleSeq += 1);
  const shown = props.picture;
  if (!again) {
    people.value = [];
    personId.value = null;
    work.value = null;
    faceCount.value = null;
    rereadAfterLoad = false;
  }
  if (!shown?.id) {
    peopleLoading.value = false;
    return;
  }
  if (!again) peopleLoading.value = true;
  try {
    const origin = await getSkinDetailOriginal(shown.id);
    const target = origin?.original_id ? { id: origin.original_id, format: origin.format } : shown;
    const faces = await listPictureFaces(target.id);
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
    work.value = target;
    faceCount.value = list.length;
    people.value = named;
    personId.value = named.some((p) => p.id === personId.value) ? personId.value : (named[0]?.id ?? null);
  } catch (e) {
    if (seq !== peopleSeq) return;
    console.error("Couldn't list the faces of this picture", e);
    people.value = [];
    faceCount.value = null;
  } finally {
    if (seq === peopleSeq) peopleLoading.value = false;
  }
  if (seq === peopleSeq && rereadAfterLoad && mayReread()) {
    rereadAfterLoad = false;
    loadPeople(true);
  }
}

watch(() => props.picture?.id, () => loadPeople(), { immediate: true });

// A face drawn, named, unnamed or deleted in the Lightbox reads the people
// again; a change during the first read waits for it to land. The faces of a
// picture just stepped to share no face id with the last picture's, so their
// arrival reads nothing. A skin-detail result reads its original's faces,
// which the Lightbox does not show, so its faces read nothing either.
watch(
  () => props.facesKey,
  (key, old) => {
    const ids = (k) => (k ? k.split(",").map((entry) => entry.split(":")[0]) : []);
    const before = ids(old);
    const now = ids(key);
    if (before.length && now.length && !before.some((id) => now.includes(id))) return;
    if (peopleLoading.value) {
      rereadAfterLoad = true;
      return;
    }
    if (mayReread()) loadPeople(true);
  },
);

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
  flushStrengths();
  undoable.value = {};
  selectedSetId.value = null;
  drafts.value = {};
  hidden.value = [];
  editor.value = null;
  layerDraft.value = null;
});

watch(selectedSetId, () => {
  flushStrengths();
  undoable.value = {};
  drafts.value = {};
  hidden.value = [];
  editor.value = null;
  layerDraft.value = null;
});

// ---- set choice ------------------------------------------------------------

function chooseSet(set) {
  selectedSetId.value = set.id;
}

// ---- preview and apply -----------------------------------------------------

/** The people map for a preview or an apply: every person with a set on this
 * picture. The one in view uses its drafts; the others use their first set at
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
  const out = peopleParam(picks);
  // Only layers still in the set: the server refuses a layer that is not.
  const off = members.value.filter((l) => isHidden(l)).map((l) => String(l.id));
  const mine = out[String(person.value?.id)];
  if (mine && off.length) mine.hidden = off;
  if (mine && reapply.value) mine.reapply = true;
  return out;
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
  previewBusy.value = false;
  emit("preview", null);
}

async function refreshPreview() {
  const seq = (previewSeq += 1);
  if (!work.value?.id || !selectedSet.value || !members.value.length) {
    clearPreview();
    return;
  }
  // Read now: the answer is labelled with what was asked, not with what is chosen when it lands.
  const pictureId = work.value.id;
  const label = selectedSet.value.name;
  const draft = layerDraft.value;
  try {
    const people = await buildPeople();
    // The open layer's sliders are drawn before they are saved.
    const mine = people[String(person.value?.id)];
    if (draft && mine) mine.layers = { [String(draft.layerId)]: draft.settings };
    const answer = await previewSkinDetail(pictureId, people);
    if (seq !== previewSeq) return;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = URL.createObjectURL(answer.blob);
    applied.value = answer.applied ?? [];
    previewing.value = true;
    emit("preview", { url: previewUrl, label });
  } catch (e) {
    if (seq !== previewSeq) return;
    console.error("Couldn't preview the skin detail set", e);
    noticeStore.error(`Couldn't preview ${selectedSet.value?.name ?? "the set"}. ${errorMessage(e, "Please try again.")}`, {
      key: "skin-detail-preview",
    });
    clearPreview();
  } finally {
    if (seq === previewSeq) previewBusy.value = false;
  }
}

watch(previewBusy, (busy) => emit("preview-busy", busy));

watch(
  () => [
    props.picture?.id,
    personId.value,
    selectedSetId.value,
    JSON.stringify(drafts.value),
    JSON.stringify(layerDraft.value),
    JSON.stringify(hidden.value),
    reapply.value,
    skin.layers.value,
  ],
  () => {
    clearTimeout(previewTimer);
    // An answer still out was asked for what is no longer chosen: it must not land.
    previewSeq += 1;
    previewBusy.value = true;
    previewTimer = setTimeout(refreshPreview, 120);
  },
  { deep: true },
);

async function apply() {
  if (!work.value?.id || !members.value.length) return;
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
    // Drawn on the original; the result opens beside the picture on screen, which it replaces when that was a
    // result too.
    pictureIds: [work.value.id],
    shownId: props.picture.id,
    parameters: { people: JSON.stringify(people) },
    stack: true,
    compare: true,
  });
}

onUnmounted(() => {
  flushStrengths();
  clearTimeout(previewTimer);
  // A preview still in flight must not land (and leak its object URL) after this.
  previewSeq += 1;
  clearPreview();
  emit("preview-busy", false);
});

// ---- strengths -------------------------------------------------------------

// A strength is saved when the slider is let go. Keyboard steps each fire a change, so a burst on one
// layer is saved once, STRENGTH_SAVE_MS after the last step, and its row's Undo goes back to before the burst.
const STRENGTH_SAVE_MS = 500;
/** Strengths let go of and not saved yet: layerId -> {setId, layerId, name, value, before, timer}. */
const pendingStrengths = new Map();
/** Saves queued or in flight and not landed yet: layerId -> the save. A drag made meanwhile starts from its value. */
const queuedStrengths = new Map();
// Every save runs after the one before it lands. A membership save sends the whole set, read when it
// runs, so two saves in flight cannot each put back the strength the other changed.
let saveChain = Promise.resolve();

function queueSave(job) {
  const next = saveChain.then(job);
  saveChain = next.catch((e) => console.error("A skin detail save failed unexpectedly", e));
  return next;
}

function commitStrength(layer, value) {
  const set = selectedSet.value;
  if (!set) return;
  const queued = queuedStrengths.get(layer.id);
  const pending = pendingStrengths.get(layer.id) ?? {
    setId: set.id,
    layerId: layer.id,
    name: layer.name,
    before: queued?.setId === set.id ? queued.value : layer.strength,
  };
  clearTimeout(pending.timer);
  pending.value = value;
  pending.timer = setTimeout(() => saveStrength(pending), STRENGTH_SAVE_MS);
  pendingStrengths.set(layer.id, pending);
}

/** Saves every strength still waiting, now: before the set or person changes, or the section goes. */
function flushStrengths() {
  for (const pending of [...pendingStrengths.values()]) saveStrength(pending);
}

/** The slider shows the set's strength again, unless it has been moved since. */
function dropDraft(setId, layerId) {
  if (selectedSetId.value !== setId || pendingStrengths.has(layerId)) return;
  const { [layerId]: _saved, ...rest } = drafts.value;
  drafts.value = rest;
}

/** Saves one layer's strength in its set and offers Undo; answers whether it was saved. `before` null
 * is the Undo itself, which also replaces a change to that layer still waiting to be saved. */
function saveStrength({ setId, layerId, name, value, before }) {
  clearTimeout(pendingStrengths.get(layerId)?.timer);
  pendingStrengths.delete(layerId);
  const queued = { setId, value };
  queuedStrengths.set(layerId, queued);
  return queueSave(async () => {
    try {
      return await writeStrength({ setId, layerId, name, value, before });
    } finally {
      if (queuedStrengths.get(layerId) === queued) queuedStrengths.delete(layerId);
    }
  });
}

/** The save itself, run in its turn on the queue. */
async function writeStrength({ setId, layerId, name, value, before }) {
  const set = skin.sets.value.find((s) => s.id === setId);
  if (!set?.layers.some((m) => m.layer_id === layerId)) {
    console.warn(
      `Skin detail: not saving ${name} (layer ${layerId}) at ${value}: it is no longer in set ${setId}.`,
    );
    dropDraft(setId, layerId);
    return false;
  }
  const ok = await attemptSave(() =>
    skin.saveSet(setId, {
      layers: set.layers.map((m) => ({
        layer_id: m.layer_id,
        strength: m.layer_id === layerId ? value : m.strength,
      })),
    }),
  );
  // Saved, or not and the error says so: either way the slider shows what the set holds.
  dropDraft(setId, layerId);
  if (!ok || before == null || before === value) return ok;
  // The row's Undo is the only one: no notice for a save that worked.
  if (selectedSetId.value === setId) {
    undoable.value = { ...undoable.value, [layerId]: { setId, layerId, name, value, before } };
  }
  return true;
}

/** Puts a layer back to its strength before `saved`, from the Undo on its row. */
async function undoStrength(saved) {
  const ok = await saveStrength({ ...saved, value: saved.before, before: null });
  // A failed Undo keeps its button to try again (the error notice says why), and a newer save's Undo stays.
  if (!ok || undoable.value[saved.layerId] !== saved) return;
  const { [saved.layerId]: _done, ...rest } = undoable.value;
  undoable.value = rest;
  // The row's Undo button goes with it: the layer's slider takes the focus.
  nextTick(() => root.value?.querySelector(`[data-testid="skin-detail-strength-${saved.layerId}"]`)?.focus());
}

/** Saves a change after any save still out, keeping the user's message on failure. */
function runSave(run) {
  return queueSave(() => attemptSave(run));
}

async function attemptSave(run) {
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

/** The set's saved membership with `change(layer)` as each strength; order kept. Unsaved drafts stay drafts. */
function savedMembership(change = (l) => l.strength) {
  return members.value.map((l) => ({ layer_id: l.id, strength: change(l) }));
}

// ---- layer editor ----------------------------------------------------------

function openEditor(layer, fresh = false) {
  editor.value = { key: `layer-${layer.id}-${Date.now()}`, layer, fresh };
  layerDraft.value = null;
}

/** Edit again folds the sliders away without saving. It never takes a just-added layer back: only Cancel does. */
function toggleEditor(layer) {
  if (editor.value?.layer.id !== layer.id) {
    openEditor(layer);
    return;
  }
  editor.value = null;
  layerDraft.value = null;
}

function onEditorDraft(settings) {
  const layer = editor.value?.layer;
  if (layer) layerDraft.value = { layerId: layer.id, settings };
}

function focusEdit(layerId) {
  nextTick(() => {
    const button = root.value?.querySelector(`[data-testid="skin-detail-edit-${layerId}"]`);
    if (button) button.focus();
    else focusBand();
  });
}

/** Cancel: a layer just added goes again, so Add then Cancel leaves the set as it was. */
async function closeEditor() {
  const current = editor.value;
  editor.value = null;
  layerDraft.value = null;
  if (!current) return;
  if (current.fresh) {
    await runSave(() => skin.removeLayer(current.layer.id));
    focusBand();
  } else {
    focusEdit(current.layer.id);
  }
}

/** Saves the layer's settings, and its visibility in this set where the slider moved it. Other rows keep
 * their drafts and their place. */
async function saveEditor({ body }) {
  const current = editor.value;
  const set = selectedSet.value;
  if (!current || !set || saving.value) return;
  const id = current.layer.id;
  const strength = drafts.value[id];
  const ok = await runSave(async () => {
    await skin.saveLayer(id, body);
    if (strength != null && strength !== strengthsOf(set)[id]) {
      await skin.saveSet(set.id, {
        layers: savedMembership((l) => (l.id === id ? strength : l.strength)),
      });
    }
  });
  if (ok) {
    const { [id]: _saved, ...rest } = drafts.value;
    drafts.value = rest;
    editor.value = null;
    layerDraft.value = null;
    focusEdit(id);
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
  if (ok && copy) openEditor(copy);
}

// ---- membership ------------------------------------------------------------

async function removeFromSet(layer) {
  const set = selectedSet.value;
  if (!set || saving.value) return;
  if (editor.value?.layer.id === layer.id) {
    editor.value = null;
    layerDraft.value = null;
  }
  const ok = await runSave(() =>
    skin.saveSet(set.id, {
      layers: savedMembership().filter((m) => m.layer_id !== layer.id),
    }),
  );
  if (ok) focusBand();
}

async function addExisting(layer) {
  const set = selectedSet.value;
  if (!set || saving.value) return;
  const ok = await runSave(() =>
    skin.saveSet(set.id, {
      layers: [...savedMembership(), { layer_id: layer.id, strength: rangeOf(layer.kind).default }],
    }),
  );
  if (ok) focusEdit(layer.id);
}

/** Adds a layer to the set (the server files it there at the kind's default strength) and opens its
 * sliders at once. */
async function addAndEdit(body) {
  const set = selectedSet.value;
  if (!set || saving.value) return;
  let layer = null;
  const ok = await runSave(async () => {
    layer = await skin.addLayer({ ...body, set_id: set.id });
  });
  if (ok && layer?.id != null) openEditor(layer, true);
}

const startMoles = () => addAndEdit({ kind: "moles", moles: [] });
// The server makes a freckle map from stored numbers in about a second.
const startFreckles = () => addAndEdit({ kind: "freckles" });
const startBlemishes = () => addAndEdit({ kind: "blemishes" });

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
  if (saving.value) return;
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
  if (saving.value || !deleteDialog.value.open) return;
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
  if (ok && (await runSave(() => skin.removeLayer(layer.id)))) focusBand();
}

// Keep the list's deep watcher from holding a stale editor.
watch(
  () => skin.layers.value,
  () => {
    if (editor.value?.layer && !skin.layers.value.some((l) => l.id === editor.value.layer.id)) {
      editor.value = null;
      layerDraft.value = null;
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

/* Over the picture, not zoomed with it, while a preview is being drawn. */
.skin-detail-busy {
  position: absolute;
  top: var(--space-4);
  left: 50%;
  transform: translateX(-50%);
  z-index: var(--z-floating);
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
  padding: 0 var(--space-4);
  border-radius: var(--radius-pill);
  background-color: rgb(var(--v-theme-dark-surface));
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-sm);
  pointer-events: none;
}

/* A status readout keeps spinning when motion is reduced (design manual §11). */
@media (prefers-reduced-motion: reduce) {
  .skin-detail-busy .mdi-spin::before {
    animation-duration: 2s !important;
    animation-iteration-count: infinite !important;
  }
}
</style>

<style scoped>
.skin-detail {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  /* Section spacing from the Quick changes above it. */
  margin-top: var(--space-6);
}

.skin-detail__note,
.skin-detail__preview {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: rgb(var(--v-theme-on-surface));
  opacity: var(--opacity-text-secondary);
}

.skin-detail__check {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-on-surface));
}

.skin-detail__check input {
  width: 16px;
  height: 16px;
  margin: 0;
  accent-color: rgb(var(--v-theme-primary));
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

/* A layer: its head (what it is, Edit, more), its visibility, and its own sliders when open. */
.skin-detail__row {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
}

.skin-detail__head {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
}

.skin-detail__glyph {
  flex-shrink: 0;
  opacity: var(--opacity-text-secondary);
}

/* The name, then the row's Undo right after it; the rest of the line sits at the end. */
.skin-detail__label {
  display: flex;
  flex: 1;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}

.skin-detail__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
}

.skin-detail__shared {
  flex-shrink: 0;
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

.skin-detail__slider {
  display: flex;
  flex: 1;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}
.skin-detail__strength input {
  flex: 1;
}
.skin-detail__eye {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  padding: var(--space-1);
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
}
.skin-detail__eye:hover {
  background: var(--hover-wash);
}
.skin-detail__eye:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}

.skin-detail__strength output {
  width: 2.5em;
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.skin-detail__edit {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-1) var(--space-2);
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-xs);
  cursor: pointer;
}

.skin-detail__edit:hover,
.skin-detail__edit[aria-expanded="true"] {
  background: var(--hover-wash);
}

.skin-detail__more,
.skin-detail__bin {
  flex-shrink: 0;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
}

/* The heading row: the label, then Add layer at its end. */
.skin-detail__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
}

/* The Edit tab's heading action (LightboxEditPanel's `.edit-sec-act`). */
.skin-detail__add {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: var(--space-1) var(--space-2);
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgba(var(--v-theme-on-dark-surface), 0.75);
  font: inherit;
  font-size: var(--text-xs);
  font-weight: var(--weight-medium);
  letter-spacing: normal;
  text-transform: none;
  white-space: nowrap;
  cursor: pointer;
}

.skin-detail__add:hover,
.skin-detail__add[aria-expanded="true"] {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
  color: rgb(var(--v-theme-on-dark-surface));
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
.skin-detail__add:focus-visible,
.skin-detail__edit:focus-visible,
.skin-detail__more:focus-visible,
.skin-detail__bin:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}
</style>
