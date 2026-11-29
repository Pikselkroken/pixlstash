<template>
  <div class="studio-lightbox" data-testid="studio-scene">
    <div class="studio-lightbox__main">
      <div class="studio-toolbar">
        <AppButton variant="ghost" icon-left="chevron-left" key-hint="esc" @click="emit('close')">{{
          backLabel
        }}</AppButton>
        <template v-if="scenes.length > 1">
          <AppButton
            variant="ghost"
            icon-only
            icon-left="chevron-left"
            tooltip="Previous scene"
            :disabled="index <= 0"
            @click="step(-1)"
          />
          <span class="studio-sub">{{ index + 1 }} of {{ scenes.length }}</span>
          <AppButton
            variant="ghost"
            icon-only
            icon-left="chevron-right"
            tooltip="Next scene"
            :disabled="index >= scenes.length - 1"
            @click="step(1)"
          />
        </template>
        <input
          v-if="draft"
          ref="nameEl"
          v-model="draft.name"
          class="scene-name"
          aria-label="Scene name"
          data-testid="scene-name"
          @change="save(['name'])"
        />
        <span class="studio-spacer"></span>
        <template v-if="draft">
          <Segmented
            v-model="draft.camera.shot"
            :options="SHOTS"
            aria-label="Camera"
            @update:model-value="save(['camera'])"
          />
          <AppSelect
            :model-value="optionValue(draft.camera.view)"
            class="scene-view"
            compact
            hide-label
            label="Seen from"
            :options="viewOptions"
            :disabled="!location"
            data-testid="scene-view"
            @update:model-value="
              draft.camera.view = fromOption($event) ?? 0;
              save(['camera']);
            "
          />
        </template>
      </div>

      <p v-if="loadError" class="studio-error" role="alert">{{ loadError }}</p>

      <div v-if="draft" class="scene-body">
        <!-- The stage: the location's view the camera takes, with a box per
             person and prop. A box is dragged to where it stands and sized by
             how close it is; its words are placed by it ("on the left, in the
             foreground"). The stage takes the picture's own shape, so a box
             is a share of the frame the shot is drawn in. One take selected
             in the sidebar shows here instead, and the selection's pill
             floats over its foot. -->
        <div class="scene-stage-wrap">
          <div v-if="selectedTakes.length" class="selbar-float">
            <StudioSelectionBar
              :count="selectedTakes.length"
              noun="take"
              plural="takes"
              :verbs="takeVerbs"
              testid="scene-takes-bar"
              @verb="takeVerb"
              @clear="selectedTakes = []"
              @select-all="selectedTakes = scene.takes.map((t) => t.picture_id)"
            />
          </div>
          <div v-if="shownTake" class="scene-stage scene-stage--take">
            <video
              v-if="shownTake.kind === 'clip' && shownTake.format"
              :src="pictureMediaUrl(shownTake.picture_id, shownTake.format)"
              controls
              loop
              class="scene-take-media"
              data-testid="scene-take-video"
            ></video>
            <img
              v-else
              class="scene-take-media"
              :src="pictureThumbnailUrl(shownTake.picture_id)"
              alt="A take of this scene"
              data-testid="scene-take-shown"
              @dblclick="openInLightbox(shownTake.picture_id)"
            />
            <AppButton class="scene-take-back" variant="secondary" size="sm" @click="selectedTakes = []"
              >Back to the stage</AppButton
            >
          </div>
          <div
            v-else
            ref="stageEl"
            class="scene-stage"
            :class="{ 'scene-stage--empty': !stageUrl }"
            :style="stageUrl && stageShape ? { aspectRatio: stageShape } : null"
            data-testid="scene-stage"
            @pointerdown.self="selectLocation"
          >
            <img
              v-if="stageUrl"
              :src="stageUrl"
              alt=""
              class="scene-stage__bg"
              draggable="false"
              @load="onStageLoad"
            />
            <span v-else class="scene-stage__hint">
              Pick a location in the inspector: its view is the stage.
            </span>
            <div
              v-for="mark in marks"
              :key="mark.key"
              class="scene-mark"
              :class="[`scene-mark--${mark.type}`, { 'scene-mark--on': isSelected(mark) }]"
              :style="markStyle(mark)"
              :data-testid="`scene-mark-${mark.key}`"
              tabindex="0"
              role="button"
              :aria-label="`${mark.label}. Drag or use the arrow keys to place; drag the corner or Alt and the arrow keys to size.`"
              @pointerdown.stop="startDrag($event, mark, 'move')"
              @keydown="onMarkKey($event, mark)"
            >
              <span class="scene-mark__tag">
                <span class="studio-tile" :style="kindStyle(mark.type === 'person' ? 'cast' : 'prop')"
                  ><v-icon size="10">{{ mark.type === "person" ? STUDIO_KINDS.cast.icon : STUDIO_KINDS.prop.icon }}</v-icon></span
                >{{ mark.label }}
              </span>
              <span v-if="mark.words" class="scene-mark__words">{{ mark.words }}</span>
              <span
                v-if="isSelected(mark)"
                class="scene-mark__handle"
                aria-hidden="true"
                @pointerdown.stop="startDrag($event, mark, 'size')"
              ></span>
            </div>
            <button
              v-if="location"
              type="button"
              class="scene-envchip"
              :class="{ 'scene-envchip--on': selection?.type === 'location' }"
              @click="selectLocation"
            >
              <span class="studio-tile" :style="kindStyle('location')"
                ><v-icon size="10">{{ STUDIO_KINDS.location.icon }}</v-icon></span
              >{{ location.name }}{{ settingWords ? ` · ${settingWords}` : "" }}
            </button>
          </div>
        </div>

        <!-- Who and what is in the scene, and adding to it. -->
        <div class="scene-castbar">
          <button
            v-for="(member, i) in draft.cast"
            :key="`p-${member.character_id}`"
            type="button"
            class="scene-chip"
            :class="{ 'scene-chip--on': selection?.type === 'person' && selection.index === i }"
            @click="selection = { type: 'person', index: i }"
          >
            <span class="studio-tile" :style="kindStyle('cast')"
              ><v-icon size="10">{{ STUDIO_KINDS.cast.icon }}</v-icon></span
            >{{ personName(member.character_id) }}
            <span class="studio-card__meta">{{ outfitName(member.outfit_set_id) }}</span>
          </button>
          <button
            v-for="(prop, i) in draft.props"
            :key="`o-${prop.set_id}-${i}`"
            type="button"
            class="scene-chip"
            :class="{ 'scene-chip--on': selection?.type === 'prop' && selection.index === i }"
            @click="selection = { type: 'prop', index: i }"
          >
            <span class="studio-tile" :style="kindStyle('prop')"
              ><v-icon size="10">{{ STUDIO_KINDS.prop.icon }}</v-icon></span
            >{{ propName(prop.set_id) }}
          </button>
          <AppSelect
            :model-value="''"
            class="scene-add"
            compact
            hide-label
            label="Add a person"
            placeholder="Add a person…"
            :options="addPersonOptions"
            data-testid="scene-add-person"
            @update:model-value="addPerson(fromOption($event))"
          />
          <AppSelect
            :model-value="''"
            class="scene-add"
            compact
            hide-label
            label="Add a prop"
            placeholder="Add a prop…"
            :options="addPropOptions"
            data-testid="scene-add-prop"
            @update:model-value="addProp(fromOption($event))"
          />
        </div>
      </div>
    </div>

    <aside v-if="draft" class="studio-inspector" aria-label="Inspector" :style="inspectorStyle">
      <div class="studio-inspector__head">
        <span class="studio-tile" :style="inspectorStyle"
          ><v-icon size="12">{{ inspectorIcon }}</v-icon></span
        >
        <span class="scene-inspector-title">{{ inspectorTitle }}</span>
        <span class="studio-spacer"></span>
        <FavouriteHeart
          v-if="!selection"
          :on="!!scene.favourite"
          :label="scene.name"
          :tabindex="0"
          @toggle="toggleFavourite"
        />
      </div>
      <div class="studio-inspector__body">
        <!-- A person -->
        <template v-if="selectedPerson">
          <details class="studio-group" open>
            <summary>Wearing</summary>
            <div class="studio-group__body">
              <AppSelect
                :model-value="optionValue(selectedPerson.outfit_set_id)"
                label="Outfit"
                hide-label
                :options="wardrobeOptions(selectedPerson.character_id)"
                data-testid="scene-wearing"
                @update:model-value="
                  selectedPerson.outfit_set_id = fromOption($event);
                  save(['cast']);
                "
              />
              <AppButton variant="ghost" size="sm" icon-left="hanger" @click="drawOutfit(selectedPerson.character_id)"
                >New outfit…</AppButton
              >
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Doing</summary>
            <div class="studio-group__body">
              <AppTextarea
                v-model="selectedPerson.doing"
                :rows="2"
                placeholder="hails the taxi, laughing"
                @update:model-value="saveSoon(['cast'])"
              />
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Pose</summary>
            <div class="studio-group__body">
              <AppTextarea
                v-model="selectedPerson.pose"
                :rows="2"
                placeholder="on her toes, right arm stretched high, turned ¾ to the left"
                @update:model-value="saveSoon(['cast'])"
              />
              <p class="studio-hint">
                How the body is placed, in words. Turned ¾ also picks the outfit's ¾ angle.
              </p>
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Brings</summary>
            <div class="studio-group__body">
              <Segmented
                v-model="selectedPerson.brings"
                full
                :options="BRINGS"
                aria-label="What of this person goes to the engine"
                @update:model-value="save(['cast'])"
              />
              <p class="studio-hint">{{ bringsHint }}</p>
            </div>
          </details>
          <AppButton variant="ghost" size="sm" icon-left="account-remove-outline" @click="removeSelected"
            >Take out of the scene</AppButton
          >
        </template>

        <!-- A prop -->
        <template v-else-if="selectedProp">
          <details class="studio-group" open>
            <summary>State</summary>
            <div class="studio-group__body">
              <AppTextarea
                v-model="selectedProp.state"
                :rows="2"
                placeholder="open, tilted back, rain running off the edge"
                @update:model-value="saveSoon(['props'])"
              />
              <p class="studio-hint">What the prop is doing, in words, like a person's pose.</p>
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Held by</summary>
            <div class="studio-group__body">
              <AppSelect
                :model-value="optionValue(selectedProp.held_by)"
                label="Held by"
                hide-label
                :options="heldByOptions"
                data-testid="scene-held-by"
                @update:model-value="
                  selectedProp.held_by = fromOption($event);
                  save(['props']);
                "
              />
            </div>
          </details>
          <AppButton variant="ghost" size="sm" icon-left="close" @click="removeSelected"
            >Take out of the scene</AppButton
          >
        </template>

        <!-- The location: what it is doing -->
        <template v-else>
          <details class="studio-group" open>
            <summary>Location</summary>
            <div class="studio-group__body">
              <AppSelect
                :model-value="optionValue(draft.location_set_id)"
                label="Location"
                hide-label
                :options="locationOptions"
                data-testid="scene-location"
                @update:model-value="
                  draft.location_set_id = fromOption($event);
                  save(['location_set_id']);
                "
              />
            </div>
          </details>
          <details class="studio-group" open>
            <summary>What it is doing</summary>
            <div class="studio-group__body">
              <AppInput v-model="draft.setting.weather" label="Weather" placeholder="heavy rain" @blur="save(['setting'])" />
              <AppInput v-model="draft.setting.time" label="Time" placeholder="night" @blur="save(['setting'])" />
              <AppInput
                v-model="draft.setting.happening"
                label="Happening"
                placeholder="a taxi pulling up, steam from a grate"
                @blur="save(['setting'])"
              />
              <AppInput
                v-model="draft.setting.light"
                label="Light on the cast"
                placeholder="pink neon from the left"
                @blur="save(['setting'])"
              />
            </div>
          </details>
        </template>

        <details class="studio-group" open>
          <summary>Shoot</summary>
          <div class="studio-group__body">
            <AppSelect
              :model-value="stillWorkflow ?? ''"
              label="Stills with"
              :options="stillOptions"
              placeholder="Pick a workflow"
              data-testid="scene-still-workflow"
              @update:model-value="stillWorkflow = $event || null"
            />
            <div class="scene-size">
              <AppSelect
                :model-value="draft.camera.aspect ?? ''"
                label="Frame"
                :options="aspectOptions"
                data-testid="scene-aspect"
                @update:model-value="
                  draft.camera.aspect = $event || null;
                  save(['camera']);
                "
              />
              <AppSelect
                :model-value="optionValue(draft.camera.megapixels)"
                label="Size"
                :options="sizeOptions"
                data-testid="scene-megapixels"
                @update:model-value="
                  draft.camera.megapixels = fromOption($event);
                  save(['camera']);
                "
              />
            </div>
            <p v-if="framePixels" class="studio-hint" data-testid="scene-frame-pixels">
              About {{ framePixels.width }} × {{ framePixels.height }} pixels
            </p>
            <Segmented v-model="count" full :options="COUNTS" aria-label="How many takes" />
            <AppButton
              variant="primary"
              icon-left="camera-iris"
              key-hint="ctrl+enter"
              block
              :disabled="!stillWorkflow || shooting"
              :loading="shooting"
              data-testid="scene-shoot"
              @click="shoot('still')"
              >Shoot {{ count }}</AppButton
            >
            <template v-if="SCENE_CLIPS">
            <AppSelect
              :model-value="clipWorkflow ?? ''"
              label="Clips with"
              :options="clipOptions"
              placeholder="Pick a video workflow"
              data-testid="scene-clip-workflow"
              @update:model-value="clipWorkflow = $event || null"
            />
            <!-- The clip workflow's speed LoRA switch (`prompt.lightning`):
                 on by default whatever the workflow saved. -->
            <label v-if="clipLightning" class="scene-check">
              <input
                v-model="lightning"
                type="checkbox"
                class="scene-check__box"
                data-testid="scene-lightning"
              />
              <v-icon size="14" aria-hidden="true">mdi-lightning-bolt</v-icon>
              Lightning: a few steps with the speed LoRA
            </label>
            <AppButton
              variant="secondary"
              icon-left="movie-open-outline"
              block
              :disabled="!clipWorkflow || shooting"
              data-testid="scene-clip"
              @click="shoot('clip')"
              >Make a clip of the scene</AppButton
            >
            </template>
            <p v-if="shootError" class="studio-hint scene-error" role="alert">{{ shootError }}</p>
          </div>
        </details>
        <details class="studio-group">
          <summary>The whole prompt</summary>
          <div class="studio-group__body">
            <p class="studio-hint scene-prompt" data-testid="scene-prompt">{{ shot?.prompt || "…" }}</p>
            <p v-if="shot" class="studio-hint">
              {{ shot.references.length }}
              {{ shot.references.length === 1 ? "picture goes" : "pictures go" }} with it.
            </p>
          </div>
        </details>
        <AppButton variant="ghost" size="sm" icon-left="delete-outline" @click="removeScene"
          >Delete the scene</AppButton
        >
      </div>
    </aside>
    <Teleport to="body">
      <div
        v-if="takeMenu"
        ref="takeMenuEl"
        class="ctx-menu studio-ctx-menu"
        role="menu"
        tabindex="-1"
        :style="{ left: `${takeMenu.x}px`, top: `${takeMenu.y}px` }"
        data-testid="scene-takes-menu"
        @contextmenu.prevent
        @mousedown.stop
        @keydown="onTakeMenuKey"
      >
        <button
          v-for="verb in takeVerbs.filter((v) => !v.danger)"
          :key="verb.key"
          type="button"
          role="menuitem"
          class="ctx-item"
          :data-verb="verb.key"
          :disabled="!!verb.reason"
          @click="runTakeMenu(verb.key)"
        >
          <v-icon class="ctx-icon" aria-hidden="true">mdi-{{ verb.icon }}</v-icon>
          <span class="ctx-label-text">{{ verb.reason || verb.label }}</span>
        </button>
        <div class="ctx-sep" role="separator"></div>
        <button
          type="button"
          role="menuitem"
          class="ctx-item ctx-item--danger"
          data-verb="delete"
          @click="runTakeMenu('delete')"
        >
          <v-icon class="ctx-icon" aria-hidden="true">mdi-delete-outline</v-icon>
          <span class="ctx-label-text">Delete</span>
          <span class="ctx-shortcut" aria-hidden="true">Del</span>
        </button>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
/**
 * A scene's lightbox (#2819): blocking on the picture. The location's view is
 * the stage, each person and prop a box on it; the inspector shows only the
 * selection, in groups that fold, so it still works with four or more people.
 * Its takes, stills and clips, are listed in the sidebar under the scene
 * (`store.sceneTakes`) and selected there as a picture grid's pictures are
 * (`store.selectedTakes`): one selected shows on the stage, the pill and the
 * menu act on them all, and selecting a person or prop puts them away. Shoot writes the shot
 * (`POST /studio/scenes/{id}/shot`), runs the chosen workflow with it and
 * hands the runs to the scene, which files their pictures as takes.
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { VIcon } from "vuetify/components";
import AppButton from "../widgets/AppButton.vue";
import AppInput from "../widgets/AppInput.vue";
import AppSelect from "../widgets/AppSelect.vue";
import AppTextarea from "../widgets/AppTextarea.vue";
import FavouriteHeart from "../widgets/FavouriteHeart.vue";
import Segmented from "../widgets/Segmented.vue";
import { deletePictures, pictureMediaUrl, pictureThumbnailUrl } from "../../api/pictures";
import StudioSelectionBar from "../panels/StudioSelectionBar.vue";
import { onMenuKeydown } from "../../utils/menuKeyboard";
import {
  deleteScene,
  followSceneRuns,
  getScene,
  patchScene,
  removeTake,
  setStudioFavourite,
  writeShot,
} from "../../api/studio";
import {
  listWorkflowCards,
  preflightWorkflowRun,
  runWorkflowCard,
} from "../../api/workflows";
import { useConfirm } from "../../composables/useConfirm";
import {
  SCENE_CLIPS,
  isSceneClipCandidate,
  isSceneStillWorkflow,
  isSceneWorkflow,
  sceneWorkflowRank,
} from "../../utils/studioWorkflows";
import { useOpenInLightbox } from "../../composables/useOpenInLightbox";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useStudioStore } from "../../stores/useStudioStore";
import { errorMessage } from "../../utils/apiError";
import { runKey } from "../../utils/gpuMemory";
import {
  LOCATION_VIEWS,
  STUDIO_KINDS,
  fromOption,
  kindStyle,
  optionValue,
} from "../../utils/studioKinds";

const props = defineProps({
  sceneId: { type: Number, required: true },
  scenes: { type: Array, default: () => [] },
  backLabel: { type: String, default: "Back" },
  /** Open with the name ready to rename (a sidebar row's Rename…). */
  rename: { type: Boolean, default: false },
});
const emit = defineEmits(["close", "go", "changed", "item-sheets", "renaming"]);

const store = useStudioStore();
const noticeStore = useNoticeStore();

// The name is a field already: Rename… focuses it with the name selected.
const nameEl = ref(null);
watch(
  () => props.rename && !!nameEl.value,
  (ready) => {
    if (!ready) return;
    nameEl.value.focus();
    nameEl.value.select();
    emit("renaming");
  },
  { immediate: true },
);
const { confirm } = useConfirm();
// A double-click on a take opens it in the Lightbox; Esc or Back comes here.
const openInLightbox = useOpenInLightbox();

const SHOTS = [
  { id: "wide", label: "Wide" },
  { id: "medium", label: "Medium" },
  { id: "close", label: "Close" },
];
const BRINGS = [
  { id: "text", label: "Words" },
  { id: "lora", label: "LoRA" },
  { id: "refs", label: "Pictures" },
];
const COUNTS = [1, 2, 4].map((n) => ({ id: n, label: String(n) }));
const POLL_MS = 3000;

const scene = ref(null);
const draft = ref(null);
const loadError = ref("");
const selection = ref(null);
const shot = ref(null);
const shooting = ref(false);
const shootError = ref("");
const count = ref(2);
const stageEl = ref(null);
let alive = true;
let pollTimer = null;
let saveTimer = null;
let pendingFields = new Set();
// The drag in progress lets go of the window when the lightbox closes under it.
let stopDrag = null;

const index = computed(() => props.scenes.findIndex((s) => s.id === props.sceneId));
function step(delta) {
  const next = props.scenes[index.value + delta];
  if (next) emit("go", "scene", next.id);
}

function toDraft(body) {
  return {
    name: body.name,
    location_set_id: body.location_set_id,
    camera: { shot: "medium", view: 0, ...(body.camera || {}) },
    setting: { weather: "", time: "", happening: "", light: "", ...(body.setting || {}) },
    cast: (body.cast || []).map((m) => ({ ...m })),
    props: (body.props || []).map((p) => ({ ...p })),
  };
}

async function load({ keepDraft = false } = {}) {
  try {
    const body = await getScene(props.sceneId);
    if (!alive) return;
    const hadRuns = scene.value?.runs?.length ?? 0;
    scene.value = body;
    if (!keepDraft || !draft.value) draft.value = toDraft(body);
    loadError.value = "";
    for (const run of body.ended || []) {
      if (run.status === "failed") {
        noticeStore.error(`A take of ${body.name} failed. ${run.message || ""}`.trim(), {
          key: `studio-run-${run.key}`,
        });
      } else if (run.status === "lost") {
        noticeStore.warning(
          `A take of ${body.name} was still drawing when PixlStash restarted; its pictures, if any, are in the library but not in the scene.`,
          { key: `studio-run-${run.key}` },
        );
      }
    }
    if ((body.ended || []).length || hadRuns !== body.runs.length) emit("changed");
    schedulePoll();
  } catch (e) {
    if (!alive) return;
    loadError.value = `Couldn't read the scene. ${errorMessage(e, "Please try again.")}`;
    // One failed read must not stop following the shoots still drawing.
    schedulePoll();
    // A first read that failed has no scene to poll from: try it again,
    // unless the server refused it (the scene is gone).
    if (!scene.value && !(e?.response?.status < 500)) {
      pollTimer = setTimeout(() => load(), POLL_MS);
    }
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  if (alive && scene.value?.runs?.length) {
    pollTimer = setTimeout(() => load({ keepDraft: true }), POLL_MS);
  }
}

/** Write the fields changed; the answer is the scene, the draft stays. */
async function save(fields) {
  for (const f of fields) pendingFields.add(f);
  clearTimeout(saveTimer);
  const sending = [...pendingFields];
  pendingFields = new Set();
  if (!draft.value || !sending.length) return;
  const body = {};
  for (const f of sending) {
    if (f === "name") {
      const name = draft.value.name.trim();
      if (!name) {
        draft.value.name = scene.value.name;
        continue;
      }
      body.name = name;
    } else {
      body[f] = draft.value[f];
    }
  }
  if (!Object.keys(body).length) return;
  try {
    const answer = await patchScene(props.sceneId, body);
    if (!alive) return;
    scene.value = { ...scene.value, ...answer };
    // A cast change can put a prop down: take the props back.
    if (body.cast && !body.props) draft.value.props = answer.props.map((p) => ({ ...p }));
    emit("changed");
    refreshShot();
  } catch (e) {
    noticeStore.error(`Couldn't save the scene. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-scene-save",
    });
  }
}

function saveSoon(fields) {
  for (const f of fields) pendingFields.add(f);
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => save([]), 600);
}

// ── who and what ──────────────────────────────────────────────────────────
const location = computed(() =>
  draft.value?.location_set_id != null
    ? store.byKey.get(`location:${draft.value.location_set_id}`) || null
    : null,
);
const stageUrl = computed(() => {
  const ids = location.value?.picture_ids || [];
  const id = ids[draft.value?.camera.view ?? 0] ?? ids[0];
  return id ? pictureThumbnailUrl(id) : "";
});
// The stage's shape is its picture's, "w / h", once the picture has loaded:
// the shot is drawn at the location's own shape, so a box must be a share of
// that frame and not of a crop of it. Until then (or with no picture) 5:3.
const stageAspect = ref("");
watch(stageUrl, () => {
  stageAspect.value = "";
});
function onStageLoad(event) {
  const { naturalWidth: w, naturalHeight: h } = event.target;
  stageAspect.value = w > 0 && h > 0 ? `${w} / ${h}` : "";
}

// ── The frame: its shape and its size ─────────────────────────────────────
// A chosen shape crops the location's picture from its centre, on the stage
// as in the shot (the run crops picture 1 the same way), so a box stays a
// share of the frame the shot is drawn in.
const ASPECTS = ["1:1", "4:3", "3:2", "16:9", "21:9", "3:4", "2:3", "9:16"];
const MEGAPIXELS = [1, 2, 4, 8, 16];
const ratioOf = (aspect) => {
  const [w, h] = String(aspect).split(/[:/]/).map((v) => Number(v.trim()));
  return w > 0 && h > 0 ? w / h : null;
};
const stageShape = computed(() =>
  draft.value?.camera.aspect ? draft.value.camera.aspect.replace(":", " / ") : stageAspect.value,
);
const locationRatio = computed(() => ratioOf(stageAspect.value));
const aspectOptions = computed(() => [
  {
    label: locationRatio.value
      ? `The location's (${nearestAspect(locationRatio.value)})`
      : "The location's",
    value: "",
  },
  ...ASPECTS.map((a) => ({ label: a, value: a })),
]);
/** The closest named shape to *ratio*, said as "≈ 16:9" when not exact. */
function nearestAspect(ratio) {
  const best = ASPECTS.reduce((a, b) => (Math.abs(ratioOf(b) - ratio) < Math.abs(ratioOf(a) - ratio) ? b : a));
  return Math.abs(ratioOf(best) - ratio) < 0.01 ? best : `≈ ${best}`;
}
const sizeOptions = computed(() => [
  {
    label: ownMegapixels.value ? `The workflow's (${ownMegapixels.value} MP)` : "The workflow's",
    value: "",
  },
  ...MEGAPIXELS.map((mp) => ({ label: `${mp} MP`, value: String(mp) })),
]);
/** About how many pixels the frame is, when its shape and size are known. */
const framePixels = computed(() => {
  const ratio = draft.value?.camera.aspect ? ratioOf(draft.value.camera.aspect) : locationRatio.value;
  const mp = draft.value?.camera.megapixels ?? ownMegapixels.value;
  if (!ratio || !mp) return null;
  const area = mp * 1024 * 1024;
  const width = Math.round(Math.sqrt(area * ratio) / 32) * 32;
  return { width, height: Math.round(area / width / 32) * 32 };
});
const viewOptions = computed(() =>
  LOCATION_VIEWS.map((label, i) => ({
    label: `Seen from: ${label}`,
    value: String(i),
    disabled: i >= (location.value?.picture_ids.length ?? 0),
  })),
);
const locationOptions = computed(() => [
  { label: "No location", value: "" },
  ...store.overview.locations.map((l) => ({ label: l.name, value: String(l.id) })),
]);
const settingWords = computed(() =>
  draft.value
    ? [draft.value.setting.weather, draft.value.setting.time].filter((w) => w?.trim()).join(" · ")
    : "",
);

const personName = (id) => store.byKey.get(`cast:${id}`)?.name ?? "Someone not in this project";
const outfitName = (id) => (id != null ? store.byKey.get(`outfit:${id}`)?.name ?? "" : "");
const propName = (id) => store.byKey.get(`prop:${id}`)?.name ?? "A prop not in this project";

function wardrobeOptions(characterId) {
  return [
    { label: "Their own clothes", value: "" },
    ...store.overview.outfits
      .filter((o) => o.character_id === characterId)
      .map((o) => ({ label: o.name, value: String(o.id) })),
  ];
}

// The first row is what the closed field reads; it cannot be picked.
const addPersonOptions = computed(() => {
  const inScene = new Set(draft.value?.cast.map((m) => m.character_id));
  return [
    { label: "Add a person…", value: "", disabled: true },
    ...store.overview.cast
      .filter((c) => !inScene.has(c.id))
      .map((c) => ({ label: c.name, value: String(c.id) })),
  ];
});
const addPropOptions = computed(() => [
  { label: store.overview.props.length ? "Add a prop…" : "No props yet", value: "", disabled: true },
  ...store.overview.props.map((p) => ({ label: p.name, value: String(p.id) })),
]);
const heldByOptions = computed(() => [
  { label: "Nobody", value: "" },
  ...(draft.value?.cast || []).map((m) => ({
    label: personName(m.character_id),
    value: String(m.character_id),
  })),
]);

function addPerson(id) {
  if (id == null) return;
  const n = draft.value.cast.length;
  const x = Math.min(0.78, 0.08 + n * 0.2);
  draft.value.cast.push({
    character_id: id,
    outfit_set_id: fromOption(wardrobeOptions(id)[1]?.value ?? ""),
    doing: "",
    pose: "",
    brings: "refs",
    box: [x, 0.2, 0.18, 0.7],
  });
  selection.value = { type: "person", index: n };
  save(["cast"]);
}

function addProp(id) {
  if (id == null) return;
  draft.value.props.push({ set_id: id, state: "", held_by: null, box: [0.45, 0.6, 0.12, 0.2] });
  selection.value = { type: "prop", index: draft.value.props.length - 1 };
  save(["props"]);
}

function removeSelected() {
  const sel = selection.value;
  if (sel?.type === "person") {
    const [gone] = draft.value.cast.splice(sel.index, 1);
    // What they held is put down: a holder outside the cast is refused.
    for (const prop of draft.value.props) {
      if (prop.held_by === gone.character_id) prop.held_by = null;
    }
    save(["cast", "props"]);
  } else if (sel?.type === "prop") {
    draft.value.props.splice(sel.index, 1);
    save(["props"]);
  }
  selection.value = null;
}

const selectedPerson = computed(() =>
  selection.value?.type === "person" ? draft.value?.cast[selection.value.index] || null : null,
);
const selectedProp = computed(() =>
  selection.value?.type === "prop" ? draft.value?.props[selection.value.index] || null : null,
);
// One take selected in the sidebar shows on the stage.
const shownTake = computed(() =>
  selectedTakes.value.length === 1
    ? scene.value?.takes.find((t) => t.picture_id === selectedTakes.value[0]) || null
    : null,
);

// The sidebar lists what this lightbox last read. A take picked there and a
// person or prop picked here put each other away.
watch(scene, (body) => {
  if (body) store.sceneTakes = { sceneId: props.sceneId, takes: body.takes, runs: body.runs };
});
watch(selection, (sel) => {
  if (sel) selectedTakes.value = [];
});
watch(
  () => store.selectedTakes,
  (ids) => {
    if (ids.length) selection.value = null;
  },
);

const bringsHint = computed(
  () =>
    ({
      text: "Only their description: the engine draws someone who fits it.",
      lora: "Their LoRA, added to the run. Two people's LoRAs in one run can blend them.",
      refs: "Their reference picture goes in with the shot, if the workflow takes pictures.",
    })[selectedPerson.value?.brings || "refs"],
);

const inspectorTitle = computed(() => {
  if (selectedPerson.value) return `${personName(selectedPerson.value.character_id)} in ${scene.value?.name}`;
  if (selectedProp.value) return `${propName(selectedProp.value.set_id)} in ${scene.value?.name}`;
  return location.value ? `${location.value.name} · ${scene.value?.name}` : scene.value?.name;
});
const inspectorKind = computed(() =>
  selectedPerson.value ? "cast" : selectedProp.value ? "prop" : location.value ? "location" : "scene",
);
const inspectorStyle = computed(() => kindStyle(inspectorKind.value));
const inspectorIcon = computed(() => STUDIO_KINDS[inspectorKind.value].icon);

function selectLocation() {
  selection.value = null;
}

// ── the marks on the stage ────────────────────────────────────────────────
const marks = computed(() => {
  if (!draft.value) return [];
  const people = draft.value.cast.map((m, i) => ({
    key: `person-${i}`,
    type: "person",
    index: i,
    box: m.box || [0.1 + i * 0.2, 0.2, 0.18, 0.7],
    label: personName(m.character_id),
    words: m.pose || m.doing,
  }));
  const things = draft.value.props.map((p, i) => {
    const holder = p.held_by != null ? draft.value.cast.find((m) => m.character_id === p.held_by) : null;
    const own = p.box || [0.45, 0.6, 0.12, 0.2];
    // A held prop goes where its holder goes: at their hands, its own size.
    const at = holder?.box;
    return {
      key: `prop-${i}`,
      type: "prop",
      index: i,
      held: !!at,
      box: at
        ? [
            clamp(at[0] + at[2] * 0.55, 0, Math.max(0, 1 - own[2])),
            clamp(at[1] + at[3] * 0.25, 0, Math.max(0, 1 - own[3])),
            own[2],
            own[3],
          ]
        : own,
      label: holder ? `${propName(p.set_id)} · held by ${personName(holder.character_id)}` : propName(p.set_id),
      words: p.state,
    };
  });
  return [...people, ...things];
});

const isSelected = (mark) =>
  selection.value?.type === mark.type && selection.value.index === mark.index;

function select(mark) {
  selection.value = { type: mark.type, index: mark.index };
}

function markStyle(mark) {
  const [x, y, w, h] = mark.box;
  return { left: `${x * 100}%`, top: `${y * 100}%`, width: `${w * 100}%`, height: `${h * 100}%` };
}

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

/** Arrows move a box (Shift for a bigger step); Alt and the arrows size it. */
function onMarkKey(event, mark) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    select(mark);
    return;
  }
  const delta = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
  if (!delta) return;
  event.preventDefault();
  select(mark);
  const sizing = event.altKey;
  if (mark.held && !sizing) return;
  const list = mark.type === "person" ? draft.value.cast : draft.value.props;
  const entry = list[mark.index];
  const step = event.shiftKey ? 0.1 : 0.02;
  const [x, y, w, h] = mark.box;
  const [dx, dy] = [delta[0] * step, delta[1] * step];
  entry.box = sizing
    ? [x, y, clamp(w + dx, 0.04, Math.max(0.04, 1 - x)), clamp(h + dy, 0.04, Math.max(0.04, 1 - y))]
    : [clamp(x + dx, 0, Math.max(0, 1 - w)), clamp(y + dy, 0, Math.max(0, 1 - h)), w, h];
  saveSoon([mark.type === "person" ? "cast" : "props"]);
}

function startDrag(event, mark, mode) {
  select(mark);
  // A held prop moves with its holder; only its size is its own.
  if (mark.held && mode === "move") return;
  const rect = stageEl.value?.getBoundingClientRect();
  if (!rect?.width || !rect?.height) return;
  const list = mark.type === "person" ? draft.value.cast : draft.value.props;
  const entry = list[mark.index];
  const start = [...mark.box];
  const x0 = event.clientX;
  const y0 = event.clientY;
  let moved = false;
  const onMove = (e) => {
    const dx = (e.clientX - x0) / rect.width;
    const dy = (e.clientY - y0) / rect.height;
    if (Math.abs(dx) + Math.abs(dy) > 0.002) moved = true;
    const [x, y, w, h] = start;
    entry.box =
      mode === "move"
        ? [clamp(x + dx, 0, Math.max(0, 1 - w)), clamp(y + dy, 0, Math.max(0, 1 - h)), w, h]
        : [x, y, clamp(w + dx, 0.04, Math.max(0.04, 1 - x)), clamp(h + dy, 0.04, Math.max(0.04, 1 - y))];
  };
  const stop = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    stopDrag = null;
  };
  const onUp = () => {
    stop();
    if (moved) save([mark.type === "person" ? "cast" : "props"]);
  };
  stopDrag = stop;
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

// ── the prompt and the shoot ──────────────────────────────────────────────
const cards = ref([]);
const stillWorkflow = ref(readChoice("still"));
const clipWorkflow = ref(readChoice("clip"));

function readChoice(kind) {
  try {
    return localStorage.getItem(`pixlstash:studioWorkflow:${kind}`) || null;
  } catch (e) {
    console.warn("Couldn't read the Studio's workflow choice", kind, e);
    return null;
  }
}
function keepChoice(kind, id) {
  try {
    if (id) localStorage.setItem(`pixlstash:studioWorkflow:${kind}`, id);
  } catch (e) {
    console.warn("Couldn't keep the Studio's workflow choice; it resets on reload", kind, e);
  }
}
watch(stillWorkflow, (id) => keepChoice("still", id));
// The workflow's own size, as its pre-flight reports its canvas.
const ownMegapixels = ref(null);
watch(
  () => stillWorkflow.value,
  async (id) => {
    ownMegapixels.value = null;
    if (!id) return;
    try {
      const check = await preflightWorkflowRun({ workflow_id: id, count: 1, prompt: "a scene" }, { cached: true });
      if (stillWorkflow.value !== id) return;
      const canvas = (check?.groups || []).map((g) => g.canvas).find(Boolean);
      ownMegapixels.value = canvas?.megapixels ?? null;
    } catch (e) {
      console.warn("Couldn't read the workflow's own frame size", id, e);
    }
  },
  { immediate: true },
);
watch(clipWorkflow, (id) => keepChoice("clip", id));
// Whether the clip workflow switches a speed LoRA in, as its pre-flight says;
// the toggle for it starts on.
const clipLightning = ref(false);
const lightning = ref(true);
watch(
  () => clipWorkflow.value,
  async (id) => {
    clipLightning.value = false;
    if (!id || !SCENE_CLIPS) return;
    try {
      const check = await preflightWorkflowRun({ workflow_id: id, count: 1, prompt: "a scene" }, { cached: true });
      if (clipWorkflow.value !== id) return;
      clipLightning.value = (check?.groups || []).some((g) => g.prompt?.lightning);
    } catch (e) {
      console.warn("Couldn't read whether the clip workflow has a Lightning switch", id, e);
    }
  },
  { immediate: true },
);

// Only the workflows that can shoot a scene (utils/studioWorkflows.js).
const stillCards = computed(() =>
  cards.value
    .filter(isSceneStillWorkflow)
    .sort(
      (a, b) =>
        sceneWorkflowRank(b) - sceneWorkflowRank(a) ||
        (b.reference_inputs || 0) - (a.reference_inputs || 0),
    ),
);
const stillOptions = computed(() =>
  stillCards.value.length
    ? stillCards.value.map((c) => ({
        label: isSceneWorkflow(c)
          ? `${c.name} · takes every picture`
          : `${c.name} · ${c.reference_inputs} ${c.reference_inputs === 1 ? "picture" : "pictures"} in`,
        value: c.id,
      }))
    : [{ label: "No workflow here takes reference pictures in", value: "", disabled: true }],
);
// A clip starts from a still: a video workflow that takes a picture, as its
// pre-flight says (a card cannot). Each is asked once.
// true, false, or null where the pre-flight failed: such a workflow stays
// listed, marked as not checked, since it may well take one.
const takesPicture = ref({});
const clipCards = computed(() =>
  cards.value.filter(
    (c) =>
      isSceneClipCandidate(c) && (takesPicture.value[c.id] === true || takesPicture.value[c.id] === null),
  ),
);
const clipOptions = computed(() =>
  clipCards.value.length
    ? clipCards.value.map((c) => ({
        label: takesPicture.value[c.id] === null ? `${c.name} · not checked` : c.name,
        value: c.id,
      }))
    : [{ label: "No video workflow here starts from a picture", value: "", disabled: true }],
);

async function weighClipWorkflows(list) {
  await Promise.all(
    list.filter(isSceneClipCandidate).map(async (card) => {
      try {
        const inputs = await pictureInputs(card.id);
        if (alive) takesPicture.value = { ...takesPicture.value, [card.id]: inputs.length > 0 };
      } catch (e) {
        console.warn("Couldn't ask whether a video workflow takes a picture", card.id, e);
        if (alive) takesPicture.value = { ...takesPicture.value, [card.id]: null };
      }
    }),
  );
}

async function loadCards() {
  try {
    const { cards: list } = await listWorkflowCards();
    if (!alive) return;
    cards.value = list;
    // A choice kept from before that is no longer offered gives way.
    const stills = new Set(stillCards.value.map((c) => c.id));
    if (!stills.has(stillWorkflow.value)) stillWorkflow.value = stillCards.value[0]?.id ?? null;
    if (!SCENE_CLIPS) return;
    await weighClipWorkflows(list);
    if (!alive) return;
    const clips = clipCards.value;
    if (!clips.some((c) => c.id === clipWorkflow.value)) {
      const i2v = clips.find((c) => /image to video/i.test(c.name));
      clipWorkflow.value = i2v?.id ?? clips[0]?.id ?? null;
    }
  } catch (e) {
    console.warn("Couldn't list the workflows for the Studio", e);
  }
}

let shotEpoch = 0;
async function refreshShot() {
  const asked = (shotEpoch += 1);
  try {
    const answer = await writeShot(props.sceneId, { kind: "still" });
    if (alive && asked === shotEpoch) shot.value = answer;
  } catch (e) {
    console.warn("Couldn't write the scene's prompt", props.sceneId, e);
  }
}

/** The workflow's picture inputs a run can fill, as its pre-flight names them. */
async function pictureInputs(workflowId) {
  const check = await preflightWorkflowRun(
    { workflow_id: workflowId, count: 1, prompt: "a scene" },
    { cached: true },
  );
  return (check?.groups || [])
    .flatMap((g) => g.picture_inputs || [])
    .filter((input) => input.mode !== "fixed");
}

/** The run's picture inputs for *references*, in order: one each, then the
 * rest fanned out over the inputs that take more (picture N is the N-th).
 * ponytail: numbering holds for one fanning input, which every scene workflow
 * has; several would need the pre-flight to say how their slots interleave. */
function fillInputs(inputs, references) {
  const fills = inputs.slice(0, references.length).map((input, i) => ({
    slot_label: input.slot_label,
    input_name: input.input_name,
    picture_id: references[i],
  }));
  const rest = references.slice(fills.length);
  for (const [i, fill] of fills.entries()) {
    const more = rest.splice(0, inputs[i].more_pictures || 0);
    if (more.length) fill.more_picture_ids = more;
  }
  return fills;
}

async function shoot(kind, fromPictureId = null) {
  const workflowId = kind === "clip" ? clipWorkflow.value : stillWorkflow.value;
  if (!workflowId || shooting.value) return;
  shooting.value = true;
  shootError.value = "";
  try {
    // Whatever is being typed goes in first.
    await save([]);
    const inputs = await pictureInputs(workflowId);
    if (fromPictureId != null && !inputs.length) {
      throw new Error("That video workflow takes no picture, so it can't start from a still. Pick an image-to-video workflow.");
    }
    // An input that fans out takes more pictures than its one slot. A still
    // through one such input of a MiniMax workflow (its <Picture N> tags)
    // also gets a rough collage of the boxes, built in the run's graph, which
    // MiniMax follows for placement. Krea 2 and MOSS-Image paste a collage in
    // as content instead (tried on the same scene), so they get none.
    const fans =
      kind === "still" &&
      inputs.length === 1 &&
      (inputs[0].more_pictures || 0) > 0 &&
      inputs[0].picture_tag === "<Picture {n}>";
    // A model trained on box lines (Krea 2 BBOX) is told each box as one.
    const grounded = kind === "still" && inputs.some((input) => input.box_lines);
    const written = await writeShot(props.sceneId, {
      kind,
      ...(fromPictureId != null ? { from_picture_id: fromPictureId } : {}),
      max_references: inputs.reduce((n, input) => n + 1 + (input.more_pictures || 0), 0),
      picture_tag: inputs[0]?.picture_tag || "picture {n}",
      ...(fans ? { composition: true } : {}),
      ...(grounded ? { grounded: true } : {}),
    });
    const fills = fillInputs(inputs, written.references);
    if (fans && fills[0] && written.composition?.length) fills[0].composition = written.composition;
    const camera = draft.value.camera;
    const canvas =
      kind === "still" && (camera.aspect || camera.megapixels)
        ? { aspect: camera.aspect ?? null, megapixels: camera.megapixels ?? null }
        : null;
    const answer = await runWorkflowCard({
      workflow_id: workflowId,
      prompt: written.prompt,
      negative: written.negative,
      inputs: fills,
      ...(canvas ? { canvas } : {}),
      ...(kind === "clip" && clipLightning.value ? { lightning: lightning.value } : {}),
      add_loras: written.loras.map((sha256) => ({ sha256, strength_model: 1, strength_clip: 1 })),
      count: kind === "clip" ? 1 : count.value,
      label: `${kind === "clip" ? "Clip" : "Take"} · ${scene.value.name}`,
    });
    const keys = (answer?.prompts || []).map((p) => runKey(p)).filter(Boolean);
    if (!keys.length) {
      throw new Error(answer?.error || "The workflow can't run as it is. Open it from Workflows to see why.");
    }
    await follow(keys.map((key) => ({ key, kind, from_picture_id: fromPictureId })));
  } catch (e) {
    shootError.value = `Couldn't shoot. ${errorMessage(e, "Please try again.")}`;
  } finally {
    shooting.value = false;
  }
}

/** Hand started runs to the scene. They are drawing already, so a failed
 * hand-over is tried again until it lands: the server skips keys it knows. */
async function follow(runs) {
  try {
    const followed = await followSceneRuns(props.sceneId, runs);
    if (!alive) return;
    scene.value = { ...scene.value, ...followed };
    emit("changed");
    schedulePoll();
  } catch (e) {
    if (!alive) return;
    // A refusal (the scene is gone) won't change on a retry; a lost answer may.
    const refused = e?.response?.status < 500;
    noticeStore.error(
      `The shoot started, but the scene couldn't take its runs${refused ? "" : " yet; trying again"}. ${errorMessage(e, "")}`.trim(),
      { key: "studio-scene-follow" },
    );
    if (!refused) setTimeout(() => follow(runs), POLL_MS);
  }
}

// ── The takes' selection ──────────────────────────────────────────────────
// The takes selected in the sidebar's list (StudioSceneTakes), kept in the
// store so the list, the stage, the pill and the menu read one selection.
const selectedTakes = computed({
  get: () => store.selectedTakes,
  set: (ids) => {
    store.selectedTakes = ids;
  },
});

// A take no longer in the scene cannot stay selected; another scene, none.
watch(
  () => scene.value?.takes,
  (takes) => {
    const now = new Set((takes ?? []).map((t) => t.picture_id));
    if (selectedTakes.value.some((id) => !now.has(id))) {
      selectedTakes.value = selectedTakes.value.filter((id) => now.has(id));
    }
  },
);
watch(() => props.sceneId, () => {
  selectedTakes.value = [];
});

// One still selected can be filmed; the pill and the menu say why not.
const takeVerbs = computed(() => {
  const picked = (scene.value?.takes ?? []).filter((t) => selectedTakes.value.includes(t.picture_id));
  const clipReason =
    picked.length !== 1 || picked[0].kind !== "still"
      ? "Make a clip: select one still"
      : !clipWorkflow.value
        ? "No video workflow here starts from a picture"
        : shooting.value
          ? "Make a clip: a shoot is starting"
          : "";
  return [
    ...(SCENE_CLIPS
      ? [{ key: "clip", icon: "movie-open-play-outline", label: "Make a clip from this still", reason: clipReason }]
      : []),
    { key: "drop", icon: "playlist-remove", label: "Take out of the takes: the picture stays in the library" },
    {
      key: "delete",
      icon: "delete-outline",
      label: "Delete: to the Scrapheap, where it can be restored (Del)",
      danger: true,
    },
  ];
});

function takeVerb(key) {
  if (key === "clip") {
    if (SCENE_CLIPS && !takeVerbs.value[0].reason) shoot("clip", selectedTakes.value[0]);
  } else if (key === "drop") dropTakes();
  else if (key === "delete") deleteTakes();
}

/** Take the selected takes out of the scene; the pictures stay in the library. */
async function dropTakes() {
  const ids = [...selectedTakes.value];
  const failed = [];
  for (const id of ids) {
    try {
      const answer = await removeTake(props.sceneId, id);
      scene.value = { ...scene.value, ...answer };
    } catch (e) {
      console.warn("Couldn't take a take out of the scene", props.sceneId, id, e);
      failed.push(id);
    }
  }
  selectedTakes.value = failed;
  emit("changed");
  if (failed.length) {
    noticeStore.error(`Couldn't take ${failed.length} of the takes out.`, { key: "studio-take-remove" });
  }
}

/** Delete the selected takes, after asking: to the Scrapheap, where they can be restored. */
let takesDeleteAsked = false;
async function deleteTakes() {
  const ids = [...selectedTakes.value];
  // One ask at a time: a held Delete repeats its keydown while the dialog is up.
  if (!ids.length || takesDeleteAsked) return;
  takesDeleteAsked = true;
  try {
    const ok = await confirm({
      title: ids.length === 1 ? "Delete this take?" : `Delete ${ids.length} takes?`,
      message: "They go to the Scrapheap, where they can be restored.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    // Cleared before the request, and put back if the delete fails.
    selectedTakes.value = [];
    try {
      await deletePictures(ids);
      await load();
      emit("changed");
    } catch (e) {
      console.warn("Couldn't delete the takes", props.sceneId, ids, e);
      selectedTakes.value = ids;
      noticeStore.error(`Couldn't delete the takes. ${errorMessage(e, "Please try again.")}`, {
        key: "studio-take-delete",
      });
    }
  } finally {
    takesDeleteAsked = false;
  }
}

// ── Their menu ────────────────────────────────────────────────────────────
const takeMenu = ref(null); // { x, y }
const takeMenuEl = ref(null);
let takeMenuTrigger = null;

// A right-click on a take in the sidebar asks for the menu here, where its
// verbs run.
watch(
  () => store.takeMenuRequest,
  (asked) => {
    if (!asked) return;
    // Another scene's request is not this one's to show: it is dropped here.
    store.takeMenuRequest = null;
    if (asked.sceneId !== props.sceneId) return;
    openTakeMenu(asked.pictureId, asked);
  },
);

/** *at* is the right-click: its `clientX`, `clientY` and the take it hit. */
async function openTakeMenu(pictureId, at) {
  if (!selectedTakes.value.includes(pictureId)) selectedTakes.value = [pictureId];
  takeMenuTrigger = at.currentTarget ?? null;
  const opened = { x: at.clientX, y: at.clientY };
  takeMenu.value = opened;
  // Kept inside the window by its own drawn size, as the card menu is.
  await nextTick();
  // Closed during the wait (Esc, an outside press): it stays closed.
  if (takeMenu.value !== opened) return;
  const w = takeMenuEl.value?.offsetWidth ?? 0;
  const h = takeMenuEl.value?.offsetHeight ?? 0;
  takeMenu.value = {
    x: Math.max(8, Math.min(at.clientX, window.innerWidth - w - 8)),
    y: Math.max(8, Math.min(at.clientY, window.innerHeight - h - 8)),
  };
  takeMenuEl.value?.querySelector(".ctx-item:not([disabled])")?.focus();
}

function closeTakeMenu({ refocus = false } = {}) {
  if (!takeMenu.value) return;
  takeMenu.value = null;
  if (refocus) takeMenuTrigger?.focus?.();
  takeMenuTrigger = null;
}

function runTakeMenu(key) {
  closeTakeMenu({ refocus: true });
  takeVerb(key);
}

// Tab leaves the menu for the take it was opened on, as the card menu's.
function onTakeMenuKey(event) {
  if (event.key === "Tab") {
    event.preventDefault();
    closeTakeMenu({ refocus: true });
    return;
  }
  onMenuKeydown(event);
}

function onOutside() {
  closeTakeMenu({ refocus: true });
}

// The sidebar's row menu stars it too, and the Studio reads it again.
watch(
  () => store.byKey.get(`scene:${props.sceneId}`)?.favourite,
  (favourite) => {
    if (scene.value && favourite !== undefined && favourite !== scene.value.favourite) {
      scene.value = { ...scene.value, favourite };
    }
  },
);

async function toggleFavourite() {
  try {
    await setStudioFavourite("scene", props.sceneId, !scene.value.favourite);
    scene.value = { ...scene.value, favourite: !scene.value.favourite };
    emit("changed");
  } catch (e) {
    noticeStore.error(`Couldn't change the favourite. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-favourite",
    });
  }
}

async function removeScene() {
  const ok = await confirm({
    title: "Delete this scene?",
    message: `“${scene.value?.name}” and its cast, props and setting go. Its takes stay in the library.`,
    confirmLabel: "Delete",
    danger: true,
  });
  if (!ok) return;
  try {
    await deleteScene(props.sceneId);
    emit("changed");
    emit("close");
  } catch (e) {
    noticeStore.error(`Couldn't delete the scene. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-scene-delete",
    });
  }
}

function drawOutfit(characterId) {
  emit("item-sheets", { kind: "outfit", character: { id: characterId, name: personName(characterId) } });
}

// Esc is taken in the capture phase, before the app's own Esc handler on
// window: a press that closes the take menu or clears a selection goes no
// further. An Esc that clears nothing falls through to onKey, which closes
// the scene.
function onEscape(event) {
  if (event.key !== "Escape" || event.defaultPrevented) return;
  if (event.target?.closest?.("input, textarea, [role=dialog], [role=listbox]")) return;
  if (takeMenu.value) {
    event.preventDefault();
    event.stopImmediatePropagation();
    closeTakeMenu({ refocus: true });
  } else if (selectedTakes.value.length) {
    event.preventDefault();
    event.stopImmediatePropagation();
    selectedTakes.value = [];
  } else if (selection.value) {
    event.preventDefault();
    event.stopImmediatePropagation();
    selection.value = null;
  }
}

function onKey(event) {
  if (event.defaultPrevented) return;
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    shoot("still");
    return;
  }
  if (event.target?.closest?.("input, textarea, [role=dialog], [role=listbox]")) return;
  // With the menu open its keys are its own.
  if (takeMenu.value) return;
  if ((event.key === "Delete" || event.key === "Backspace") && selectedTakes.value.length) {
    deleteTakes();
    return;
  }
  if (event.key === "Escape") emit("close");
}

onMounted(async () => {
  window.addEventListener("keydown", onEscape, true);
  window.addEventListener("keydown", onKey);
  document.addEventListener("mousedown", onOutside);
  await load();
  refreshShot();
  loadCards();
});
onBeforeUnmount(() => {
  alive = false;
  stopDrag?.();
  clearTimeout(pollTimer);
  if (saveTimer) {
    clearTimeout(saveTimer);
    save([]);
  }
  window.removeEventListener("keydown", onEscape, true);
  window.removeEventListener("keydown", onKey);
  document.removeEventListener("mousedown", onOutside);
  if (store.sceneTakes?.sceneId === props.sceneId) {
    store.sceneTakes = null;
    store.selectedTakes = [];
  }
});
</script>

<style scoped src="./Studio.css"></style>
<style scoped>
.scene-name {
  min-width: 0;
  flex: 0 1 280px;
  height: var(--control-h-sm);
  padding: 0 var(--space-2);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--text-lg);
  font-weight: var(--weight-semibold);
}

.scene-name:hover,
.scene-name:focus {
  border-color: rgb(var(--v-theme-divider));
}

.scene-name:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
}

.scene-view {
  width: 170px;
}

.scene-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4) var(--space-5);
  overflow-y: auto;
}

.scene-stage-wrap {
  position: relative;
  flex: 1;
  min-height: 240px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.scene-stage {
  position: relative;
  width: 100%;
  max-height: 100%;
  aspect-ratio: 5 / 3;
  border-radius: var(--radius-md);
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  touch-action: none;
  user-select: none;
}

.scene-stage--empty {
  border: 1px dashed rgba(var(--v-theme-on-surface), 0.35);
  display: flex;
  align-items: center;
  justify-content: center;
}

.scene-stage__bg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  pointer-events: none;
}

.scene-stage__hint {
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: var(--text-sm);
}

/* A box is hue-free until it is selected: selection is olive, whatever the
   category; the category shows on its tag. */
.scene-mark {
  position: absolute;
  border-radius: var(--radius-sm);
  box-shadow: 0 0 0 2px rgba(var(--v-theme-on-surface), 0.6);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-1);
  padding: var(--space-2);
  cursor: grab;
}

.scene-mark:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
}

.scene-mark--on {
  box-shadow: 0 0 0 2px var(--active-bar);
  background: var(--active-wash);
}

.scene-mark__tag,
.scene-envchip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h-sm);
  max-width: 100%;
  padding: 0 var(--space-3) 0 var(--space-1);
  border-radius: var(--radius-pill);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-secondary));
  font-size: var(--text-2xs);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.scene-mark__words {
  max-width: 100%;
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--scrim-photo);
  color: rgb(var(--v-theme-on-secondary));
  font-size: var(--text-2xs);
  line-height: var(--leading-snug);
  text-align: center;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.scene-mark__handle {
  position: absolute;
  right: calc(-1 * var(--space-2));
  bottom: calc(-1 * var(--space-2));
  width: var(--space-3);
  height: var(--space-3);
  border-radius: var(--radius-sm);
  background: var(--active-bar);
  cursor: nwse-resize;
}

.scene-envchip {
  position: absolute;
  left: var(--space-3);
  top: var(--space-3);
  border: 1px dashed rgba(var(--v-theme-on-secondary), 0.5);
  cursor: pointer;
  font: inherit;
  font-size: var(--text-2xs);
}

.scene-envchip--on {
  border: 1px solid var(--active-bar);
}

.scene-castbar {
  flex: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}

.scene-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
  padding: 0 var(--space-3) 0 var(--space-2);
  border: 1px solid rgb(var(--v-theme-divider));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  color: inherit;
  font: inherit;
  font-size: var(--text-sm);
  cursor: pointer;
}

.scene-chip--on {
  background: var(--active-wash);
  border-color: var(--active-bar);
}

.scene-add {
  width: 160px;
}

.scene-size {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-3);
}

.scene-inspector-title {
  overflow: hidden;
  text-overflow: ellipsis;
}

.scene-prompt {
  color: rgb(var(--v-theme-on-surface));
  white-space: pre-wrap;
}

.scene-error {
  color: rgb(var(--v-theme-error));
}

.scene-check {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  cursor: pointer;
}

.scene-check__box {
  width: 16px;
  height: 16px;
  margin-right: var(--space-2);
  accent-color: rgb(var(--v-theme-primary));
  cursor: pointer;
}
</style>
