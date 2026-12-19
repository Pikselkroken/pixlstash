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
        @update:model-value="onPersonPick"
      />

      <div class="skin-detail__face-head">
        <span class="section-label">Face</span>
        <span class="skin-detail__chip" data-testid="skin-detail-scope">
          {{ isResult ? "On this picture" : `Saved for ${person.name}` }}
        </span>
      </div>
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
        <ul
          class="skin-detail__rows"
          aria-label="Layers in this set"
          :aria-busy="busy ? 'true' : 'false'"
        >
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
                <!-- Takes back the last saved settings of this layer (its sliders, moles or count). -->
                <button
                  v-if="undoableSettings[layer.id]"
                  type="button"
                  class="skin-detail__edit"
                  :aria-label="`Undo ${layer.name} settings`"
                  :data-testid="`skin-detail-settings-undo-${layer.id}`"
                  @click="undoSettings(undoableSettings[layer.id])"
                >
                  <v-icon size="16" aria-hidden="true">mdi-undo-variant</v-icon>
                  Undo
                </button>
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
                    :data-testid="`skin-detail-delete-${layer.id}`"
                    @click="deleteLayer(layer)"
                  >
                    <span class="ctx-icon" aria-hidden="true"></span>
                    <span class="ctx-label-text">Delete {{ layer.name }}…</span>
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
              :layer="editorLayer"
              :kind="editor.layer.kind"
              :character-id="person.id"
              :picture-id="work?.id ?? null"
              :picture-src="pictureSrc"
              :set-name="selectedSet.name"
              :other-sets="otherSetsOf(editor.layer)"
              :limits="skin.limits.value"
              :unsaved="layerUnsaved(layer.id)"
              :save-error="layerSaveError(layer.id)"
              @draft="onEditorDraft"
              @baseline="onEditorBaseline"
              @settle="settleEditor"
              @copy="copyForSet(editor.layer)"
              @reshuffle="reshuffleEditor"
            />
          </li>
        </ul>
        <p v-if="!members.length" class="skin-detail__note">
          {{ selectedSet.name }} has no layers yet. Use Add layer at the top to add one.
        </p>

        <!-- Body: freckles on the skin inside the area, on this picture only. The look is the face freckle layer's
             own values, read here and never edited here. The area is saved only while it is edited. -->
        <div class="skin-body" data-testid="skin-body">
          <div class="skin-body__head">
            <span class="skin-body__title">
              <span class="section-label">Body</span>
              <button type="button" class="skin-body__help" aria-label="About body freckles" data-testid="skin-body-help">
                <Tooltip :text="bodyHelp" activator="parent" />
                <v-icon size="14" aria-hidden="true">mdi-help-circle-outline</v-icon>
              </button>
            </span>
            <span class="skin-detail__chip" data-testid="skin-body-scope">This picture only</span>
          </div>
          <template v-if="!bodyLayer">
            <p class="skin-detail__note">
              Body freckles copy the face freckles. {{ person.name }} has none yet.
            </p>
            <AppButton size="sm" on-dark block data-testid="skin-body-new-layer" @click="startFreckles">
              New freckle layer…
            </AppButton>
          </template>
          <template v-else>
            <p v-if="people.length > 1" class="skin-detail__note" data-testid="skin-body-several">
              Mark only {{ person.name }}'s body.
            </p>

            <div v-if="body" class="skin-body__area" data-testid="skin-body-area">
              <div class="skin-body__line">
                <button
                  type="button"
                  class="skin-detail__eye"
                  data-testid="skin-body-eye"
                  :aria-pressed="body.hidden ? 'true' : 'false'"
                  aria-label="Hide the body freckles"
                  @click="toggleBodyHidden"
                >
                  <v-icon size="16" aria-hidden="true">{{ body.hidden ? "mdi-eye-off-outline" : "mdi-eye-outline" }}</v-icon>
                  <Tooltip
                    :text="body.hidden ? 'Show the body freckles' : 'Hide the body freckles'"
                    activator="parent"
                    :describe="false"
                  />
                </button>
                <span class="skin-detail__name" data-testid="skin-body-area-text">{{
                  body.hidden ? "1 area · hidden" : "1 area"
                }}</span>
              </div>
              <div class="skin-body__actions">
                <AppButton
                  v-if="!editingArea && body.selection"
                  size="sm"
                  on-dark
                  data-testid="skin-body-edit-area"
                  @click="editArea"
                >
                  Edit area
                </AppButton>
                <AppButton v-if="editingArea" size="sm" on-dark data-testid="skin-body-done" @click="endAreaEdit">
                  Done
                </AppButton>
                <AppButton size="sm" on-dark data-testid="skin-body-delete" @click="deleteBody">Delete…</AppButton>
              </div>
            </div>
            <p v-if="editingArea" class="skin-detail__note" data-testid="skin-body-editing">
              Marks change the area until Done.
            </p>
            <template v-else-if="!body">
              <AppButton
                variant="secondary"
                size="sm"
                on-dark
                block
                icon-left="brush"
                :disabled="!markHas"
                data-testid="skin-body-fill"
                @click="fillBody"
              >
                Fill the selection with freckles
              </AppButton>
              <p v-if="bodyEmptyText" class="skin-detail__note" data-testid="skin-body-hint">
                {{ bodyEmptyText }}
              </p>
            </template>

            <details class="skin-body__look" data-testid="skin-body-look">
              <summary class="skin-body__fold">
                <v-icon size="16" class="skin-body__chev" aria-hidden="true">mdi-chevron-right</v-icon>
                <span class="skin-detail__name">{{ bodyLayer.name }}</span>
              </summary>
              <dl class="skin-body__values">
                <template v-for="[label, value] in bodyLook" :key="label">
                  <dt>{{ label }}</dt>
                  <dd>{{ value }}</dd>
                </template>
              </dl>
              <AppButton v-if="lookInSet" size="sm" on-dark block data-testid="skin-body-change-look" @click="changeLook">
                Change…
              </AppButton>
            </details>
          </template>
        </div>

        <!-- Apply and what it says sit in the panel's foot, under the scroll area. Drawn here until there is one. -->
        <Teleport :to="foot" :disabled="!foot">
        <div class="skin-detail__foot">
        <p v-if="previewing && !isResult" class="skin-detail__preview" role="status" data-testid="skin-detail-preview-label">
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
          :disabled="!members.length || (!toDraw.length && people.length < 2) || (isResult && !resultChanged)"
          data-testid="skin-detail-apply"
          @click="apply"
        >
          Apply as a new picture
        </AppButton>
        <p v-if="isResult" class="skin-detail__note" data-testid="skin-detail-apply-note">
          {{ resultChanged ? "Only to keep another copy · this one stays" : "Off until something changes" }}
        </p>
        </div>
        </Teleport>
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
import { computed, nextTick, onUnmounted, reactive, ref, watch } from "vue";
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
  deleteSkinPaint,
  getSkinDetail,
  getSkinDetailOriginal,
  getSkinPaint,
  patchSkinLayer,
  previewSkinDetail,
  putSkinPaint,
  redrawSkinDetail,
} from "../../api/skinDetail.js";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import {
  deletePlan,
  kindIcon,
  layersOfSet,
  otherSetsOf as otherSetsOfPure,
  peopleParam,
  strengthRange,
} from "../../utils/skinDetail.js";
import { errorMessage } from "../../utils/apiError.js";
import { useNoticeStore } from "../../stores/useNoticeStore.js";

/**
 * @prop picture - the open picture `{id, format}`.
 * @prop paint - the Mark where tools (`usePaintSelection`): its selection is a body area while it is edited.
 * @prop facesKey - the Lightbox's faces on the picture, as `faceId:personId`
 *   joined by commas. A face drawn, named or unnamed there reads the people again.
 * @prop foot - the panel's foot, an element outside its scroll area: Apply is drawn there.
 * @emits run-plugin - the Lightbox's plugin request (`skin_detail`, compare).
 * @emits preview - `{url, label}` while a set is previewed, or null. The
 *   Lightbox draws it over the picture; the URL is an object URL from the api.
 * @emits preview-busy - true while a preview (or a result's redraw) is being drawn, false once it
 *   lands, fails or is no longer wanted. The Lightbox shows it over the picture.
 * @emits name-faces - the person asked to name a face, or add one. The
 *   Lightbox opens its faces panel.
 */
const props = defineProps({
  picture: { type: Object, default: null },
  paint: { type: Object, default: null },
  facesKey: { type: String, default: "" },
  foot: { type: Object, default: null },
});
const emit = defineEmits(["run-plugin", "preview", "preview-busy", "redrawn", "name-faces"]);

const { confirm } = useConfirm();
const noticeStore = useNoticeStore();

const band = ref(null);
const people = ref([]);
/** The picture's body areas, one entry per person who has one (saved on the original). */
const paints = ref([]);
/** The person's body area on the picture in view: {layer_id, selection, hidden}, or null. */
const body = ref(null);
/** The picture the body area was read for: a save or a Mark change is only for that picture. */
const bodyFor = ref(null);
let bodyTimer = null;
/** Set by a user change on a result: only then is it redrawn. Opening a result draws nothing. */
let redrawRequested = false;
let redrawTimer = null;
/** The result the scheduled redraw is for, read when it was scheduled. */
let redrawFor = null;
/** A redraw is in flight; the newest spec waiting behind it replaces an older one. */
let redrawInFlight = false;
/** The result a redraw is scheduled or in flight for, null when none is: the picture shows it is being drawn. */
const redrawing = ref(null);
let redrawLatest = null;
/** The area is being edited: Mark changes are saved after a pause. */
const editingArea = ref(false);
/** The picture's body areas have been read (so "no body freckles here" is a reading, not a wait). */
const paintsLoaded = ref(false);
/** A save waiting for the pause: the picture, person and area it was made for. */
let pendingBody = null;
/** The result's seed (its set, hidden layers and strengths) waits for its sets to load. */
let seedPending = false;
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
/** The people spec the open picture was drawn with, when it is a skin-detail result; null for an ordinary picture. */
const resultSpec = ref(null);
const isResult = computed(() => resultSpec.value !== null);
/** The result has been changed since it was opened: until then a copy of it would be the same picture twice. */
const resultChanged = ref(false);
// Add layer sits in the section's heading, so it shows only where the layer rows do. On a result too: the
// layer is the person's, and the result is drawn again with it.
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
/** The layer open for editing: {key, layer}. */
const editor = ref(null);
/** The open layer as the list holds it now, so a save or a reshuffle reaches the editor. */
const editorLayer = computed(() => {
  if (!editor.value) return null;
  return skin.layers.value.find((l) => l.id === editor.value.layer.id) ?? editor.value.layer;
});
/** The open layer's unsaved settings, drawn by the preview: {layerId, settings}. */
const layerDraft = ref(null);
const setDialog = ref({ open: false, mode: "new", set: null, copy: false });
const deleteDialog = ref({ open: false, set: null, plan: { surviving: [], onlyHere: [] } });

/** Strengths the slider shows ahead of the set: while it is dragged, and until its save lands. */
const drafts = ref({});
/** The last saved strength change per layer of the selected set, for its row's Undo: layerId -> save. */
const undoable = ref({});
/** The last saved settings change per layer, for the row's Undo: layerId -> {layerId, name, before}. */
const undoableSettings = ref({});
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
  noteUserChange();
  drafts.value = { ...drafts.value, [layerId]: value };
}
function isHidden(layer) {
  return hidden.value.includes(layer.id);
}
function toggleHidden(layerId) {
  noteUserChange();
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
 * until the answer lands, the person in view stays chosen if still there, and
 * a body area being edited is left alone. */
async function loadPeople(again = false) {
  if (!again) {
    // The picture is being left: what was edited for it is saved first, and a redraw asked for it goes now.
    flushBodySave();
    flushRedraw();
    // A change made on the last picture never redraws the one being opened.
    redrawRequested = false;
    resultChanged.value = false;
  }
  const seq = (peopleSeq += 1);
  const shown = props.picture;
  if (!again) {
    people.value = [];
    personId.value = null;
    work.value = null;
    faceCount.value = null;
    rereadAfterLoad = false;
    paints.value = [];
    body.value = null;
    bodyFor.value = null;
    paintsLoaded.value = false;
    editingArea.value = false;
    pendingBody = null;
    clearTimeout(bodyTimer);
    resultSpec.value = null;
    seedPending = false;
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
    if (origin?.original_id) {
      // A result: its layers are the ones it was drawn with, on this picture.
      resultSpec.value = origin.people ?? {};
      seedPending = true;
      personId.value = named.find((p) => String(p.id) in resultSpec.value)?.id ?? named[0]?.id ?? null;
    } else {
      personId.value = named.some((p) => p.id === personId.value) ? personId.value : (named[0]?.id ?? null);
      // Read once per picture: a face change does not touch the areas, and reading them again would drop an edit.
      if (!paintsLoaded.value) void loadPaints(target.id, seq);
    }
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
    if (seedPending && sets.length) {
      seedPending = false;
      if (seedFromResult(sets)) return;
    }
    if (!sets.some((s) => s.id === selectedSetId.value)) {
      selectedSetId.value = sets[0]?.id ?? null;
    }
  },
  { deep: true },
);

watch(personId, () => {
  flushBodySave();
  editingArea.value = false;
  flushStrengths();
  flushLayers();
  undoable.value = {};
  undoableSettings.value = {};
  selectedSetId.value = null;
  drafts.value = {};
  hidden.value = [];
  editor.value = null;
  layerDraft.value = null;
  // On a result each person's set, eyes and strengths are the ones it was drawn with, also when switched back to.
  seedPending = isResult.value;
  syncBody();
});

watch(selectedSetId, () => {
  flushStrengths();
  flushLayers();
  undoable.value = {};
  undoableSettings.value = {};
  drafts.value = {};
  hidden.value = [];
  editor.value = null;
  layerDraft.value = null;
});

// ---- set choice ------------------------------------------------------------

function onPersonPick(value) {
  // Looking at another person changes nothing on a result. A redraw still in its pause goes now, while the
  // person it was made for is in view.
  flushRedraw();
  redrawRequested = false;
  personId.value = Number(value);
}

function chooseSet(set) {
  noteUserChange();
  selectedSetId.value = set.id;
}

// ---- body freckles: this picture only -------------------------------------
//
// The body area is saved only while it is being edited: after Fill, or Edit area, until Done or until the
// Skin pane closes. A Mark change made under Change or Face never writes it, and an empty Mark never clears it.
// Only Delete… removes it, and the eye hides it.

/** Debounce of a body area's save while the Mark changes, ms. */
const BODY_SAVE_MS = 400;
/** The person's freckle layers: the looks the body takes its freckles from. */
const freckleLayers = computed(() => skin.layers.value.filter((l) => l.kind === "freckles"));
/** The look the body takes: the set's freckle layer, else the person's first. */
const bodyLayer = computed(
  () => members.value.find((l) => l.kind === "freckles") ?? freckleLayers.value[0] ?? null,
);
/** The look's layer is in the set on screen, so its editor (which opens under the set's rows) can be shown. */
const lookInSet = computed(() => !!bodyLayer.value && members.value.some((l) => l.id === bodyLayer.value.id));
/** The Mark where has a selection. */
const markHas = computed(() => !!props.paint?.hasSelection?.value);

/** A dial's value in words: a range is two numbers. */
function dialText(value) {
  if (Array.isArray(value)) return value.map((v) => fmt(v)).join(" to ");
  if (typeof value === "number") return fmt(value);
  return value == null || value === "" ? null : String(value);
}
/** The look the body copies, read from the face freckle layer (the body has no sliders of its own). */
const bodyLook = computed(() => {
  const layer = bodyLayer.value;
  if (!layer) return [];
  const inSet = selectedSet.value?.layers.find((m) => m.layer_id === layer.id);
  const rows = [
    ["Colour", layer.colours ?? layer.colour],
    ["Amount", layer.amount],
    ["Size", layer.sizes_mm ?? layer.size],
    ["Darkness", layer.darkness],
    ["Edges", layer.edges],
    ["Strength", inSet ? drafts.value[layer.id] ?? inSet.strength : null],
  ];
  return rows.map(([label, value]) => [label, label === "Strength" ? fmt(value) : dialText(value)]).filter(([, v]) => v);
});

/** The "?" beside Body: what would otherwise be paragraphs in the block. */
const bodyHelp = computed(() => {
  const name = person.value?.name;
  return [
    `Body freckles copy ${name}'s face freckles.`,
    "They stay on this picture: the body has no landmarks to carry them to another one.",
    people.value.length > 1 && `They land only on skin that matches ${name}'s face, and another person's skin may match too.`,
    editingArea.value && "Clearing the marks keeps the saved area.",
  ]
    .filter(Boolean)
    .join(" ");
});

/** Under Fill while the picture has no body area: why Fill is off, else that there is none (once that is read). */
const bodyEmptyText = computed(() => {
  if (!markHas.value) return "Mark an area above first.";
  return paintsLoaded.value && !isResult.value ? "No body freckles on this picture." : "";
});

/** The body area a person has on this picture: the result's own, or the saved entry on the original. */
function bodyFrom(characterId) {
  if (characterId == null) return null;
  if (resultSpec.value) {
    const paint = resultSpec.value[String(characterId)]?.paint;
    return paint ? { layer_id: paint.layer_id, selection: paint.selection ?? null, hidden: !!paint.hidden } : null;
  }
  const entry = paints.value.find((p) => p.character_id === characterId);
  return entry ? { layer_id: entry.layer_id, selection: entry.selection ?? null, hidden: !!entry.hidden } : null;
}

/** Reads the body area of the person in view, as the picture now holds it. */
function syncBody() {
  body.value = bodyFrom(personId.value);
  bodyFor.value = work.value?.id ?? null;
}

/** Only the newest reading of the picture's body areas may set them. */
async function loadPaints(pictureId, seq) {
  try {
    const list = await getSkinPaint(pictureId);
    if (seq !== peopleSeq) return;
    paints.value = list;
    paintsLoaded.value = true;
    syncBody();
  } catch (e) {
    if (seq !== peopleSeq) return;
    console.error(`Couldn't read the body freckle areas of picture ${pictureId}`, e);
    noticeStore.error(errorMessage(e, "Couldn't read the body freckle area on this picture."), {
      key: "skin-paint-read",
    });
  }
}

/** Saves a body area for a picture and person, in its turn on the save queue. */
function savePaint(pictureId, characterId, payload) {
  return runSave(async () => {
    const entry = await putSkinPaint(pictureId, characterId, payload);
    if (work.value?.id === pictureId) {
      paints.value = [...paints.value.filter((p) => p.character_id !== characterId), entry];
    }
  });
}

/** Saves one area for the picture and person it was made for. The area lives on the original, so an area filled
 * or edited on a result is saved there too; hiding or deleting it on a result changes the result only. */
function saveBodyFor(target, characterId, next) {
  if (!target?.id || characterId == null || bodyFor.value !== target.id) return;
  const layerId = next.layer_id ?? bodyLayer.value?.id ?? null;
  if (layerId == null || !next.selection) return;
  return savePaint(target.id, characterId, { layer_id: layerId, selection: next.selection, hidden: !!next.hidden });
}

/** Sets the body area and saves it now. */
function commitBody(next) {
  body.value = next;
  return saveBodyFor(work.value, personId.value, next);
}

/** Saves the area waiting for the pause, now: when editing stops, or the person changes. */
function flushBodySave() {
  clearTimeout(bodyTimer);
  bodyTimer = null;
  const pending = pendingBody;
  pendingBody = null;
  if (pending) saveBodyFor(pending.target, pending.characterId, pending.next);
}

/** Saves an edited area after a pause, for the picture and person it is on now. */
function scheduleBodySave(next) {
  clearTimeout(bodyTimer);
  pendingBody = { target: work.value, characterId: personId.value, next };
  bodyTimer = setTimeout(flushBodySave, BODY_SAVE_MS);
}

/** Editing the area: the Mark is the area while it is on, and an empty Mark keeps the saved area. */
watch(
  // Only while the area is being edited: a Mark made for a Change never reaches the area or a result's redraw.
  () => (editingArea.value ? [props.paint?.hasSelection?.value, props.paint?.selection?.value] : null),
  () => {
    if (!body.value || bodyFor.value == null || bodyFor.value !== work.value?.id) return;
    if (!markHas.value) return;
    // Entering the edit, the Mark already is the area: nothing changed, nothing is saved.
    if (JSON.stringify(body.value.selection) === JSON.stringify(props.paint.selection.value)) return;
    body.value = { ...body.value, selection: props.paint.selection.value };
    noteUserChange();
    scheduleBodySave(body.value);
  },
  { deep: true },
);

/** Fill the selection with freckles: the Mark becomes the area, and it is editable until Done. */
function fillBody() {
  if (!markHas.value || !bodyLayer.value || body.value) return;
  editingArea.value = true;
  noteUserChange();
  flushBodySave();
  commitBody({ layer_id: bodyLayer.value.id, selection: props.paint.selection.value, hidden: false });
}

/** Edit area: the saved area goes back into the Mark where tools, and marks change it until Done. */
function editArea() {
  if (!body.value?.selection || !props.paint) return;
  editingArea.value = true;
  props.paint.loadSelection(body.value.selection);
}

/** Done (or the Skin pane closing) stops editing. What was saved stays. */
function endAreaEdit() {
  if (!editingArea.value) return;
  editingArea.value = false;
  flushBodySave();
}

/** The eye: hides the area on the picture, or shows it again. The area itself is kept. */
function toggleBodyHidden() {
  if (!body.value) return;
  noteUserChange();
  if (isResult.value) {
    // The result keeps its area, hidden: the redraw leaves it out and the original is not changed.
    body.value = { ...body.value, hidden: !body.value.hidden };
    return;
  }
  flushBodySave();
  commitBody({ ...body.value, hidden: !body.value.hidden });
}

/** Delete…: asks first; the area goes from this picture only. */
async function deleteBody(event) {
  const who = person.value;
  if (!body.value || !who) return;
  const trigger = event?.currentTarget ?? null;
  const ok = await confirm({
    title: "Delete the body freckles?",
    message: "They leave this picture. Other pictures are not changed, and the look on the face layer stays.",
    confirmLabel: "Delete freckles",
    danger: true,
  });
  // The trigger is focused again once the confirm has closed (it leaves the page if the area went).
  await nextTick();
  if (!ok) {
    trigger?.focus?.();
    return;
  }
  noteUserChange();
  clearTimeout(bodyTimer);
  bodyTimer = null;
  pendingBody = null;
  editingArea.value = false;
  if (isResult.value) {
    if (personId.value === who.id) body.value = null;
    root.value?.querySelector('[data-testid="skin-body-fill"]')?.focus?.();
    return;
  }
  const target = work.value;
  const characterId = who.id;
  await runSave(async () => {
    if (!target?.id) return;
    await deleteSkinPaint(target.id, characterId);
    if (work.value?.id === target.id) {
      paints.value = paints.value.filter((p) => p.character_id !== characterId);
    }
  });
  // Only for the person it was deleted for: a switch of person meanwhile keeps its own area.
  if (personId.value === characterId) body.value = null;
  root.value?.querySelector('[data-testid="skin-body-fill"]')?.focus?.();
}

function changeLook() {
  if (lookInSet.value) toggleEditor(bodyLayer.value);
}

/** The body fill a preview or an apply sends for the person in view: nothing when off or with no area. */
function bodyParam() {
  const area = body.value;
  if (!area?.selection) return null;
  const layerId = area.layer_id ?? bodyLayer.value?.id ?? null;
  return layerId == null ? null : { layer_id: layerId, selection: area.selection, hidden: !!area.hidden };
}

/** Another person's saved body area, sent with the picture's sets (the one in view is bodyParam). */
function savedBodyParam(characterId) {
  const entry = paints.value.find((p) => p.character_id === characterId);
  if (!entry || entry.hidden || !entry.selection || entry.layer_id == null) return null;
  return { layer_id: entry.layer_id, selection: entry.selection };
}

/**
 * A result's own state, for the layers the section shows: its set, the layers
 * on it, the strengths it was drawn with and its body area. Read in the next
 * tick, after the set's watchers have cleared the drafts.
 */
function seedFromResult(sets) {
  const entry = resultSpec.value?.[String(personId.value)];
  if (!entry || !sets.some((s) => s.id === entry.set_id)) return false;
  selectedSetId.value = entry.set_id;
  void nextTick(() => {
    hidden.value = (entry.hidden ?? []).map(Number);
    drafts.value = Object.fromEntries(
      Object.entries(entry.strengths ?? {}).map(([id, value]) => [id, Number(value)]),
    );
  });
  return true;
}

// ---- preview and apply -----------------------------------------------------

/** The people map for a preview, a redraw or an apply: every person with a set on this picture. The one in view
 * uses its drafts; the others use their first set at their saved strengths. On a result the others are as the
 * result was drawn. A hidden body area is sent with `hidden: true`, so the result keeps it without drawing it. */
async function buildPeople() {
  const picks = [];
  const me = person.value?.id;
  if (person.value && selectedSet.value) {
    picks.push({
      characterId: person.value.id,
      set: { ...selectedSet.value, layers: membersWithDrafts() },
    });
  }
  if (!isResult.value) {
    for (const p of people.value) {
      if (p.id === me) continue;
      const data = await getSkinDetail(p.id);
      const first = data.sets?.[0];
      if (first) picks.push({ characterId: p.id, set: first });
    }
  }
  const out = peopleParam(picks);
  // Only layers still in the set: the server refuses a layer that is not.
  const off = members.value.filter((l) => isHidden(l)).map((l) => String(l.id));
  const mine = out[String(me)];
  if (mine && off.length) mine.hidden = off;
  if (mine && reapply.value) mine.reapply = true;
  if (isResult.value) {
    for (const [key, entry] of Object.entries(resultSpec.value ?? {})) {
      if (key !== String(me)) out[key] = entry;
    }
  } else {
    for (const key of Object.keys(out)) {
      if (Number(key) === me) continue;
      const paint = savedBodyParam(Number(key));
      if (paint) out[key].paint = paint;
    }
  }
  if (mine) {
    const paint = bodyParam();
    if (paint) mine.paint = paint;
    // A result with nothing on and no area is the original's pixels: `{}` for this person.
    const anyOn = members.value.some((l) => !isHidden(l));
    if (isResult.value && !anyOn && !paint) delete out[String(me)];
  }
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
let previewAbort = null;

function clearPreview() {
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  previewing.value = false;
  previewBusy.value = false;
  emit("preview", null);
}


/** A user change to what a result shows: its next redraw is asked for. */
function noteUserChange() {
  redrawRequested = true;
}

/** A saved change to the person's layers or sets is drawn again on the result it was made on, if still open. */
function redrawAfterSave(resultId) {
  if (resultId != null && isResult.value && props.picture?.id === resultId) scheduleRedraw();
}

/** The redraw of a result, after a pause. */
function scheduleRedraw() {
  resultChanged.value = true;
  clearTimeout(redrawTimer);
  redrawFor = props.picture?.id ?? null;
  redrawing.value = redrawFor;
  redrawTimer = setTimeout(() => {
    redrawTimer = null;
    runScheduledRedraw();
  }, 120);
}

/** Runs a scheduled redraw now: on unmount, and when the picture or person is left. */
function flushRedraw() {
  if (redrawTimer == null) return;
  clearTimeout(redrawTimer);
  redrawTimer = null;
  runScheduledRedraw();
}

function runScheduledRedraw() {
  const resultId = redrawFor;
  redrawFor = null;
  if (resultId == null) return;
  if (seedPending || !selectedSet.value) {
    console.warn(`Skin detail: not redrawing picture ${resultId}, its layers are not read yet.`);
    redrawEnded();
    return;
  }
  buildPeople().then(
    (people) => queueRedraw(resultId, people),
    (e) => {
      console.error(`Couldn't read the skin detail to redraw picture ${resultId}`, e);
      redrawEnded();
    },
  );
}

/** Nothing is being drawn any more, unless another redraw is waiting or out. */
function redrawEnded() {
  if (redrawTimer == null && !redrawInFlight) redrawing.value = null;
}

/** Queues one redraw. A spec that arrives while one is in flight replaces any older waiting spec. */
function queueRedraw(resultId, people) {
  // The result's spec from now on, not from when the redraw lands: the next spec is built from it, and a change
  // still being drawn must not be undone by a change to another person.
  if (props.picture?.id === resultId) resultSpec.value = people;
  redrawLatest = { resultId, people };
  redrawing.value = resultId;
  if (!redrawInFlight) void drainRedraws();
}

/** One redraw at a time, as the saves are: the Lightbox is told of each one that lands, Then reads it. */
async function drainRedraws() {
  redrawInFlight = true;
  try {
    while (redrawLatest) {
      const job = redrawLatest;
      redrawLatest = null;
      try {
        await redrawSkinDetail(job.resultId, job.people);
        emit("redrawn", { pictureId: job.resultId, people: job.people });
      } catch (e) {
        console.error(`Couldn't redraw skin detail on picture ${job.resultId}`, e);
        noticeStore.error(errorMessage(e, "Couldn't redraw this picture. Please try again."), {
          key: "skin-detail-redraw",
        });
      }
    }
  } finally {
    redrawInFlight = false;
    redrawEnded();
  }
}

async function refreshPreview() {
  const seq = (previewSeq += 1);
  const { signal } = (previewAbort = new AbortController());
  if (!work.value?.id || !selectedSet.value || !members.value.length) {
    clearPreview();
    return;
  }
  // A step to a result starts this pause before the picture is known to be one. A preview would cover the result
  // and hide its redraws.
  if (isResult.value) {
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
    const answer = await previewSkinDetail(pictureId, people, { signal });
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

/** The picture on screen is being drawn. On a result that is its redraw, and the save a layer's change waits for. */
const busy = computed(() => {
  if (!isResult.value) return previewBusy.value;
  return redrawing.value === props.picture?.id || unsavedLayers.size > 0 || savesOut.value > 0;
});
// Told again for each picture: the Lightbox starts every picture as not busy.
watch([busy, () => props.picture?.id], () => emit("preview-busy", busy.value));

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
    JSON.stringify(body.value),
  ],
  () => {
    if (isResult.value) {
      // A result is redrawn for a change the user made, never for what loading it sets.
      if (!redrawRequested) return;
      redrawRequested = false;
      scheduleRedraw();
      return;
    }
    clearTimeout(previewTimer);
    // An answer still out was asked for what is no longer chosen: it must not
    // land, and its request is cancelled.
    previewSeq += 1;
    previewAbort?.abort();
    previewBusy.value = true;
    previewTimer = setTimeout(refreshPreview, 120);
  },
  { deep: true },
);

async function apply() {
  if (!work.value?.id || !members.value.length) return;
  let people;
  try {
    await saveChain;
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
    // On a result the copy is extra: the result it was made from stays (the default replaces earlier results).
    ...(isResult.value ? { replace: false } : {}),
  });
}

onUnmounted(() => {
  flushStrengths();
  flushLayers();
  flushBodySave();
  flushRedraw();
  clearTimeout(previewTimer);
  // A preview still in flight must not land (and leak its object URL) after this.
  previewSeq += 1;
  previewAbort?.abort();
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
/** Saves waiting or in flight. */
const savesOut = ref(0);

function queueSave(job) {
  savesOut.value += 1;
  const next = saveChain.then(job).finally(() => (savesOut.value -= 1));
  saveChain = next.catch((e) => console.error("A skin detail save failed unexpectedly", e));
  return next;
}

function commitStrength(layer, value) {
  // On a result the slider is its own draft: the set it came from is not changed.
  if (isResult.value) return;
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
  const onResult = isResult.value ? props.picture?.id : null;
  saving.value = true;
  try {
    await run();
    redrawAfterSave(onResult);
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

/** The last saved settings per layer, as the editor opened or saved them: the Undo goes back to these. */
const savedBodies = new Map();
/** Settings waiting for a pause, the slider let go, or the pane closing: layerId -> {characterId, name, body, before, timer, undo}. */
const pendingLayers = new Map();
/** Layers with a change not saved yet, waiting or in flight. The editor takes no values from the layer then. */
const unsavedLayers = reactive(new Set());
/** The editor's error line for a layer whose save failed while its pane is open: {layerId, text}. */
const layerError = ref(null);

function layerUnsaved(layerId) {
  return unsavedLayers.has(layerId);
}

function layerSaveError(layerId) {
  return layerError.value?.layerId === layerId ? layerError.value.text : "";
}

/** A failed save shows in the editor's line while its pane is open, else as a notice. */
function showLayerError(layerId, text) {
  if (editor.value?.layer.id === layerId) layerError.value = { layerId, text };
  else noticeStore.error(text, { key: "skin-detail-layer-save" });
}

function openEditor(layer) {
  // Opening another layer closes this one: its changes are saved, not thrown away.
  if (editor.value) void saveLayerSettings(editor.value.layer.id);
  editor.value = { key: `layer-${layer.id}-${Date.now()}`, layer };
  layerDraft.value = null;
  layerError.value = null;
}

/** Folding the open layer saves what it has changed. */
function toggleEditor(layer) {
  if (editor.value?.layer.id !== layer.id) {
    openEditor(layer);
    return;
  }
  void closeEditor();
}

/** Closing the pane saves any change at once; the pane's Undo can still take it back. */
async function closeEditor() {
  const current = editor.value;
  editor.value = null;
  if (!current) return;
  const layerId = current.layer.id;
  await saveLayerSettings(layerId);
  if (layerDraft.value?.layerId === layerId && !pendingLayers.has(layerId)) layerDraft.value = null;
  focusEdit(layerId);
}

function focusEdit(layerId) {
  nextTick(() => {
    const button = root.value?.querySelector(`[data-testid="skin-detail-edit-${layerId}"]`);
    if (button) button.focus();
    else focusBand();
  });
}

/** A change to the open layer's settings: drawn by the preview at once, and saved once the changes pause. */
function onEditorDraft(settings) {
  const layer = editor.value?.layer;
  if (!layer) return;
  layerDraft.value = { layerId: layer.id, settings };
  const pending = pendingLayers.get(layer.id) ?? {
    characterId: personId.value,
    // The result open when the change was made: it is drawn again once the change is saved.
    resultId: isResult.value ? props.picture?.id : null,
    name: layer.name,
    // The settings before this burst of changes: what the row's Undo goes back to.
    before: savedBodies.get(layer.id) ?? null,
    body: null,
    timer: null,
    undo: false,
  };
  clearTimeout(pending.timer);
  pending.body = settings;
  pending.timer = setTimeout(() => saveLayerSettings(layer.id), STRENGTH_SAVE_MS);
  pendingLayers.set(layer.id, pending);
  unsavedLayers.add(layer.id);
}

/** The editor reports the settings it shows as the saved ones: when it opens, and when the layer is read again. */
function onEditorBaseline(settings) {
  const layerId = editor.value?.layer.id;
  if (layerId != null && !unsavedLayers.has(layerId)) savedBodies.set(layerId, settings);
}

/** A slider let go: its settings are saved now, not after the pause. */
function settleEditor() {
  const layerId = editor.value?.layer.id;
  if (layerId != null) void saveLayerSettings(layerId);
}

/**
 * Saves a layer's pending settings in their turn on the save queue. Resolves whether they were saved (true
 * when nothing was pending). The person is the one the change was made for, not the one in view now.
 */
function saveLayerSettings(layerId) {
  const pending = pendingLayers.get(layerId);
  if (!pending) return Promise.resolve(true);
  clearTimeout(pending.timer);
  pendingLayers.delete(layerId);
  if (Array.isArray(pending.body.moles) && !pending.body.moles.length) {
    unsavedLayers.delete(layerId);
    showLayerError(layerId, `Add at least one mole to save ${pending.name}. Its last saved moles stay.`);
    return Promise.resolve(false);
  }
  return queueSave(async () => {
    let ok = false;
    try {
      await patchSkinLayer(pending.characterId, layerId, pending.body);
      ok = true;
    } catch (e) {
      console.error(`Couldn't save the settings of ${pending.name} (layer ${layerId})`, e);
      showLayerError(layerId, errorMessage(e, "Couldn't save that. Please try again."));
    }
    if (ok) {
      savedBodies.set(layerId, pending.body);
      if (layerError.value?.layerId === layerId) layerError.value = null;
      // Undo goes back to the settings before this burst, unless this save is the Undo itself.
      if (pending.before != null && !pending.undo && JSON.stringify(pending.before) !== JSON.stringify(pending.body)) {
        undoableSettings.value = { ...undoableSettings.value, [layerId]: { layerId, name: pending.name, before: pending.before } };
      }
    }
    // Cleared before the list is read again, so the editor takes the saved values from it.
    if (!pendingLayers.has(layerId)) unsavedLayers.delete(layerId);
    if (ok) await skin.load();
    if (ok) redrawAfterSave(pending.resultId);
    return ok;
  });
}

/** Saves every layer's pending settings now: before the person or set changes, or the section goes. */
function flushLayers() {
  for (const layerId of [...pendingLayers.keys()]) void saveLayerSettings(layerId);
}

/** Drops a layer's pending settings: the layer is being deleted. */
function dropLayerPending(layerId) {
  clearTimeout(pendingLayers.get(layerId)?.timer);
  pendingLayers.delete(layerId);
  unsavedLayers.delete(layerId);
}

/** Puts a layer's settings back to what they were before its last burst of changes. */
async function undoSettings(saved) {
  const { layerId } = saved;
  clearTimeout(pendingLayers.get(layerId)?.timer);
  pendingLayers.set(layerId, {
    characterId: personId.value,
    resultId: isResult.value ? props.picture?.id : null,
    name: saved.name,
    body: saved.before,
    before: null,
    timer: null,
    undo: true,
  });
  unsavedLayers.add(layerId);
  const { [layerId]: _taken, ...rest } = undoableSettings.value;
  undoableSettings.value = rest;
  const ok = await saveLayerSettings(layerId);
  if (ok && !pendingLayers.has(layerId) && layerDraft.value?.layerId === layerId) layerDraft.value = null;
}

async function reshuffleEditor() {
  const layer = editor.value?.layer;
  if (!layer) return;
  // The settings written before the reshuffle go first, so it moves the moles it was given.
  await saveLayerSettings(layer.id);
  await runSave(() => skin.saveLayer(layer.id, { reshuffle: true }));
}

async function copyForSet(layer) {
  const set = selectedSet.value;
  if (!layer || !set) return;
  await saveLayerSettings(layer.id);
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
  if (editor.value?.layer.id === layer.id) await closeEditor();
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
  if (ok && layer?.id != null) openEditor(layer);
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
  if (!ok) return;
  dropLayerPending(layer.id);
  if (await runSave(() => skin.removeLayer(layer.id))) focusBand();
}

// Keep the list's deep watcher from holding a stale editor.
watch(
  () => skin.layers.value,
  () => {
    if (editor.value?.layer && !skin.layers.value.some((l) => l.id === editor.value.layer.id)) {
      dropLayerPending(editor.value.layer.id);
      editor.value = null;
      layerDraft.value = null;
    }
  },
);

defineExpose({ apply, chooseSet, onPersonPick, buildPeople, drafts });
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
/* The lightbox panel is dark in both themes, so the section's ink and fields are too. The foot is outside the
   section once it is in the panel's, so it takes them itself. */
.skin-detail,
.skin-detail__foot {
  --v-theme-on-surface: var(--v-theme-on-dark-surface);
  --v-theme-input-background: var(--v-theme-dark-surface);
  --hover-wash: rgba(var(--v-theme-on-dark-surface), 0.16);
}

.skin-detail {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  /* Section spacing from the Quick changes above it. */
  margin-top: var(--space-6);
}

.skin-detail__foot {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

/* An icon takes the theme's ink again, so the person field's chevron is inked here. */
.skin-detail :deep(.app-select__chevron) {
  color: rgba(var(--v-theme-on-dark-surface), 0.5);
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

.skin-detail__edit:disabled {
  opacity: var(--opacity-disabled);
  cursor: default;
}

/* The face's heading over the set band, and the chip that says whose look or whose picture it is. */
.skin-detail__face-head,
.skin-body__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.skin-detail__chip {
  display: inline-flex;
  align-items: center;
  height: var(--tag-h-xs);
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  background-color: rgb(var(--v-theme-dark-surface));
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-xs);
  white-space: nowrap;
}

/* The body block: ruled off from the face layers above. */
.skin-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  margin-top: var(--space-3);
  padding-top: var(--space-5);
  border-top: 1px solid rgba(var(--v-theme-on-dark-surface), 0.12);
}

/* The "?" of Mark where (PaintToolbox), on this heading. */
.skin-body__title {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
}

.skin-body__help {
  display: inline-flex;
  padding: 0;
  border: 0;
  border-radius: var(--radius-sm);
  background: none;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
  cursor: help;
}

.skin-body__area {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

/* The look the body copies: a box folded to its name. */
.skin-body__look {
  padding: 0 var(--space-3);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.12);
  border-radius: var(--radius-sm);
}

/* Vuetify's `box-sizing: inherit` is lost through `::details-content`, so a full-width button would overflow. */
.skin-body__look > * {
  box-sizing: border-box;
}

.skin-body__look[open] {
  padding-bottom: var(--space-3);
}

.skin-body__fold {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: var(--control-h-sm);
  margin: 0 calc(-1 * var(--space-3));
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
  list-style: none;
  cursor: pointer;
}

.skin-body__fold::-webkit-details-marker {
  display: none;
}

.skin-body__fold:hover {
  background: var(--hover-wash);
}

.skin-body__chev {
  transition: transform var(--dur-2) var(--ease-standard);
}

.skin-body__look[open] .skin-body__chev {
  transform: rotate(90deg);
}

.skin-body__line {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: var(--control-h-sm);
}

.skin-body__actions {
  display: flex;
  gap: var(--space-3);
}

.skin-body__actions .app-btn {
  flex: 1;
}

/* Two label and value pairs a row. */
.skin-body__values {
  display: grid;
  grid-template-columns: max-content 1fr max-content 1fr;
  gap: var(--space-2) var(--space-3);
  margin: var(--space-2) 0 var(--space-3);
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
}

.skin-body__values dt {
  opacity: var(--opacity-text-secondary);
}

.skin-body__values dd {
  margin: 0;
  font-variant-numeric: tabular-nums;
}

.skin-detail__action:focus-visible,
.skin-body__help:focus-visible,
.skin-body__fold:focus-visible,
.skin-detail__add:focus-visible,
.skin-detail__edit:focus-visible,
.skin-detail__more:focus-visible,
.skin-detail__bin:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}
</style>
