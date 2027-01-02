<template>
  <AppDialog
    :open="open"
    :title="isNew ? 'New location' : `More angles of ${location?.name ?? 'the location'}`"
    :subtitle="
      isNew
        ? 'Choose a picture to use on its own or to generate more views.'
        : 'Generate new views from a picture of this location.'
    "
    size="2xl"
    :persistent="zoomedId != null || (working && phase === 'pick')"
    @close="close"
  >
    <div class="la" data-testid="location-angles">
      <template v-if="phase === 'place'">
        <AppInput v-model="name" label="Name" placeholder="New location" data-testid="la-name" />
        <section class="la-section">
          <FieldLabel>Style</FieldLabel>
          <Segmented v-model="style" aria-label="Style" :options="STYLES" data-testid="la-style" />
        </section>
        <section class="la-section">
          <FieldLabel>Size</FieldLabel>
          <Segmented v-model="megapixels" aria-label="Size" :options="SIZES" data-testid="la-size" />
        </section>
        <RecentInput
          v-if="style === 'custom'"
          v-model="customStyle"
          label="Custom style"
          :placeholder="CUSTOM_STYLE_EXAMPLE"
          :options="customStyles"
          data-testid="la-custom-style"
        />
        <AppTextarea
          v-model="description"
          label="Location description"
          :rows="5"
          placeholder="A sunny lecture hall with rows of wooden desks and a green chalkboard."
          data-testid="la-description"
        />
        <div v-if="llm" class="la-prompt-tools">
          <AppButton
            size="sm"
            :icon-left="embellishing ? 'stop' : 'auto-fix'"
            :disabled="!embellishing && !description.trim()"
            :tooltip="embellishing ? 'Stop the rewrite. The place stays as you wrote it.' : llmTip"
            data-testid="la-embellish"
            @click="embellishing ? abortEmbellish() : embellish()"
            >{{ embellishing ? "Abort" : "Embellish" }}</AppButton
          >
        </div>
        <p class="la-hint">
          You’ll get {{ WIDE_COUNT }} wide shots to choose from. Each shows the location
          in daylight with no people.
        </p>
        <section class="la-section">
          <FieldLabel>Prompt preview</FieldLabel>
          <p class="la-prompt" data-testid="la-prompt">
            {{ widePrompt || "Describe the location to preview the prompt." }}
          </p>
        </section>
      </template>

      <template v-else-if="phase === 'describe'">
        <section class="la-section">
          <FieldLabel>{{ isNew ? "Choose a starting picture" : "From these pictures" }}</FieldLabel>
          <div
            class="la-sources"
            :role="isNew ? 'radiogroup' : 'group'"
            :aria-label="isNew ? 'Choose a starting picture' : 'Starting and ending pictures'"
          >
            <div v-for="(pid, i) in sources" :key="pid" class="la-tile">
              <button
                type="button"
                :role="isNew ? 'radio' : 'checkbox'"
                class="la-source"
                :class="{ 'la-source--on': source === pid || lastSource === pid }"
                :aria-checked="source === pid || lastSource === pid ? 'true' : 'false'"
                :aria-label="`Picture ${i + 1}${source === pid ? ', the start' : lastSource === pid ? ', the end' : ''}`"
                :aria-keyshortcuts="'Z'"
                :data-testid="`la-source-${i}`"
                @click="pickSource(pid, $event)"
                @dblclick="openZoom(pid)"
                @wheel="onTileWheel($event, pid)"
                @keydown.z.exact="openZoom(pid)"
              >
                <img :src="pictureThumbnailUrl(pid)" alt="" />
                <span v-if="source === pid && !lastSource" class="la-source__ck" aria-hidden="true"
                  ><v-icon size="14">mdi-check</v-icon></span
                >
                <span v-else-if="source === pid" class="la-source__end" aria-hidden="true">Start</span>
                <span v-else-if="lastSource === pid" class="la-source__end" aria-hidden="true">End</span>
              </button>
              <!-- Zoom has its own control: a click on the picture chooses it. -->
              <button
                type="button"
                class="la-mag"
                :data-source="pid"
                :aria-label="`Zoom in on picture ${i + 1}`"
                data-testid="la-zoom-open"
                @click="openZoom(pid)"
              >
                <v-icon size="16">mdi-magnify-plus-outline</v-icon>
              </button>
            </div>
          </div>
        </section>
        <p
          v-if="isNew && candidates.length < WIDE_COUNT"
          class="la-hint"
          data-testid="la-wide-short"
        >
          {{ candidates.length }} of the {{ WIDE_COUNT }} wide shots were generated.
          Try again below for more options.
        </p>
        <details v-if="isNew" class="la-redo" data-testid="la-redo">
          <summary>Edit the description and try again</summary>
          <AppTextarea
            v-model="description"
            label="Location description"
            :rows="5"
            data-testid="la-description-again"
          />
          <section class="la-section">
            <FieldLabel>Prompt preview</FieldLabel>
            <p class="la-prompt" data-testid="la-prompt-again">{{ widePrompt }}</p>
          </section>
          <section class="la-section">
            <FieldLabel>Size</FieldLabel>
            <Segmented v-model="megapixels" aria-label="Size" :options="SIZES" data-testid="la-size-again" />
          </section>
          <div class="la-prompt-tools">
            <AppButton
              v-if="llm"
              size="sm"
              :icon-left="embellishing ? 'stop' : 'auto-fix'"
              :disabled="!embellishing && !description.trim()"
              :tooltip="embellishing ? 'Stop the rewrite. The place stays as you wrote it.' : llmTip"
              data-testid="la-embellish-again"
              @click="embellishing ? abortEmbellish() : embellish()"
              >{{ embellishing ? "Abort" : "Embellish" }}</AppButton
            >
            <AppButton
              size="sm"
              icon-left="refresh"
              :disabled="!description.trim() || embellishing"
              data-testid="la-wide-again"
              @click="drawWide"
              >Generate {{ WIDE_COUNT }} new pictures</AppButton
            >
          </div>
        </details>
        <section class="la-section">
          <FieldLabel>Drawn with</FieldLabel>
          <Segmented v-model="model" aria-label="Drawn with" :options="MODELS" data-testid="la-model" />
          <p class="la-hint">{{ MODEL_HINTS[model] }}</p>
        </section>
        <section v-if="model === 'qwen'" class="la-section">
          <FieldLabel>New views</FieldLabel>
          <Segmented v-model="turnSide" aria-label="Which way to turn" :options="TURN_OPTIONS" data-testid="la-turn" />
          <p class="la-hint">
            The camera turns {{ TURN_DEGREES }}° where it stands. What the picture shows is
            kept; Qwen-Image 2.1 draws only what comes into view.
          </p>
        </section>
        <template v-else>
        <p v-if="!isNew && sources.length > 1" class="la-hint" data-testid="la-sources-hint">
          Choose a starting picture. Ctrl+click a second picture to end the video
          with it. The new views appear between the two pictures.
        </p>
        <AppTextarea
          v-model="layout"
          label="Layout for all views (optional)"
          :rows="3"
          placeholder="The chalkboard is on the far wall. The windows are on the left and the door is on the right."
        />
        <p class="la-hint">
          Describe where key features are in the starting picture. This helps keep
          them in the same place as the camera angle changes.
        </p>
        <section class="la-section">
          <div class="la-count-row">
            <FieldLabel>New views</FieldLabel>
            <Segmented
              :model-value="shots.length"
              :options="COUNT_OPTIONS"
              aria-label="How many new views"
              data-testid="la-view-count"
              @update:model-value="setViewCount"
            />
            <span class="la-hint">{{ videoSeconds }} s of video, 2 s per shot</span>
          </div>
          <p class="la-hint">
            Each row adds one view. Choose an angle, then optionally name what to show.
            For a close-up of the chalkboard, choose “Closer” and enter “the chalkboard”.
          </p>
          <div v-for="(shot, i) in shots" :key="i" class="la-shot">
            <AppSelect
              v-model="shot.preset"
              class="la-shot__preset"
              compact
              hide-label
              :label="`View ${i + 1}`"
              :options="PRESETS"
              :data-testid="`la-preset-${i}`"
            />
            <div class="la-shot__words">
              <BaseModelInput
                v-model="shot.words"
                class="tbm-input"
                :options="things"
                :list-label="`In this picture`"
                open-on-focus
                :aria-label="`What view ${i + 1} shows`"
                :placeholder="PLACEHOLDERS[shot.preset]"
                maxlength="500"
                :data-testid="`la-words-${i}`"
              />
            </div>
          </div>
          <p class="la-hint" data-testid="la-things">
            {{
              thingsLoading
                ? "Finding suggestions in the starting picture…"
                : things.length
                  ? "Click a text field to see suggestions from the starting picture."
                  : "Leave a field blank to use the default for that angle."
            }}
          </p>
        </section>
        <label class="la-section">
          <FieldLabel>Light</FieldLabel>
          <BaseModelInput
            v-model="light"
            class="tbm-input"
            :options="LIGHTS"
            list-label="Light"
            :max-shown="LIGHTS.length"
            open-on-focus
            placeholder="plain daylight"
            maxlength="200"
            data-testid="la-light"
          />
        </label>
        </template>
      </template>

      <template v-else-if="phase === 'working'">
        <div class="la-working" role="status">
          <span class="la-spin" aria-hidden="true"></span>
          <span>{{ status }}</span>
        </div>
        <div class="la-progress" aria-hidden="true">
          <span :style="{ width: `${Math.round(fraction * 100)}%` }"></span>
        </div>
        <p v-if="heldUp" class="la-hint" data-testid="la-held-up">{{ heldUp }}</p>
        <p class="la-hint">
          Close this and it goes on in the background: the Studio shows how far
          it has got under the location, and it is in Tasks. Stop ends it.
        </p>
      </template>

      <template v-else-if="phase === 'pick'">
        <p v-if="model === 'qwen'" class="la-hint">
          Keep the views that look right. Each is the picture you started from,
          turned, with only what came into view drawn new.
        </p>
        <p v-else class="la-hint">
          Keep the views that look right. Each was taken from the video and
          restored at full size; a view that drifted or turned back into the
          picture you started from is marked.
        </p>
        <p v-if="model === 'minimax' && views.length + unrestored.length !== shots.length" class="la-hint" data-testid="la-count">
          The video made {{ views.length + unrestored.length }} of the {{ shots.length }} views asked for: the
          video model sometimes runs two shots together. Draw again for more.
        </p>
        <p v-if="unrestored.length" class="la-hint" data-testid="la-unrestored">{{ unrestoredText }}</p>
        <!-- The picture they were filmed from leads the row, so each view is
             judged against it; the zoom steps from it through the views. -->
        <div class="la-views">
          <div class="la-view la-view--original" data-testid="la-original">
            <div class="la-tile">
              <img :src="pictureThumbnailUrl(source)" alt="" @dblclick="openZoom(source)" />
              <button
                type="button"
                class="la-mag"
                :data-source="source"
                aria-label="Zoom in on the picture you started from"
                data-testid="la-zoom-open"
                @click="openZoom(source)"
              >
                <v-icon size="16">mdi-magnify-plus-outline</v-icon>
              </button>
            </div>
            <span class="la-view__foot">Started from</span>
          </div>
          <div v-if="lastSource" class="la-view la-view--original" data-testid="la-original-end">
            <div class="la-tile">
              <img :src="pictureThumbnailUrl(lastSource)" alt="" @dblclick="openZoom(lastSource)" />
              <button
                type="button"
                class="la-mag"
                :data-source="lastSource"
                aria-label="Zoom in on the picture the video ended on"
                data-testid="la-zoom-open"
                @click="openZoom(lastSource)"
              >
                <v-icon size="16">mdi-magnify-plus-outline</v-icon>
              </button>
            </div>
            <span class="la-view__foot">Ended on</span>
          </div>
          <div
            v-for="view in views"
            :key="view.restored_id"
            class="la-view"
            :class="{ 'la-view--bad': !view.ok }"
          >
            <div class="la-tile">
              <img
                :src="pictureThumbnailUrl(view.restored_id)"
                alt=""
                @dblclick="openZoom(view.restored_id)"
              />
              <button
                type="button"
                class="la-mag"
                :data-source="view.restored_id"
                :aria-label="`Zoom in on ${view.name}`"
                data-testid="la-zoom-open"
                @click="openZoom(view.restored_id)"
              >
                <v-icon size="16">mdi-magnify-plus-outline</v-icon>
              </button>
            </div>
            <label class="la-view__foot">
              <input v-model="kept" type="checkbox" :value="view.restored_id" />
              {{ view.ok ? view.name : `${view.name} · ${view.reason}` }}
            </label>
          </div>
        </div>
        <p class="la-hint">
          <template v-if="isNew && model === 'qwen'">
            {{ placeName }} is made with the picture you started from and the views you keep.
          </template>
          <template v-else-if="isNew">
            {{ placeName }} is made with the picture you started from, the views you keep and
            the video, as an establishing shot.
          </template>
          <template v-else-if="model === 'qwen'">The views you keep go into {{ location?.name }}.</template>
          <template v-else>The video goes into {{ location?.name }} too, as an establishing shot.</template>
        </p>
      </template>

      <AppInput
        v-if="isNew && nameTaken"
        v-model="name"
        label="Name"
        placeholder="New location"
        data-testid="la-name-again"
      />
      <p v-if="error" class="la-error" role="alert">{{ error }}</p>
    </div>

    <ZoomPopout
      :open="zoomedId != null"
      :src="zoomedId != null ? fullUrl(zoomedId) : ''"
      :alt="zoomedId != null ? zoomCaption : ''"
      :caption="zoomedId != null ? zoomCaption : ''"
      :has-prev="hasPrev"
      :has-next="hasNext"
      :entry="zoomEntry"
      @close="closeZoom"
      @prev="stepZoom(-1)"
      @next="stepZoom(1)"
    >
      <template #actions>
        <AppButton
          v-if="zoomedId != null && phase === 'pick' && zoomedId !== source && zoomedId !== lastSource"
          :variant="kept.includes(zoomedId) ? 'secondary' : 'primary'"
          data-testid="la-zoom-keep"
          @click="toggleKept(zoomedId)"
          >{{ kept.includes(zoomedId) ? "Kept · drop it" : "Keep this view" }}</AppButton
        >
        <AppButton
          v-else-if="zoomedId != null && phase === 'describe'"
          :variant="source === zoomedId ? 'secondary' : 'primary'"
          :disabled="source === zoomedId"
          data-testid="la-zoom-choose"
          @click="startFrom(zoomedId)"
          >{{ source === zoomedId ? "Chosen" : "Start from this one" }}</AppButton
        >
      </template>
    </ZoomPopout>

    <template #footer>
      <!-- A draw goes on when this closes: Stop ends it, Discard throws away
           what it made. Neither walks away from a half-done Use. -->
      <template v-if="phase === 'working'">
        <AppButton variant="secondary" data-testid="la-stop" @click="stop">Stop</AppButton>
        <AppButton variant="primary" data-testid="la-background" @click="close"
          >Keep going in the background</AppButton
        >
      </template>
      <AppButton
        v-else-if="phase === 'pick' || held"
        variant="secondary"
        :disabled="working"
        data-testid="la-discard"
        @click="discard"
        >Discard</AppButton
      >
      <AppButton v-else variant="secondary" @click="close">Cancel</AppButton>
      <AppButton
        v-if="phase === 'place'"
        tooltip="Draw the place as four views on one picture instead"
        data-testid="la-sheet"
        @click="switchToSheet"
        >Draw a 2×2 sheet instead</AppButton
      >
      <!-- A new location needs no more views than the picture it starts from. -->
      <AppButton
        v-if="phase === 'describe' && isNew"
        :disabled="!source"
        :loading="working"
        tooltip="Make the location from the chosen picture, with no new views"
        data-testid="la-use-alone"
        @click="useAlone"
        >Use this picture alone</AppButton
      >
      <AppButton
        v-if="phase === 'place'"
        variant="primary"
        :disabled="!description.trim() || !styleReady"
        data-testid="la-wide"
        @click="drawWide"
        >Generate {{ WIDE_COUNT }} wide shots</AppButton
      >
      <AppButton
        v-else-if="phase === 'describe'"
        variant="primary"
        :disabled="!source || !ready"
        data-testid="la-draw"
        @click="draw"
        >Draw {{ viewCount }} new {{ viewCount === 1 ? "view" : "views" }}</AppButton
      >
      <AppButton
        v-else-if="phase === 'pick'"
        variant="primary"
        :loading="working"
        data-testid="la-use"
        @click="use"
        >Use {{ kept.length }} {{ kept.length === 1 ? "view" : "views" }}</AppButton
      >
    </template>
  </AppDialog>
</template>

<script setup>
/**
 * More angles… for a location (#2819): new views of exactly this place, from
 * one of its pictures. One *MiniMax H3 Location Shots* run films static shots
 * of it joined by hard cuts; the server takes the sharpest frame of each new
 * shot; each frame is restored with *MiniMax H3 Restore a Frame* (the frame
 * as the start, the picture as the second reference), and the server checks
 * each restored view against its frame. The kept views and the video go into
 * the location's set; the frames and the discarded views go to the Scrapheap.
 *
 * ponytail: the runs are followed while the dialog is open; closing stops
 * them. Keep a draw across a close (as the sheet dialog does) if wanted.
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";
import AppSelect from "../widgets/AppSelect.vue";
import AppTextarea from "../widgets/AppTextarea.vue";
import BaseModelInput from "../widgets/BaseModelInput.vue";
import FieldLabel from "../widgets/FieldLabel.vue";
import RecentInput from "../widgets/RecentInput.vue";
import Segmented from "../widgets/Segmented.vue";
import ZoomPopout from "../widgets/ZoomPopout.vue";
import { useZoomPopout } from "../../composables/useZoomPopout.js";
import {
  buildLocationShotsPrompt,
  buildSheetPrompt as buildAnySheetPrompt,
  checkLocationShots,
  embellishPrompt,
  locationPictureThings,
  stopEmbellish,
  takeLocationShots,
  turnLocationPicture,
} from "../../api/characterSheets";
import { bulkAddPicturesToSet, createPictureSet } from "../../api/pictureSets";
import { listSetInStudio } from "../../api/studio";
import {
  deletePictures,
  listPicturesByIds,
  pictureMediaUrl,
  pictureThumbnailUrl,
  restoreScrapheap,
} from "../../api/pictures";
import {
  exportWorkflow,
  getRunOutcome,
  getWorkflowCard,
  getWorkflowFormInputs,
  listWorkflowCards,
  preflightWorkflowRun,
  runWorkflowCard,
  stopRun,
} from "../../api/workflows";
import { errorMessage } from "../../utils/apiError";
import { useSheetDrawsStore } from "../../stores/useSheetDrawsStore";
import { useLocationDrawStore } from "../../stores/useLocationDrawStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { runKey, runMatches } from "../../utils/gpuMemory";
import { readCustomStyles, rememberCustomStyle } from "../../utils/recentValues";
import { CUSTOM_STYLE_EXAMPLE, SHEET_STYLES } from "../../utils/sheetKinds";

const props = defineProps({
  open: { type: Boolean, default: false },
  /** The Studio's location: `{id, name, description, picture_ids}`. None
   * makes a new location: its wide pictures are drawn first (*Create
   * location…*), and *Use* makes its set. */
  location: { type: Object, default: null },
});
const emit = defineEmits(["close", "done", "sheet"]);

// How the wide pictures are drawn, as a sheet's style (utils/sheetKinds.js).
const STYLES = SHEET_STYLES.map((s) => ({ ...s, testid: `la-style-${s.id}` }));
const style = ref("photo");
const customStyles = ref(readCustomStyles());
const customStyle = ref(customStyles.value[0] || "");
const styleReady = computed(() => style.value !== "custom" || !!customStyle.value.trim());
// The wide pictures' size: MiniMax H3 Image draws little detail below 4 MP.
// 8 by default here; the server's own default is the smallest, 4.
const SIZES = [4, 8, 16].map((mp) => ({ id: mp, label: `${mp} MP`, testid: `la-size-${mp}` }));
const megapixels = ref(8);
/** Every wide-picture prompt this dialog asks for, in the style and size picked. */
function buildSheetPrompt(body) {
  return buildAnySheetPrompt({
    ...body,
    megapixels: megapixels.value,
    style: style.value,
    ...(style.value === "custom" ? { custom_style: customStyle.value.trim() } : {}),
  });
}

/** The built-ins this draws with, by the names they ship under. */
const SHOTS_WORKFLOW = "MiniMax H3 Location Shots (PixlStash)";
// The same, ending on a second picture (`last_frame`).
const SHOTS_FIRST_LAST_WORKFLOW = "MiniMax H3 Location Shots, First and Last (PixlStash)";
const RESTORE_WORKFLOW = "MiniMax H3 Restore a Frame (PixlStash)";
const WIDE_WORKFLOW = "MiniMax H3 Image T2I (PixlStash)";
// Qwen-Image 2.1's turned views (ideas 260, 297): the server turns the
// picture's camera (POST /item-sheets/turns) and this outpaints what comes
// into view, keeping the picture's own part as it is.
const TURN_WORKFLOW = "Qwen-Image 2.1 Location Turn (PixlStash)";
const TURN_DEGREES = 30;
const MODELS = [
  { id: "qwen", label: "Qwen-Image 2.1", testid: "la-model-qwen" },
  { id: "minimax", label: "MiniMax H3 video", testid: "la-model-minimax" },
];
const MODEL_HINTS = {
  qwen: "Keeps the exact place: the camera turns where it stands, up to 30° either way.",
  minimax: "Films the place from anywhere, closer or from the far side, but redraws it more freely.",
};
const TURN_OPTIONS = [
  { id: "left", label: "Left", testid: "la-turn-left" },
  { id: "right", label: "Right", testid: "la-turn-right" },
  { id: "both", label: "Both", testid: "la-turn-both" },
];
const TURN_SIDES = { left: ["left"], right: ["right"], both: ["left", "right"] };
const TURN_NAMES = { left: "Turned left", right: "Turned right" };
// The model the last draw used, this browser's alone: the next opens on it.
const MODEL_KEY = "pixlstash:locationAnglesModel";
function readModel() {
  try {
    return localStorage.getItem(MODEL_KEY) === "minimax" ? "minimax" : "qwen";
  } catch (e) {
    console.warn("Couldn't read the More angles model last used; Qwen-Image 2.1 it is", e);
    return "qwen";
  }
}
function rememberModel(id) {
  try {
    localStorage.setItem(MODEL_KEY, id);
  } catch (e) {
    console.warn("Couldn't remember the More angles model", id, e);
  }
}
const WIDE_COUNT = 4;
const PRESETS = [
  { label: "Closer", value: "closer" },
  { label: "Opposite side", value: "opposite" },
  { label: "Reverse", value: "reverse" },
  { label: "Left", value: "left" },
  { label: "Right", value: "right" },
];
const PRESET_NAMES = Object.fromEntries(PRESETS.map((p) => [p.value, p.label]));
// New views asked of one video: the server's limit, and the video grows two
// seconds a view (the picture's own shot included), as does its VRAM.
const MAX_VIEWS = 4;
const SHOT_SECONDS = 2;
const COUNT_OPTIONS = Array.from({ length: MAX_VIEWS }, (_, i) => ({
  id: i + 1,
  label: String(i + 1),
  testid: `la-view-count-${i + 1}`,
}));
const PLACEHOLDERS = {
  closer: "the chalkboard",
  opposite: "the front wall and chalkboard",
  reverse: "the rows of desks viewed from the chalkboard",
  left: "the windows",
  right: "the door",
};
const LIGHTS = [
  "plain daylight",
  "soft overcast daylight",
  "bright midday sun, hard shadows",
  "golden hour sun, long warm shadows",
  "blue hour dusk, lamps just on",
  "night, warm lamplight",
  "night, moonlight through the windows",
  "candlelight",
  "cold fluorescent light",
  "neon signs at night",
];
const POLL_MS = 3000;
// Delay after editing the location description before updating the prompt preview.
const PREVIEW_MS = 400;
// Text encoders that are chat LLMs, by their loader's type: ComfyUI's Generate
// Text node can run them (Krea 2: Qwen3-VL 4B; Qwen-Image, HunyuanImage,
// OmniGen2, LongCat: Qwen2.5-VL; Z-Image and Lumina 2: Qwen3 4B or Gemma).
// Not MiniMax H3's Qwen3-VL 32B nor FLUX.2 Klein 9B's Qwen3 8B: both files
// stop before the layers that write, so they encode a prompt but write commas.
const LLM_LOADERS = new Set(["CLIPLoader", "CLIPLoaderGGUF"]);
// The built-in workflows whose encoder Embellish runs, the first one found.
const LLM_WORKFLOWS = ["Krea 2 Scene (PixlStash)", "Qwen-Image 2.1 Sheet"];
const LLM_TYPES = new Set([
  "krea2",
  "qwen_image",
  "hunyuan_image",
  "omnigen2",
  "longcat_image",
  "lumina2",
  "ovis",
]);

const phase = ref("describe"); // place (new only) | describe | working | pick
// What draws the new views: Qwen-Image 2.1 turns (the exact place) or the
// MiniMax H3 video. Kept across a reopen, as the rest of the draft.
const model = ref(readModel());
const turnSide = ref("both");
const viewCount = computed(() =>
  model.value === "qwen" ? TURN_SIDES[turnSide.value].length : shots.value.length,
);
const source = ref(null);
// A second picture the video ends on (More angles only), or null.
const lastSource = ref(null);
const name = ref("");
const description = ref("");
// A new location's wide pictures, held in the Scrapheap until one is used.
const candidates = ref([]);
const layout = ref("");
const light = ref("plain daylight");
const shots = ref([]);
const status = ref("");
const error = ref("");
// The set's name was refused: the name field shows where the error is.
const nameTaken = ref(false);
const working = ref(false);
const views = ref([]);
// Why each view the video made but no restore did is left out of `views`.
const unrestored = ref([]);
// What the pick step says of them: how many, and the first one's reason.
const unrestoredText = computed(() => {
  const n = unrestored.value.length;
  const why = unrestored.value[0]?.replace(/\.?\s*$/, ".");
  const verb = model.value === "qwen" ? "drawn" : "restored";
  return n === 1
    ? `One view couldn't be ${verb}, so it is left out: ${why} Draw again for it.`
    : `${n} views couldn't be ${verb}, so they are left out: ${why} Draw again for them.`;
});
// Why the runs being followed are not drawing yet, as Tasks says it, or "".
const heldUp = ref("");
const kept = ref([]);
// The wide pictures' prompt: written from the place, shown read-only.
const widePrompt = ref("");
// The LLM Embellish writes with: `{ loader: {class_type, inputs}, name,
// workflow }`, else null.
const llm = ref(null);
const embellishing = ref(false);
let videoId = null;
// True once a Use put the video in its set: it is the location's then, and no
// Discard may send it to the Scrapheap, whatever the Use did after that.
let videoInSet = false;
let frameIds = [];
// A new location's set once made: a Use that failed after it is retried
// into the same set rather than making a second one under a taken name.
let madeSet = null;
// A new location's wide pictures drawn from, back from the Scrapheap: a run
// takes only a kept picture as an input. Sent back unless *Use* keeps one.
let broughtBack = new Set();
let liveKeys = [];
let alive = true;
// Bumped by a close: a draw started before it stops following its runs.
let drawing = 0;

/** The three views a draw starts with, before any is chosen. */
function defaultShots() {
  return [
    { preset: "closer", words: "" },
    { preset: "opposite", words: "" },
    { preset: "reverse", words: "" },
  ];
}
const ready = computed(() => shots.value.length > 0);
const drawStore = useLocationDrawStore();
const sheetDraws = useSheetDrawsStore();

function switchToSheet() {
  const saved = sheetDraws.get("location:")?.snapshot;
  // Resume existing pictures with their original prompt. Leave the new
  // location here until the sheet can accept it.
  if (saved && (saved.phase !== "describe" || saved.runs?.length || saved.order?.length)) {
    emit("sheet", null);
    return;
  }
  // An empty switch reopens edits kept by closing the sheet with X.
  if (saved && !description.value.trim() && !name.value.trim()) {
    emit("sheet", null);
    return;
  }
  emit("sheet", {
    name: name.value,
    description: description.value,
    style: style.value,
    custom_style: customStyle.value,
  });
  // The sheet owns the draft now. Don't replay it over later edits.
  void abortEmbellish();
  name.value = "";
  description.value = "";
  style.value = "photo";
  customStyle.value = "";
}

const noticeStore = useNoticeStore();
const tasks = useTasksStore();
// How far the draw under way has got, 0-1.
const fraction = ref(0);
// Something drawn that closing must keep: a draw under way, views to pick,
// or a new location's wide pictures to choose from.
const held = computed(
  () => working.value || phase.value === "pick" || (isNew.value && candidates.value.length > 0),
);

/** Say how far the draw has got, here and under its location in the Studio. */
function report(text, at, extra = {}) {
  status.value = text;
  fraction.value = at;
  drawStore.report({
    locationId: props.location?.id ?? null,
    name: placeName.value,
    status: text,
    fraction: at,
    ready: false,
    ...extra,
  });
}

/** The draw is over: ready for the owner, or gone. Said when nobody saw it. */
function settle(text, { level = "success" } = {}) {
  if (props.open) return;
  noticeStore.push({ level, text });
}
const videoSeconds = computed(
  () => SHOT_SECONDS * (shots.value.length + (lastSource.value == null ? 1 : 2)),
);

/** As many view rows as *n*: kept rows keep their words; a new one takes the
 * first preset no row has yet. */
function setViewCount(n) {
  const rows = shots.value.slice(0, n);
  while (rows.length < n) {
    const used = new Set(rows.map((r) => r.preset));
    const preset = PRESETS.find((p) => !used.has(p.value))?.value ?? "closer";
    rows.push({ preset, words: "" });
  }
  shots.value = rows;
}
const isNew = computed(() => !props.location);
const sources = computed(() => props.location?.picture_ids ?? candidates.value);
const placeName = computed(
  () => props.location?.name ?? (name.value.trim() || "New location"),
);
const placeDescription = computed(() =>
  isNew.value
    ? description.value.trim()
    : props.location?.description || props.location?.name || "",
);

// Zoomed full size in the shared pop-out, stepping through them in order: the
// pictures to start from, or at the end the one started from and its views,
// so each view is compared with it. Closing refocuses the zoom control.
const sourceList = computed(() =>
  phase.value === "pick"
    ? [source.value, ...(lastSource.value ? [lastSource.value] : []), ...views.value.map((v) => v.restored_id)]
    : sources.value,
);
const zoomCaption = computed(() => {
  if (phase.value !== "pick") return `Picture ${zoomPos.value + 1} of ${sources.value.length}`;
  if (zoomedId.value === source.value) return "The picture you started from";
  if (zoomedId.value === lastSource.value) return "The picture the video ended on";
  const view = views.value.find((v) => v.restored_id === zoomedId.value);
  return view ? `${view.name}${view.ok ? "" : ` · ${view.reason}`}` : "";
});

function toggleKept(id) {
  kept.value = kept.value.includes(id) ? kept.value.filter((k) => k !== id) : [...kept.value, id];
}
const {
  zoomedId,
  zoomEntry,
  zoomPos,
  hasPrev,
  hasNext,
  openZoom,
  onTileWheel,
  stepZoom,
  closeZoom,
} = useZoomPopout(sourceList, (id) =>
  document.querySelector(`[data-testid="la-zoom-open"][data-source="${id}"]`)?.focus(),
);
watch(phase, () => {
  zoomedId.value = null;
});
// The end picture is the video's alone.
watch(model, (now) => {
  if (now === "qwen") lastSource.value = null;
});

// What each picture holds, as Florence-2 sees it, offered as what a view
// shows; read again for each picture chosen, kept per picture.
// A picture that could not be read holds nothing, so it is not asked again.
const thingsOf = ref({});
const asking = new Set();
// Bumped by a session change: a read still out then answers another library.
let cacheGen = 0;
const things = computed(() => thingsOf.value[source.value] ?? []);
const thingsLoading = computed(() => source.value != null && !(source.value in thingsOf.value));
/** Read what the picture holds, once per library: its words are offered for the views. */
async function askThings(id) {
  if (id == null || id in thingsOf.value || asking.has(id)) return;
  const gen = cacheGen;
  asking.add(id);
  let found = [];
  try {
    ({ things: found } = await locationPictureThings(id));
  } catch (e) {
    console.warn("Couldn't read what is in the picture; the views are typed by hand", id, e);
  } finally {
    if (gen === cacheGen) {
      asking.delete(id);
      thingsOf.value = { ...thingsOf.value, [id]: found || [] };
    }
  }
}
watch(source, askThings, { immediate: true });

// Each picture's format, for its full-size file; the thumbnail until known.
const formats = ref({});
async function readFormats(ids, onlyDeleted) {
  if (!ids.length) return;
  // An answer that comes back after a session change is the last library's.
  const gen = cacheGen;
  try {
    const rows = await listPicturesByIds(ids, { fields: "grid", onlyDeleted });
    if (gen !== cacheGen) return;
    formats.value = {
      ...formats.value,
      ...Object.fromEntries((rows || []).map((r) => [r.id, r.format])),
    };
  } catch (e) {
    console.warn("Couldn't read the pictures' formats; zooming the thumbnails", ids, e);
  }
}
// A new location's pictures are held in the Scrapheap until one is used, as
// every restored view is until it is kept.
watch(sources, (ids) => readFormats(ids, isNew.value), { immediate: true });
watch(views, (list) => readFormats(list.map((v) => v.restored_id), true));

function fullUrl(id) {
  const format = formats.value[id];
  return format ? pictureMediaUrl(id, format) : pictureThumbnailUrl(id);
}

watch(
  () => props.open,
  (open) => {
    // A draw under way, or what it made, is what the dialog opens back on.
    if (!open || held.value) return;
    phase.value = isNew.value ? "place" : "describe";
    source.value = props.location?.picture_ids?.[0] ?? null;
    lastSource.value = null;
    // The name, description and prompt are the draft: kept across a reopen,
    // until Discard or a made location clears them.
    candidates.value = [];
    readFormats(sources.value, isNew.value);
    if (isNew.value && !llm.value) findLlm();
    layout.value = "";
    light.value = "plain daylight";
    shots.value = defaultShots();
    error.value = "";
    nameTaken.value = false;
    views.value = [];
    kept.value = [];
    videoId = null;
    frameIds = [];
    madeSet = null;
    broughtBack = new Set();
    liveKeys = [];
  },
  { immediate: true },
);

/** Close the dialog. A draw under way goes on, and what it made waits. */
function close() {
  if (held.value) {
    emit("close");
    return;
  }
  discard();
}

/** Stop the draw under way: its runs end, what it made goes to the
 * Scrapheap, and the dialog is back where it was. */
function stop() {
  drawing += 1;
  for (const key of liveKeys) {
    stopRun(key).catch((e) => console.warn("Couldn't stop a More angles run", key, e));
  }
  liveKeys = [];
  dropMade();
  backFromStop();
}

/** The video and the frames a draw made that no Use took: library pictures
 * from the moment their runs ended (only the restored views are held), so
 * to the Scrapheap, not left behind. */
function dropMade() {
  const made = [...(videoId != null && !videoInSet ? [videoId] : []), ...frameIds];
  videoId = null;
  videoInSet = false;
  frameIds = [];
  if (!made.length) return;
  deletePictures(made).catch((e) =>
    console.warn("Couldn't send an unused draw's video and frames to the Scrapheap", made, e),
  );
}

/** Back where the dialog was before the stopped draw. */
function backFromStop() {
  working.value = false;
  error.value = "";
  phase.value = isNew.value && !candidates.value.length ? "place" : "describe";
  drawStore.report(
    isNew.value && candidates.value.length
      ? { status: "Wide pictures to choose from", fraction: 1, ready: true, making: null, count: null }
      : null,
  );
}

// Another session: the draw's runs stop, and what it made is let go without
// a word to this library, whose ids those pictures are not.
watch(
  () => drawStore.epoch,
  () => {
    // What it made is let go first, so the stop has nothing to report back
    // into the store the reset has just emptied, nor frames to delete in a
    // library they are not of.
    videoId = null;
    frameIds = [];
    candidates.value = [];
    views.value = [];
    kept.value = [];
    // The LLM is another library's workflow's: found again on the next open.
    llm.value = null;
    broughtBack = new Set();
    madeSet = null;
    // The form and the pictures it names are another library's too.
    name.value = "";
    description.value = "";
    widePrompt.value = "";
    layout.value = "";
    light.value = "plain daylight";
    shots.value = defaultShots();
    source.value = null;
    lastSource.value = null;
    cacheGen += 1;
    thingsOf.value = {};
    formats.value = {};
    asking.clear();
    stop();
    phase.value = isNew.value ? "place" : "describe";
    drawStore.report(null);
  },
);

/** Throw away what this draw made, stop what is still running, and close. */
function discard() {
  stop();
  candidates.value = [];
  views.value = [];
  name.value = "";
  description.value = "";
  widePrompt.value = "";
  sendBack([...broughtBack]);
  drawStore.report(null);
  emit("close");
}

/** Wide pictures brought back to be drawn from but not used: to the Scrapheap. */
function sendBack(ids) {
  broughtBack = new Set([...broughtBack].filter((id) => !ids.includes(id)));
  if (!ids.length) return;
  deletePictures(ids).catch((e) =>
    console.warn("Couldn't send unused wide pictures back to the Scrapheap", ids, e),
  );
}

onBeforeUnmount(() => {
  alive = false;
});

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** The workflow shipped under *name*, or an error saying it is missing. */
function builtIn(cards, name) {
  const card = cards.find((c) => c.name === name);
  if (!card) {
    throw new Error(
      `${name} is not in Workflows. It ships with PixlStash; if it was removed, restore it from the built-in workflows.`,
    );
  }
  return card;
}

/** A workflow's picture inputs a run can fill, as its pre-flight names them. */
async function inputsOf(workflowId) {
  const check = await preflightWorkflowRun(
    { workflow_id: workflowId, count: 1, prompt: "a place" },
    { cached: true },
  );
  const groups = check?.groups || [];
  const reasons = groups.flatMap((g) => g.reasons || []).filter((r) => r.code !== "picture_input_unfilled");
  if (reasons.length) {
    throw new Error(reasons[0].message || "The workflow can't run as it is. Open it from Workflows to see why.");
  }
  return groups.flatMap((g) => g.picture_inputs || []).filter((i) => i.mode !== "fixed");
}

/** Start a run and give back its keys, one per picture asked for. */
async function startAll(body) {
  const answer = await runWorkflowCard(body);
  const keys = (answer?.prompts || []).map((p) => runKey(p)).filter(Boolean);
  if (!keys.length) throw new Error(answer?.error || "The workflow can't run as it is.");
  liveKeys.push(...keys);
  return keys;
}

/** Start one run and give back its key. */
async function start(body) {
  return (await startAll(body))[0];
}

/** The loader of the first LLM_WORKFLOWS workflow's encoder that can write. */
async function findLlm() {
  try {
    const { cards } = await listWorkflowCards();
    for (const name of LLM_WORKFLOWS) {
      const card = cards.find((c) => c.name === name);
      if (!card) continue;
      const { workflow } = await exportWorkflow(card.id);
      const node = Object.values(workflow || {}).find(
        (n) =>
          LLM_LOADERS.has(n?.class_type) &&
          LLM_TYPES.has(n?.inputs?.type) &&
          typeof n?.inputs?.clip_name === "string",
      );
      if (!node) continue;
      const inputs = Object.fromEntries(
        ["clip_name", "type", "device"]
          .filter((k) => typeof node.inputs[k] === "string")
          .map((k) => [k, node.inputs[k]]),
      );
      llm.value = {
        loader: { class_type: node.class_type, inputs },
        name: inputs.clip_name,
        workflow: name,
      };
      return;
    }
  } catch (e) {
    console.warn("Couldn't find an LLM to embellish with; no Embellish", e);
  }
}

const llmTip = computed(() =>
  llm.value
    ? `Rewrites the place richer with ${llm.value.name}, the LLM ${llm.value.workflow} reads its prompt with. Every fact in it is kept, and the prompt still keeps the place empty.`
    : "",
);

// The prompt shown under the place, rewritten a moment after the typing
// stops; only the latest answer lands.
let previewTimer = null;
let previewAsk = 0;
watch(description, (text) => {
  clearTimeout(previewTimer);
  const ask = ++previewAsk;
  if (!text.trim()) {
    widePrompt.value = "";
    return;
  }
  previewTimer = setTimeout(async () => {
    try {
      const wide = await buildSheetPrompt({ kind: "location", description: text.trim(), single: true });
      if (alive && ask === previewAsk) widePrompt.value = wide.prompt;
    } catch (e) {
      // Not the last place's prompt left showing as if it were this one's.
      console.warn("Writing the wide pictures' prompt failed", text, e);
      if (alive && ask === previewAsk) widePrompt.value = "";
    }
  }, PREVIEW_MS);
});
onBeforeUnmount(() => clearTimeout(previewTimer));

/** The place rewritten richer: the prompt's own additions stay around it.
 * Abort stops it while it waits: its answer, if one still comes, is dropped. */
let embellishAsk = null;
async function embellish() {
  if (!llm.value || embellishing.value) return;
  embellishing.value = true;
  error.value = "";
  // A session change while it is asked lets the answer go: it is the last
  // library's place, and the form it would land in has been cleared.
  const gen = cacheGen;
  const ask = `embellish-${crypto?.randomUUID?.() ?? `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`}`;
  embellishAsk = ask;
  try {
    const asked = description.value;
    const { prompt } = await embellishPrompt(llm.value.loader, asked.trim(), ask);
    // Typing while the LLM answered wins: the rewrite is of words now gone.
    if (alive && gen === cacheGen && embellishAsk === ask && description.value === asked) {
      description.value = prompt;
    }
  } catch (e) {
    if (embellishAsk !== ask) return; // Aborted: its 409 is the stop itself.
    console.warn("Embellishing the wide pictures' prompt failed", llm.value?.name, e);
    if (gen === cacheGen) {
      error.value = `Couldn't embellish the prompt. ${errorMessage(e, "Please try again.")}`;
    }
  } finally {
    if (embellishAsk === ask) {
      embellishAsk = null;
      embellishing.value = false;
    }
  }
}

/** Stop the Embellish that is waiting; the button is Embellish again at once. */
async function abortEmbellish() {
  const ask = embellishAsk;
  if (!ask) return;
  embellishAsk = null;
  embellishing.value = false;
  try {
    await stopEmbellish(ask);
  } catch (e) {
    console.warn("Stopping Embellish failed, so the LLM may still be writing", ask, e);
    if (alive) error.value = `Couldn't stop Embellish. ${errorMessage(e, "It may still be writing.")}`;
  }
}
// Closed with Embellish waiting: nobody is left to read the rewrite.
onBeforeUnmount(abortEmbellish);

/** A new location: draw its wide pictures, then choose one and its views.
 * Again from the pictures step: four new ones in place of the four shown. */
async function drawWide() {
  if (working.value || !description.value.trim() || !styleReady.value) return;
  if (style.value === "custom") customStyles.value = rememberCustomStyle(customStyle.value);
  const again = candidates.value.length > 0;
  const mine = drawing;
  working.value = true;
  error.value = "";
  phase.value = "working";
  try {
    heldUp.value = "";
    report("Getting the workflow ready…", 0, { count: WIDE_COUNT, making: "wide" });
    const { cards } = await listWorkflowCards();
    ifStopped(mine);
    const card = builtIn(cards, WIDE_WORKFLOW);
    const [{ card: full }, wide] = await Promise.all([
      getWorkflowCard(card.id),
      buildSheetPrompt({ kind: "location", description: description.value.trim(), single: true }),
    ]);
    const prompt = wide.prompt;
    widePrompt.value = prompt;
    ifStopped(mine);
    const sizes = (full?.defaults || []).filter((d) => ["width", "height"].includes(d.input_name));
    if (!sizes.length) throw new Error(`${WIDE_WORKFLOW} has no picture size to set.`);
    const drawingWide = `Drawing ${WIDE_COUNT} wide pictures…`;
    report(drawingWide, 0.02);
    const keys = await startAll({
      workflow_id: card.id,
      prompt,
      negative: wide.negative,
      values: sizes.map((d) => ({
        slot_label: d.slot_label,
        input_name: d.input_name,
        value: d.input_name === "width" ? wide.width : wide.height,
      })),
      count: WIDE_COUNT,
      // Not the library's until one is used: straight to the Scrapheap.
      hold: true,
      label: `New location · ${placeName.value}`,
    });
    ifStopped(mine);
    const { pictures: wides } = await finished(keys, (f) => report(drawingWide, 0.02 + 0.98 * f));
    const drawn = wides.map((ids) => ids?.at(-1)).filter((id) => id != null);
    if (!drawn.length) throw new Error("The runs made no picture.");
    // The four shown before stay in the Scrapheap; one drawn from goes back.
    sendBack([...broughtBack]);
    candidates.value = drawn;
    source.value = candidates.value[0];
    phase.value = "describe";
    report("Wide pictures to choose from", 1, { ready: true, making: null, count: null });
    settle(`The wide pictures of ${placeName.value} are ready to choose from.`);
  } catch (e) {
    for (const key of liveKeys) {
      stopRun(key).catch((err) => console.warn("Couldn't stop a wide picture run", key, err));
    }
    liveKeys = [];
    if (!alive || e?.message === "Stopped.") return;
    console.warn("Drawing a new location's wide pictures failed", e);
    error.value = `Couldn't draw the wide pictures. ${errorMessage(e, "Please try again.")}`;
    phase.value = again ? "describe" : "place";
    drawStore.report(again ? { status: "Wide pictures to choose from", fraction: 1, ready: true, making: null, count: null } : null);
    settle(`${error.value}`, { level: "error" });
  } finally {
    if (mine === drawing) working.value = false;
  }
}

/** Throws when the draw that asked was stopped, or the session changed, while
 * it awaited: from then on it starts no run and touches no picture. */
function ifStopped(mine) {
  if (mine !== drawing) throw new Error("Stopped.");
}

/** How far *keys* have got together, 0-1: an ended run whole, a running one
 * by the percent ComfyUI reports for it in Tasks. */
function runsFraction(keys, done) {
  const percent = new Map(tasks.comfyuiRuns.map((run) => [runKey(run), Number(run.percent) || 0]));
  const sum = keys.reduce((n, key) => n + (done.has(key) ? 1 : (percent.get(key) ?? 0) / 100), 0);
  return keys.length ? sum / keys.length : 1;
}

/** Why none of *keys* is drawing yet, as Tasks says it: queued in ComfyUI
 * behind work that is not theirs, or held for the GPU and why. "" while one
 * of them draws, or while Tasks does not list them all. */
function holdUp(keys) {
  const runs = keys.map((key) => tasks.comfyuiRuns.find((run) => runMatches(run, key)));
  if (!runs.length || runs.some((run) => !run || run.status === "running")) return "";
  if (runs.some((run) => run.status === "queued")) return "Queued in ComfyUI behind other work.";
  const wait = tasks.waitingEntries.find((entry) =>
    keys.some((key) => runMatches({ run_id: entry.runId }, key)),
  );
  return wait?.text ? `Waiting for the GPU: ${wait.text}` : "Waiting for the GPU.";
}

/** Wait for every run in *keys* to end. `pictures`, in run order, holds null
 * for a run that failed; `failures` says why each failed. A failed run costs
 * only its own pictures, unless every run failed: that throws. *onProgress*
 * hears how far they have got, 0-1, at every poll. */
async function finished(keys, onProgress = null) {
  const mine = drawing;
  const done = new Map();
  const failures = [];
  // Lost answers in a row, per run: one blip costs each run one miss.
  const misses = new Map();
  while (alive && mine === drawing && done.size < keys.length) {
    for (const key of keys) {
      if (done.has(key)) continue;
      let outcome;
      try {
        outcome = await getRunOutcome(key);
        misses.delete(key);
      } catch (e) {
        // One lost answer must not throw away minutes of drawing.
        const missed = (misses.get(key) ?? 0) + 1;
        if (missed >= 3) throw e;
        misses.set(key, missed);
        continue;
      }
      if (outcome.status === "failed") {
        const why = outcome.message || "A run failed.";
        console.warn("A location run failed; the others go on", key, why);
        failures.push(why);
        done.set(key, null);
      }
      if (outcome.status === "completed") done.set(key, outcome.picture_ids || []);
    }
    // A stop while this poll was out must not hear one report more.
    if (mine === drawing) {
      heldUp.value = holdUp(keys.filter((key) => !done.has(key)));
      onProgress?.(runsFraction(keys, done));
    }
    if (done.size < keys.length) await sleep(POLL_MS);
  }
  if (!alive || mine !== drawing) throw new Error("Stopped.");
  heldUp.value = "";
  liveKeys = liveKeys.filter((key) => !keys.includes(key));
  if (failures.length === keys.length) throw new Error(failures[0]);
  return { pictures: keys.map((key) => done.get(key)), failures };
}

async function draw() {
  if (!source.value || working.value) return;
  const mine = drawing;
  working.value = true;
  error.value = "";
  phase.value = "working";
  try {
    heldUp.value = "";
    unrestored.value = [];
    rememberModel(model.value);
    if (model.value === "qwen") {
      await drawTurns(mine);
      return;
    }
    report("Getting the workflows ready…", 0, { count: shots.value.length, making: "views" });
    const { cards } = await listWorkflowCards();
    ifStopped(mine);
    const endsOnPicture = lastSource.value != null;
    const shotsCard = builtIn(cards, endsOnPicture ? SHOTS_FIRST_LAST_WORKFLOW : SHOTS_WORKFLOW);
    const restoreCard = builtIn(cards, RESTORE_WORKFLOW);
    const [shotInputs, restoreInputs, length] = await Promise.all([
      inputsOf(shotsCard.id),
      inputsOf(restoreCard.id),
      durationOf(shotsCard.id),
    ]);
    ifStopped(mine);
    if (!shotInputs.length || (endsOnPicture && shotInputs.length < 2) || restoreInputs.length < 2) {
      throw new Error("The More angles workflows have lost their picture inputs. Restore them from the built-in workflows.");
    }
    if (isNew.value && !broughtBack.has(source.value)) {
      await restoreScrapheap([source.value]);
      broughtBack.add(source.value);
    }
    const { prompt, seconds } = await buildLocationShotsPrompt({
      description: placeDescription.value,
      layout: layout.value,
      light: light.value,
      shots: shots.value,
      ...(endsOnPicture ? { last_picture: true } : {}),
    });

    ifStopped(mine);
    report("Filming the place…", 0.02);
    const videoKey = await start({
      workflow_id: shotsCard.id,
      prompt,
      inputs: endsOnPicture ? firstAndLast(shotInputs) : [{ ...pick(shotInputs[0]), picture_id: source.value }],
      // Two seconds a shot: more views, a longer video, not shorter shots.
      ...(length ? { values: [{ ...pick(length), value: seconds }] } : {}),
      count: 1,
      label: `More angles · ${placeName.value}`,
    });
    const {
      pictures: [videoPictures],
    } = await finished([videoKey], (f) => report("Filming the place…", 0.02 + 0.58 * f));
    videoId = videoPictures.at(-1);
    videoInSet = false;
    if (videoId == null) throw new Error("The video run made nothing.");

    report("Taking the new views out of the video…", 0.6);
    const taken = await takeLocationShots(videoId, shots.value.length, endsOnPicture);
    ifStopped(mine);
    frameIds = taken.picture_ids;

    const restoring = `Restoring ${frameIds.length} views…`;
    report(restoring, 0.62);
    // By the node's title: the slot label is an address, not a name.
    const frameSlot = restoreInputs.find((i) => /frame/i.test(i.title || "")) ?? restoreInputs[0];
    const originalSlot = restoreInputs.find((i) => i !== frameSlot);
    const restoreKeys = [];
    for (const frameId of frameIds) {
      restoreKeys.push(
        await start({
          workflow_id: restoreCard.id,
          inputs: [
            { ...pick(frameSlot), picture_id: frameId },
            { ...pick(originalSlot), picture_id: source.value },
          ],
          count: 1,
          hold: true,
          label: `More angles · ${placeName.value}`,
        }),
      );
      ifStopped(mine);
    }
    const { pictures, failures } = await finished(restoreKeys, (f) =>
      report(restoring, 0.62 + 0.36 * f),
    );
    // A restore that failed or made nothing costs its own view, not the draw.
    const pairs = frameIds
      .map((frameId, i) => ({ frame_id: frameId, restored_id: pictures[i]?.at(-1) ?? null }))
      .filter((pair) => pair.restored_id != null);
    if (!pairs.length) throw new Error(failures[0] || "A restore run made nothing.");
    const lost = frameIds.length - pairs.length;
    const whyLost = [...failures, ...Array(lost - failures.length).fill("A restore run made nothing.")];

    report("Checking each view…", 0.98);
    const { views: checked } = await checkLocationShots(source.value, pairs);
    ifStopped(mine);
    // A shot short or extra and the names no longer line up with the rows:
    // which one the model ran together is not known, so number them. A view
    // left out unrestored keeps the others' names and numbers where they were.
    const named = frameIds.length === shots.value.length;
    views.value = checked.map((view, i) => {
      const at = frameIds.indexOf(view.frame_id);
      const row = at >= 0 ? at : i;
      return { ...view, name: (named && PRESET_NAMES[shots.value[row]?.preset]) || `View ${row + 1}` };
    });
    unrestored.value = whyLost;
    kept.value = checked.filter((v) => v.ok).map((v) => v.restored_id);
    phase.value = "pick";
    report(`${views.value.length} new views to pick`, 1, { ready: true, making: null, count: null });
    settle(`The new views of ${placeName.value} are ready to pick.`);
  } catch (e) {
    // A run that failed leaves the others drawing: stop them too.
    for (const key of liveKeys) {
      stopRun(key).catch((err) => console.warn("Couldn't stop a More angles run", key, err));
    }
    liveKeys = [];
    if (!alive || e?.message === "Stopped.") return;
    console.warn("More angles failed", props.location?.id, e);
    // What the failed draw made is no use: to the Scrapheap with it.
    dropMade();
    error.value = `Couldn't draw more angles. ${errorMessage(e, "Please try again.")}`;
    phase.value = "describe";
    drawStore.report(
      isNew.value && candidates.value.length
        ? { status: "Wide pictures to choose from", fraction: 1, ready: true, making: null, count: null }
        : null,
    );
    settle(error.value, { level: "error" });
  } finally {
    if (mine === drawing) working.value = false;
  }
}

/** The views Qwen-Image 2.1 draws: the server turns the picture and imports
 * each turned picture (white where it shows nothing); a *Location Turn* run
 * per picture outpaints it. The turned pictures go like a video's frames. */
async function drawTurns(mine) {
  const sides = TURN_SIDES[turnSide.value];
  report("Getting the workflow ready…", 0, { count: sides.length, making: "views" });
  const { cards } = await listWorkflowCards();
  ifStopped(mine);
  const card = builtIn(cards, TURN_WORKFLOW);
  const [input] = await inputsOf(card.id);
  ifStopped(mine);
  if (!input) {
    throw new Error(`${TURN_WORKFLOW} has lost its picture input. Restore it from the built-in workflows.`);
  }
  // The first time, the server reads the room's camera: about a minute.
  report("Reading the camera…", 0.02);
  const { picture_ids: windows } = await turnLocationPicture(source.value, sides);
  if (mine !== drawing) {
    // Stopped while the server turned it: what it made is no use.
    deletePictures(windows).catch((e) => console.warn("Couldn't send unused turned pictures to the Scrapheap", windows, e));
    throw new Error("Stopped.");
  }
  frameIds = windows;
  const drawingViews = `Drawing ${windows.length} turned ${windows.length === 1 ? "view" : "views"}…`;
  report(drawingViews, 0.1);
  const keys = [];
  for (const windowId of windows) {
    keys.push(
      await start({
        workflow_id: card.id,
        inputs: [{ ...pick(input), picture_id: windowId }],
        count: 1,
        hold: true,
        label: `More angles · ${placeName.value}`,
      }),
    );
    ifStopped(mine);
  }
  const { pictures, failures } = await finished(keys, (f) => report(drawingViews, 0.1 + 0.9 * f));
  views.value = sides
    .map((side, i) => ({ restored_id: pictures[i]?.at(-1) ?? null, ok: true, reason: "", name: TURN_NAMES[side] }))
    .filter((view) => view.restored_id != null);
  if (!views.value.length) throw new Error(failures[0] || "The turn runs made nothing.");
  const lost = sides.length - views.value.length;
  unrestored.value = [...failures, ...Array(Math.max(lost - failures.length, 0)).fill("A run made nothing.")];
  kept.value = views.value.map((view) => view.restored_id);
  phase.value = "pick";
  report(`${views.value.length} new views to pick`, 1, { ready: true, making: null, count: null });
  settle(`The new views of ${placeName.value} are ready to pick.`);
}

const pick = (input) => ({ slot_label: input.slot_label, input_name: input.input_name });

// The selection before the latest click, for a double-click to put back.
let beforeClick = null;

/** A click picks the picture to film from; Ctrl+click (More angles) a second
 * the video ends on, and again takes it away. A new location's wide pictures
 * are takes of a place, not views of one, so there it is one. */
function pickSource(pid, event) {
  // The second click of a double-click puts back the selection the first one
  // changed, so the double-click zoom leaves the start and the end as they were.
  if (event?.detail > 1) {
    if (beforeClick) {
      source.value = beforeClick.source;
      lastSource.value = beforeClick.lastSource;
    }
    beforeClick = null;
    return;
  }
  beforeClick = { source: source.value, lastSource: lastSource.value };
  // Only the video can end on a second picture.
  const adding = !isNew.value && model.value === "minimax" && (event?.ctrlKey || event?.metaKey);
  if (!adding) {
    source.value = pid;
    lastSource.value = null;
  } else if (pid === lastSource.value) {
    lastSource.value = null;
  } else if (pid === source.value) {
    source.value = lastSource.value ?? pid;
    lastSource.value = null;
  } else {
    lastSource.value = pid;
  }
}

/** The zoom's "Start from this one": it becomes the start, and the end the
 * owner picked stays, unless it is this very picture. */
function startFrom(pid) {
  if (pid === lastSource.value) lastSource.value = null;
  source.value = pid;
}

/** The first-and-last shots workflow's two inputs, by their nodes' titles:
 * the one that names the last shot takes the second picture. */
function firstAndLast(inputs) {
  const last = inputs.find((i) => /last/i.test(i.title || "")) ?? inputs[1];
  const first = inputs.find((i) => i !== last);
  return [
    { ...pick(first), picture_id: source.value },
    { ...pick(last), picture_id: lastSource.value },
  ];
}

/** The shots workflow's duration in seconds, by its node's title, or null
 * when it has none to set (the video then keeps the length it ships with). */
async function durationOf(workflowId) {
  try {
    const { nodes } = await getWorkflowFormInputs(workflowId);
    for (const node of nodes || []) {
      if (!/duration/i.test(node.title || "")) continue;
      const value = (node.inputs || []).find((i) => i.input_name === "value");
      if (value) return value;
    }
    console.warn("The shots workflow has no duration to set; its video keeps its length", workflowId);
  } catch (e) {
    console.warn("Couldn't read the shots workflow's inputs; its video keeps its length", workflowId, e);
  }
  return null;
}

/** A new location's set: the picture started from, the kept views and the
 * video. Made first, so a name already taken stops before anything moves;
 * the other wide pictures stay in the Scrapheap. */
async function useNew() {
  if (!madeSet) {
    try {
      ({ picture_set: madeSet } = await createPictureSet({
        name: placeName.value,
        description: placeDescription.value,
      }));
      nameTaken.value = false;
    } catch (e) {
      // Only a 409 is the name: anything else is tried again with it as it is.
      nameTaken.value = e?.response?.status === 409;
      console.warn("Couldn't make the new location's set", placeName.value, e);
      error.value = `Couldn't make the set ${placeName.value}. ${errorMessage(e, "Please try again.")}${
        nameTaken.value ? " Change the name above, then Use again." : ""
      }`;
      return;
    }
  }
  const set = madeSet;
  // A location of the chosen picture alone was never filmed: no video.
  const ids = [source.value, videoId, ...kept.value].filter((id) => id != null);
  await restoreScrapheap([source.value, ...kept.value]);
  // The kept views and the start picture go back with a Discard until they
  // are in the set: a Use that fails and is then discarded sends them back.
  for (const id of kept.value) broughtBack.add(id);
  await bulkAddPicturesToSet(set.id, ids);
  videoInSet = true;
  broughtBack.delete(source.value);
  for (const id of kept.value) broughtBack.delete(id);
  // The set is the location: the Studio lists it as one (#2819), once it
  // holds the pictures, so a Use that fails leaves no empty location there.
  try {
    await listSetInStudio(set.id, "location");
  } catch (e) {
    console.warn("Couldn't list the new location in the Studio", set.id, e);
  }
  if (frameIds.length) await deletePictures(frameIds);
  // The video is the location's now: no Discard may take it.
  videoId = null;
  videoInSet = false;
  frameIds = [];
  sendBack([...broughtBack]);
  candidates.value = [];
  views.value = [];
  // A location is made: the next one starts from a blank draft.
  name.value = "";
  description.value = "";
  widePrompt.value = "";
  phase.value = "place";
  drawStore.report(null);
  emit("done", kept.value.length, set, ids);
  emit("close");
}

/** A new location of the chosen wide picture alone: no video, no views. */
function useAlone() {
  if (!isNew.value || phase.value !== "describe" || !source.value) return;
  return use();
}

async function use() {
  if (working.value) return;
  working.value = true;
  error.value = "";
  try {
    if (isNew.value) {
      await useNew();
      return;
    }
    if (kept.value.length) await restoreScrapheap([...kept.value]);
    // Back to the Scrapheap with a Discard until they are in the location.
    for (const id of kept.value) broughtBack.add(id);
    // Qwen-Image 2.1's views come with no video.
    await bulkAddPicturesToSet(
      props.location.id,
      [videoId, ...kept.value].filter((id) => id != null),
    );
    // The video is the location's now: no Discard may take it, even if the
    // frames' cleanup below fails.
    videoInSet = true;
    for (const id of kept.value) broughtBack.delete(id);
    if (frameIds.length) await deletePictures(frameIds);
    // The video is the location's now: no Discard may take it.
    videoId = null;
    videoInSet = false;
    frameIds = [];
    // A view kept by a Use that failed, then dropped before this one.
    sendBack([...broughtBack]);
    views.value = [];
    phase.value = "describe";
    drawStore.report(null);
    emit("done", kept.value.length);
    emit("close");
  } catch (e) {
    const what = kept.value.length ? "the views" : "the picture";
    error.value = `Couldn't put ${what} in ${placeName.value}. ${errorMessage(e, "Please try again.")}`;
  } finally {
    working.value = false;
  }
}
</script>

<style scoped>
.la {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.la-section {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

/* Four across the 2xl dialog: each about eight times the area of the old
   96x64 tile, big enough to judge before zooming. */
.la-sources {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}

.la-tile {
  position: relative;
}

/* The chosen tile carries its ring on its own border and a check mark that
   is added, not restyled: a box-shadow change alone was not repainted until
   the window lost and regained focus. */
.la-source {
  position: relative;
  display: block;
  width: 100%;
  aspect-ratio: 16 / 9;
  padding: 0;
  overflow: hidden;
  border: 2px solid transparent;
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-input-background));
  cursor: pointer;
}

.la-source img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.la-source--on {
  border-color: var(--active-bar);
}

.la-source:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--space-1);
}

.la-source__end {
  position: absolute;
  top: var(--space-2);
  right: var(--space-2);
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  line-height: 20px;
}

.la-source__ck {
  position: absolute;
  top: var(--space-2);
  right: var(--space-2);
  width: 20px;
  height: 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
}

/* The sheet step's zoom control (.cs-mag), on these tiles. */
.la-mag {
  position: absolute;
  right: var(--space-3);
  bottom: var(--space-3);
  width: 28px;
  height: 28px;
  display: grid;
  place-items: center;
  padding: 0;
  border: 0;
  border-radius: var(--radius-sm);
  background: var(--scrim-photo);
  color: rgb(var(--v-theme-on-dark-surface));
  cursor: zoom-in;
  opacity: 0;
  transition: opacity var(--dur-1) var(--ease-standard);
}

.la-tile:hover .la-mag,
.la-mag:focus-visible,
.la-source:focus-visible + .la-mag {
  opacity: 1;
}

.la-mag:hover,
.la-mag:focus-visible {
  background: var(--scrim-photo-strong);
}

.la-mag:hover {
  box-shadow: 0 0 0 2px rgb(var(--v-theme-on-dark-surface));
}

@media (hover: none) {
  .la-mag {
    opacity: 1;
  }
}

.la-shot {
  display: flex;
  gap: var(--space-2);
}

.la-count-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.la-shot__preset {
  flex: 0 0 160px;
}

.la-shot__words {
  flex: 1;
  min-width: 0;
}

.la-hint {
  margin: 0;
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* How far the draw has got: the sheet dialog's run bar. */
.la-progress {
  height: 4px;
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.12);
  overflow: hidden;
}

.la-progress > span {
  display: block;
  height: 100%;
  background: rgb(var(--v-theme-primary));
  transition: width var(--dur-3) var(--ease-standard);
}

.la-working {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: 120px;
  justify-content: center;
  font-size: var(--text-sm);
}

.la-spin {
  width: var(--space-5);
  height: var(--space-5);
  border-radius: var(--radius-pill);
  border: 2px solid rgba(var(--v-theme-on-surface), 0.2);
  border-top-color: rgb(var(--v-theme-on-surface));
  animation: la-turn 0.9s linear infinite;
}

@keyframes la-turn {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .la-spin {
    animation: none;
  }
}

.la-views {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}

.la-view {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.la-view__foot {
  cursor: pointer;
}

.la-view--original .la-view__foot {
  cursor: default;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* The prompt the place is drawn with: read-only, so text on the surface
   rather than a field, set apart by a rule instead of an input's box. */
.la-prompt {
  margin: 0;
  padding: var(--space-1) 0 var(--space-1) var(--space-3);
  border-left: 2px solid rgb(var(--v-theme-border));
  font-size: var(--text-sm);
  line-height: var(--leading-body);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  white-space: pre-wrap;
}

.la-prompt-tools {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-2);
}

.la-redo {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.la-redo > summary {
  cursor: pointer;
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), 0.75);
}

.la-redo[open] > summary {
  margin-bottom: var(--space-2);
}

.la-view img {
  width: 100%;
  aspect-ratio: 16 / 9;
  object-fit: cover;
  border-radius: var(--radius-sm);
}

.la-view__foot {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-xs);
}

.la-view--bad .la-view__foot {
  color: rgb(var(--v-theme-warning));
}

.la-error {
  margin: 0;
  color: rgb(var(--v-theme-error));
  font-size: var(--text-sm);
}
</style>
