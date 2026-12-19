<template>
  <!-- A layer's own sliders, open under its row in the set. Moles are placed on
       the open picture; freckles and blemishes are sliders and a count. Every
       change is drawn on the picture's preview before it is saved. -->
  <!-- Saves by itself: the section saves a change when the changes pause, when a slider is let go, or when
       the pane closes. A change to a slider bubbles up as `settle`. -->
  <div class="skin-layer" data-testid="skin-layer-editor" @change="emit('settle')">

    <div v-if="otherSets.length" class="skin-layer__shared" role="note">
      <v-icon size="16" aria-hidden="true">mdi-link-variant</v-icon>
      <div>
        <p>
          Also in {{ otherNames }}. Saving changes them too.
        </p>
        <button
          v-if="layer"
          type="button"
          class="skin-layer__copy"
          data-testid="skin-layer-copy"
          @click="emit('copy')"
        >
          Make a copy for {{ setName }} only
        </button>
      </div>
    </div>

    <!-- Moles: numbered list, rings on the picture, a size per mole. -->
    <template v-if="kind === 'moles'">
      <div class="skin-layer__stage">
        <img
          ref="imgRef"
          class="skin-layer__image"
          :src="pictureSrc"
          alt="The open picture. Click the face to add a mole."
          @load="onImageLoad"
          @click="onStageClick"
        />
        <svg
          v-if="natural.w"
          class="skin-layer__rings"
          :viewBox="`0 0 ${natural.w} ${natural.h}`"
          aria-hidden="true"
        >
          <g
            v-for="mark in marks"
            :key="mark.index"
            class="skin-layer__mark"
            :class="{ 'skin-layer__mark--selected': mark.selected }"
            :data-testid="mark.selected ? 'skin-layer-mark-selected' : 'skin-layer-mark'"
          >
            <circle class="skin-layer__halo" :cx="mark.x" :cy="mark.y" :r="mark.r" />
            <circle class="skin-layer__ring" :cx="mark.x" :cy="mark.y" :r="mark.r" />
            <text
              class="skin-layer__label"
              :x="mark.labelX"
              :y="mark.labelY"
              :text-anchor="mark.labelAnchor"
              :font-size="markUnit * 3.5"
            >
              {{ mark.index + 1 }}
            </text>
          </g>
        </svg>
      </div>
      <p class="skin-layer__hint">Click the face to add a mole. Up to {{ maxMoles }}.</p>
      <ol class="skin-layer__moles" aria-label="Moles">
        <li
          v-for="(mole, index) in moles"
          :key="index"
          :class="{ 'skin-layer__row--selected': index === selected }"
        >
          <button
            type="button"
            class="skin-layer__mole"
            :aria-pressed="index === selected ? 'true' : 'false'"
            @click="selected = index"
          >
            <span class="skin-layer__num">{{ index + 1 }}</span>
            <span class="skin-layer__part">{{ mole.part || "Place not named" }}</span>
            <span class="skin-layer__size">{{ fmtMm(mole.d_mm) }} mm</span>
          </button>
          <button
            type="button"
            class="skin-layer__remove"
            :aria-label="`Remove mole ${index + 1}`"
            @click="removeMole(index)"
          >
            <v-icon size="16" aria-hidden="true">mdi-close</v-icon>
          </button>
        </li>
      </ol>
      <label v-if="selectedMole && sizeRange" class="skin-layer__field">
        <span>Mole {{ selected + 1 }} size</span>
        <input
          v-model.number="selectedMole.d_mm"
          type="range"
          :min="sizeRange.min"
          :max="sizeRange.max"
          step="0.1"
          :aria-valuetext="`${fmtMm(selectedMole.d_mm)} mm`"
          data-testid="skin-layer-mole-size"
        />
        <output>{{ fmtMm(selectedMole.d_mm) }} mm</output>
      </label>
    </template>

    <!-- Freckles: one slider per dial the server gives limits for, then the two-ended sliders (each freckle
         takes its own size, darkness and colour between the two ends). Each row: its name and value on one
         line, the slider the panel's full width below; all drawn alike. -->
    <template v-if="kind === 'freckles'">
      <!-- The three looks measured on real faces (Subtle, Medium, Full) set every slider below; moving any
           slider makes it Custom. -->
      <Segmented
        v-if="presetOptions"
        v-model="preset"
        :options="presetOptions"
        full
        aria-label="Freckle look"
        class="skin-layer__presets"
        data-testid="skin-layer-presets"
      />
      <label v-for="dial in freckleDials" :key="dial.key" class="skin-layer__field skin-layer__field--stacked">
        <span>{{ dial.label }}</span>
        <output>
          <span
            v-if="dial.key === 'colour' && colourSwatch"
            class="colour-mark skin-layer__colour-mark"
            :style="{ '--swatch': colourSwatch }"
            aria-hidden="true"
            data-testid="skin-layer-colour-mark"
          ></span>
          {{ fmt(dials[dial.key]) }}
        </output>
        <span class="skin-layer__range skin-layer__range--single" :style="singleFill(dial.key)">
          <input
            v-model.number="dials[dial.key]"
            type="range"
            :min="limits.freckles[dial.key][0]"
            :max="limits.freckles[dial.key][1]"
            step="0.01"
            :data-testid="`skin-layer-${dial.key}`"
          />
        </span>
      </label>
      <div
        v-for="dial in freckleRanges"
        :key="dial.key"
        class="skin-layer__field skin-layer__field--stacked"
        role="group"
        :aria-label="dial.label"
      >
        <span>{{ dial.label }}</span>
        <output>
          <template v-if="dial.key === 'colours' && rangeSwatches">
            <span
              v-for="(swatch, i) in rangeSwatches"
              :key="i"
              class="colour-mark skin-layer__colour-mark"
              :style="{ '--swatch': swatch }"
              aria-hidden="true"
            ></span>
          </template>
          <template v-else>{{ fmt(ranges[dial.key][0]) }}–{{ fmt(ranges[dial.key][1]) }}</template>
        </output>
        <div class="skin-layer__range" :style="rangeFill(dial.key)">
          <input
            v-for="end in [0, 1]"
            :key="end"
            v-model.number="ranges[dial.key][end]"
            type="range"
            :min="limits.freckles[dial.key][0]"
            :max="limits.freckles[dial.key][1]"
            step="0.01"
            :class="{ 'skin-layer__range-end--passive': end === 1 && endsMeet(dial.key) }"
            :aria-label="`${dial.label}, ${end ? 'high' : 'low'} end`"
            :data-testid="`skin-layer-${dial.key}-${end ? 'high' : 'low'}`"
            @input="keepOrder(dial.key, end)"
          />
        </div>
      </div>
    </template>

    <!-- Blemishes: a count, size, light angle and a reshuffle. -->
    <template v-if="kind === 'blemishes'">
      <label class="skin-layer__field">
        <span>Count</span>
        <input
          v-model.number="count"
          type="range"
          :min="limits.blemish_count[0]"
          :max="limits.blemish_count[1]"
          step="1"
          data-testid="skin-layer-count"
        />
        <output>{{ count }}</output>
      </label>
      <label v-if="scaleRange" class="skin-layer__field">
        <span>Size</span>
        <input
          v-model.number="sizeScale"
          type="range"
          :min="scaleRange[0]"
          :max="scaleRange[1]"
          step="0.01"
          :aria-valuetext="`${Math.round(sizeScale * 100)}%`"
          data-testid="skin-layer-blemish-size"
        />
        <output>{{ Math.round(sizeScale * 100) }}%</output>
      </label>
      <label v-if="angleRange" class="skin-layer__field">
        <span>Light angle</span>
        <input
          v-model.number="lightAngle"
          type="range"
          :min="angleRange.min"
          :max="angleRange.max"
          step="1"
          :aria-valuetext="`${lightAngle} degrees`"
          data-testid="skin-layer-light-angle"
        />
        <output>{{ lightAngle }}°</output>
      </label>
      <button
        type="button"
        class="skin-layer__copy"
        data-testid="skin-layer-reshuffle"
        @click="emit('reshuffle')"
      >
        Reshuffle
      </button>
    </template>

    <p v-if="error || saveError" class="skin-layer__error" role="alert">{{ error || saveError }}</p>

    <footer class="skin-layer__footer">
      <!-- The research the freckles are drawn from, as a PDF on the website: opens outside the app. -->
      <a
        v-if="kind === 'freckles'"
        class="skin-layer__about"
        :href="FRECKLE_RESEARCH_PDF"
        target="_blank"
        rel="noopener noreferrer"
        aria-label="How we create freckles (PDF, on pixlstash.dev)"
        data-testid="skin-layer-about"
      >
        How?
        <v-icon size="12" aria-hidden="true">mdi-open-in-new</v-icon>
      </a>
    </footer>
  </div>
</template>

<script setup>
import { computed, reactive, ref, watch } from "vue";
import { VIcon } from "vuetify/components";
import Segmented from "../widgets/Segmented.vue";
import { faceMapForPicture } from "../../api/skinDetail.js";
import { errorMessage } from "../../utils/apiError.js";

/**
 * @prop layer - the Layer being edited (a just-added one included).
 * @prop kind - "moles" | "freckles" | "blemishes".
 * @prop pictureSrc - the picture's own URL (from the api layer), for moles.
 * @emits draft(settings) - on every slider or mole change, the unsaved settings for the preview:
 *   the freckle dials (`{amount, nose, size, uneven, colour}`), `{moles: [{u, v, d_mm}]}` or
 *   `{count, size_scale, light_angle}` (dials only when the server gives their limits).
 * @emits baseline(settings) - the settings the editor shows as saved: on opening, and when the layer is read again.
 * @emits settle - a slider was let go: save the pending settings now.
 * @emits copy, reshuffle
 */
const props = defineProps({
  layer: { type: Object, required: true },
  kind: { type: String, required: true },
  characterId: { type: Number, required: true },
  pictureId: { type: [Number, String], default: null },
  pictureSrc: { type: String, default: "" },
  setName: { type: String, default: "" },
  otherSets: { type: Array, default: () => [] },
  limits: { type: Object, required: true },
  /** A change is waiting to be saved: the layer is not read into the sliders until it is. */
  unsaved: { type: Boolean, default: false },
  /** The message of a save that failed while this pane is open. */
  saveError: { type: String, default: "" },
});
const emit = defineEmits(["draft", "baseline", "settle", "copy", "reshuffle"]);

const imgRef = ref(null);
const natural = ref({ w: 0, h: 0 });
const selected = ref(0);
const error = ref("");
const rings = ref([]);
const moles = ref([]);
// The freckle dials in the order they are shown; one the server gives no limits for is left out. Size and
// Colour are two-ended sliders when the server gives their ranges (FRECKLE_RANGES); the single dials then hide.
const FRECKLE_DIALS = [
  { key: "amount", label: "Amount" },
  { key: "nose", label: "Nose" },
  { key: "size", label: "Size" },
  { key: "uneven", label: "Unevenness" },
  { key: "edges", label: "Edges (smooth to frayed)" },
  { key: "paler", label: "Large ones paler" },
  { key: "colour", label: "Colour" },
];
const FRECKLE_RANGES = [
  { key: "sizes_mm", label: "Size (mm)", replaces: "size" },
  { key: "darkness", label: "Darkness" },
  { key: "colours", label: "Colour", replaces: "colour" },
];
const isRange = (key) => Array.isArray(props.limits.freckles?.[key]?.[2]);
const freckleRanges = computed(() => FRECKLE_RANGES.filter((d) => isRange(d.key)));
const freckleDials = computed(() =>
  FRECKLE_DIALS.filter(
    (d) =>
      Array.isArray(props.limits.freckles?.[d.key]) &&
      !freckleRanges.value.some((r) => r.replaces === d.key),
  ),
);
const ranges = reactive(
  Object.fromEntries(
    FRECKLE_RANGES.map(({ key }) => [key, [...(props.layer?.[key] ?? props.limits.freckles?.[key]?.[2] ?? [0, 0])]]),
  ),
);
/** Keep the low end at or below the high end: the end being dragged pushes the other. */
function keepOrder(key, end) {
  const r = ranges[key];
  if (r[0] > r[1]) r[end ? 0 : 1] = r[end];
}
/** The two ends sit on one value above the slider's bottom: the high end's thumb, drawn on top, lets the pointer
 * through to the low end's, so the pair can be pulled apart from either side (at the bottom only the high end
 * can move, and keeps it). */
function endsMeet(key) {
  const r = ranges[key];
  return Number(r[0]) >= Number(r[1]) && Number(r[1]) > props.limits.freckles[key][0];
}
/** v's place along the slider, 0..1. */
function fracOf(key, v) {
  const [min, max] = props.limits.freckles[key];
  return Math.min(Math.max((Number(v) - min) / (max - min || 1), 0), 1);
}
/** The track's filled span between the two ends, as places along the slider. */
function rangeFill(key) {
  return { "--lo": fracOf(key, ranges[key][0]), "--hi": fracOf(key, ranges[key][1]) };
}
/** A single slider's track, filled from its start to its value: drawn as the two-ended ones are. */
function singleFill(key) {
  return { "--lo": 0, "--hi": fracOf(key, dials[key]) };
}
// The freckle colour at each end of the Colour range, from the server's swatches (one per 0.01 step from 0).
const rangeSwatches = computed(() => {
  const swatches = props.layer?.colour_swatches;
  if (!Array.isArray(swatches) || !swatches.length) return null;
  return ranges.colours.map((c) => {
    const i = Math.round(Number(c) * 100);
    return swatches[Math.min(Math.max(i, 0), swatches.length - 1)];
  });
});
const dials = reactive(
  Object.fromEntries(
    FRECKLE_DIALS.map(({ key }) => [key, props.layer?.[key] ?? props.limits.freckles?.[key]?.[2] ?? 0]),
  ),
);
// The freckle colour at the Colour slider's value, from the server's swatches (one per 0.01 step).
const colourSwatch = computed(() => {
  const swatches = props.layer?.colour_swatches;
  if (!Array.isArray(swatches) || !swatches.length) return "";
  const i = Math.round(Number(dials.colour) * 100);
  return swatches[Math.min(Math.max(i, 0), swatches.length - 1)];
});
const count = ref(props.limits.blemish_count?.[2] ?? 3);
const scaleRange = computed(() => props.limits.blemishes?.size_scale);
const sizeScale = ref(scaleRange.value?.[2] ?? 1);
// How far above the picture's side light the blemishes are lit, in degrees. A layer saved before the
// dial has none and opens at the default; saving it gives the layer the new lighting.
const angleRange = computed(() => {
  const r = props.limits.blemishes?.light_angle;
  return Array.isArray(r) && r.length >= 3 ? { min: r[0], max: r[1], default: r[2] } : null;
});
const lightAngle = ref(props.layer?.light_angle ?? angleRange.value?.default ?? 0);
const maxMoles = computed(() => props.limits.max_moles ?? 3);
const sizeRange = computed(() => {
  const r = props.limits.moles_d_mm;
  return Array.isArray(r) && r.length >= 2 ? { min: r[0], max: r[1] } : null;
});
const selectedMole = computed(() => moles.value[selected.value] ?? null);
// One percent of the picture's width, in picture pixels: the marks are sized in
// it so a 2 mm mole still gets a mark you can see at any picture size.
const markUnit = computed(() => natural.value.w / 100);
// A mark per mole, the selected one last so it draws on top. A mole's own ring
// is often a few pixels, so every mark has a floor and the selected one a
// bigger one: the selection is the mark's size, colour and weight, not its hue alone.
const marks = computed(() => {
  const u = markUnit.value;
  const all = rings.value.map((ring, index) => {
    const isSelected = index === selected.value;
    const r = isSelected ? Math.max(ring.d / 2 + u, 3 * u) : Math.max(ring.d / 2, 1.5 * u);
    // The number goes up and to the right, or to the left near the right edge,
    // and never above the picture's top.
    const right = ring.x + r + 5 * u <= natural.value.w;
    return {
      index,
      x: ring.x,
      y: ring.y,
      r,
      selected: isSelected,
      labelX: right ? ring.x + r + u : ring.x - r - u,
      labelAnchor: right ? "start" : "end",
      labelY: Math.max(ring.y - r, 2 * u),
    };
  });
  return [...all.filter((m) => !m.selected), ...all.filter((m) => m.selected)];
});
const otherNames = computed(() => props.otherSets.map((s) => s.name).join(" and "));

function fmt(v) {
  return v == null || Number.isNaN(Number(v)) ? "" : Number(v).toFixed(2);
}
function fmtMm(v) {
  return v == null ? "" : Number(v).toFixed(1);
}

// Keep the draft in step with the layer the drill-in was opened on.
watch(
  () => props.layer,
  (layer) => {
    if (props.unsaved) return;
    moles.value = (layer?.moles ?? []).map((m) => ({ ...m }));
    selected.value = 0;
    if (layer) {
      // A layer without a setting opens at the default, never at the last layer's value: saving would copy it.
      for (const { key } of FRECKLE_DIALS) dials[key] = layer[key] ?? props.limits.freckles?.[key]?.[2] ?? 0;
      for (const { key } of FRECKLE_RANGES)
        ranges[key] = [...(Array.isArray(layer[key]) ? layer[key] : (props.limits.freckles?.[key]?.[2] ?? [0, 0]))];
      // An existing blemish layer opens at its own count, so saving keeps it.
      if (Array.isArray(layer.blemishes)) count.value = layer.blemishes.length;
      if (layer.kind === "blemishes") {
        sizeScale.value = layer.size_scale ?? scaleRange.value?.[2] ?? 1;
        lightAngle.value = layer.light_angle ?? angleRange.value?.default ?? 0;
      }
    }
    // What the sliders now show is what is saved: the section keeps it for the row's Undo.
    emit("baseline", settings());
  },
  { immediate: true },
);

// A size change moves the ring, so the picture's rings are asked again.
watch(
  () => moles.value.map((m) => m.d_mm).join(","),
  () => refreshRings(),
);

/** The unsaved settings the preview draws. */
function settings() {
  if (props.kind === "moles") return { moles: moles.value.map(({ u, v, d_mm }) => ({ u, v, d_mm })) };
  if (props.kind === "freckles") {
    return {
      ...Object.fromEntries(freckleDials.value.map(({ key }) => [key, Number(dials[key])])),
      ...Object.fromEntries(freckleRanges.value.map(({ key }) => [key, ranges[key].map(Number)])),
    };
  }
  const body = { count: Number(count.value) };
  if (scaleRange.value) body.size_scale = Number(sizeScale.value);
  if (angleRange.value) body.light_angle = Number(lightAngle.value);
  return body;
}

watch(
  () => JSON.stringify(settings()),
  () => emit("draft", settings()),
);

// The freckle presets the server gives (each a set of slider values), then Custom: whatever matches none.
const PRESET_LABELS = { subtle: "Subtle", medium: "Medium", full: "Full" };
// The research the freckles are drawn from, on the website: opens outside the app.
const FRECKLE_RESEARCH_PDF = "https://pixlstash.dev/freckle-distributions.pdf";
const presetOptions = computed(() => {
  const presets = props.limits.freckle_presets;
  if (!presets || !Object.keys(presets).length) return null;
  return [
    ...Object.keys(presets).map((id) => ({ id, label: PRESET_LABELS[id] ?? id, testid: `skin-layer-preset-${id}` })),
    // An icon: four words do not fit the side panel's width.
    { id: "custom", label: "Custom", icon: "tune-variant", iconOnly: true, testid: "skin-layer-preset-custom" },
  ];
});
const same = (a, b) =>
  Array.isArray(b) ? Array.isArray(a) && b.every((x, i) => Math.abs(Number(a[i]) - x) < 1e-6) : Math.abs(Number(a) - b) < 1e-6;
/** The preset the sliders show now, or custom. */
function matchingPreset() {
  const presets = props.limits.freckle_presets ?? {};
  const found = Object.entries(presets).find(([, values]) =>
    Object.entries(values).every(([key, v]) => same(key in ranges ? ranges[key] : dials[key], v)),
  );
  return found ? found[0] : "custom";
}
const preset = ref(matchingPreset());
// Any slider move re-reads the preset, so a change from a preset's values shows Custom.
watch(
  () => JSON.stringify(settings()),
  () => {
    preset.value = matchingPreset();
  },
);
watch(preset, (id) => {
  const values = props.limits.freckle_presets?.[id];
  if (!values) return;
  for (const [key, v] of Object.entries(values)) {
    if (Array.isArray(v)) ranges[key] = [...v];
    else dials[key] = v;
  }
});

// Only the newest asking may set the rings: a slider drag sends several.
let ringsSeq = 0;

/** Ask the server where the moles sit on the picture, for the rings. */
async function refreshRings() {
  const seq = (ringsSeq += 1);
  if (!props.pictureId || !moles.value.length || !natural.value.w) {
    rings.value = [];
    return;
  }
  try {
    const answer = await faceMapForPicture(props.pictureId, {
      character_id: props.characterId,
      to_picture: moles.value.map((m) => ({ u: m.u, v: m.v, d_mm: m.d_mm })),
    });
    if (seq !== ringsSeq) return;
    rings.value = (answer.to_picture ?? []).map((p) => ({ x: p.x, y: p.y, d: p.d_px }));
  } catch (e) {
    if (seq !== ringsSeq) return;
    console.error("Couldn't place the mole rings on the picture", e);
    error.value = "The moles could not be placed on this picture.";
    rings.value = [];
  }
}

function onImageLoad(event) {
  natural.value = {
    w: event.target.naturalWidth,
    h: event.target.naturalHeight,
  };
  refreshRings();
}

/** A click on the face adds a mole where it was pointed at (picture pixels). */
async function onStageClick(event) {
  if (moles.value.length >= maxMoles.value) return;
  const img = imgRef.value;
  if (!img || !natural.value.w) return;
  const rect = img.getBoundingClientRect();
  const x = ((event.clientX - rect.left) / rect.width) * natural.value.w;
  const y = ((event.clientY - rect.top) / rect.height) * natural.value.h;
  await addMoleAt(x, y);
}

async function addMoleAt(x, y) {
  error.value = "";
  // A new mole starts at the size the server gives as the default (mm on
  // the face, not a share of the picture); the size slider changes it after.
  const dMm = props.limits.moles_d_mm?.[2];
  try {
    const answer = await faceMapForPicture(props.pictureId, {
      character_id: props.characterId,
      to_map: [{ x, y, d_px: 1 }],
    });
    const found = answer.to_map?.[0];
    if (!found) return;
    const d_mm = typeof dMm === "number" ? dMm : found.d_mm;
    moles.value = [...moles.value, { u: found.u, v: found.v, d_mm, part: found.part }];
    selected.value = moles.value.length - 1;
    await refreshRings();
  } catch (e) {
    console.error("Couldn't add a mole on this face", e);
    error.value = errorMessage(e, "That spot is not on a face that can be mapped.");
  }
}

function removeMole(index) {
  moles.value = moles.value.filter((_, i) => i !== index);
  selected.value = Math.max(0, Math.min(selected.value, moles.value.length - 1));
  refreshRings();
}

</script>

<style scoped>
.skin-layer {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-3);
}

.skin-layer__shared {
  display: flex;
  gap: var(--space-2);
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
}

.skin-layer__shared p {
  margin: 0;
}

.skin-layer__copy {
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-xs);
  text-decoration: underline;
  cursor: pointer;
}

.skin-layer__copy:focus-visible,
.skin-layer__mole:focus-visible,
.skin-layer__remove:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}

.skin-layer__stage {
  position: relative;
  line-height: 0;
}

.skin-layer__image {
  display: block;
  width: 100%;
  height: auto;
  cursor: crosshair;
}

.skin-layer__rings {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  overflow: visible;
  pointer-events: none;
}

/* Marks sit on an arbitrary photo, so they use the colours made for a dark
   chip (identical in both themes) over a dark halo, never the theme's own ink.
   A mole is a light dashed ring with its number; the selected one is a larger,
   thicker, solid olive ring with a bold number, drawn on top. */
.skin-layer__halo,
.skin-layer__ring {
  fill: none;
  vector-effect: non-scaling-stroke;
}

.skin-layer__halo {
  stroke: var(--scrim-photo);
  stroke-width: 4;
}

.skin-layer__ring {
  stroke: rgb(var(--v-theme-on-dark-surface));
  stroke-width: 1.5;
  stroke-dasharray: 4 3;
}

.skin-layer__label {
  fill: rgb(var(--v-theme-on-dark-surface));
  stroke: var(--scrim-photo-strong);
  stroke-width: 3;
  paint-order: stroke;
  dominant-baseline: middle;
  font-weight: var(--weight-medium);
  font-variant-numeric: tabular-nums;
}

.skin-layer__mark--selected .skin-layer__halo {
  stroke: var(--scrim-photo-strong);
  stroke-width: 7;
}

.skin-layer__mark--selected .skin-layer__ring {
  stroke: rgb(var(--v-theme-dark-surface-primary));
  stroke-width: 3;
  stroke-dasharray: none;
}

.skin-layer__mark--selected .skin-layer__label {
  font-weight: var(--weight-semibold);
}

.skin-layer__moles {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  margin: 0;
  padding: 0;
  list-style: none;
}

.skin-layer__moles li {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

/* The selected row is the selection mark (style.css): the olive wash under the
   whole row, the remove button included, and the olive left edge. Words stay ink. */
/* Hover is a layer over the row, so on the selected row it adds to the wash
   rather than patching it. */
.skin-layer__moles li:hover {
  background-image: var(--hover-neutral);
}

.skin-layer__moles li.skin-layer__row--selected {
  background-color: var(--active-wash);
  box-shadow: var(--selection-edge);
  color: var(--active-text);
}

.skin-layer__row--selected .skin-layer__part {
  font-weight: var(--weight-medium);
}

.skin-layer__mole {
  display: flex;
  flex: 1;
  align-items: center;
  gap: var(--space-3);
  min-height: var(--control-h-sm);
  padding: 0 var(--space-3);
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--text-sm);
  text-align: left;
  cursor: pointer;
}

.skin-layer__num {
  width: 1.5em;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}

.skin-layer__part {
  flex: 1;
  min-width: 0;
}

.skin-layer__size {
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
  opacity: var(--opacity-text-secondary);
}

.skin-layer__remove {
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
}

.skin-layer__field {
  display: grid;
  grid-template-columns: 6.5rem 1fr 3.5rem;
  align-items: center;
  gap: var(--space-3);
  font-size: var(--text-sm);
}

.skin-layer__field output {
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

/* A freckle row: the name and the value on one line, the slider the panel's full width below. */
.skin-layer__presets {
  margin-bottom: var(--space-1);
}

.skin-layer__field--stacked {
  grid-template-columns: 1fr auto;
  row-gap: var(--space-2);
}
.skin-layer__field--stacked .skin-layer__range {
  grid-column: 1 / -1;
}

/* A freckle slider: one or two native range inputs over one track. The wrapper draws the track and the filled
   span between --lo and --hi (places along the slider, 0..1); the inputs keep only their handles, which alone
   take the pointer. */
.skin-layer__range {
  display: block;
  position: relative;
  height: var(--space-5);
  --range-track: 7px;
  --range-thumb: 16px;
}
.skin-layer__range::before,
.skin-layer__range::after {
  content: "";
  position: absolute;
  top: 50%;
  height: var(--range-track);
  transform: translateY(-50%);
  border-radius: var(--radius-pill);
}
.skin-layer__range::before {
  left: 0;
  right: 0;
  background: var(--drive-meter-track);
}
/* A handle's centre travels from half a handle in to half a handle short of the end; the fill follows it. */
.skin-layer__range::after {
  left: calc(var(--range-thumb) / 2 + (100% - var(--range-thumb)) * var(--lo));
  right: calc(var(--range-thumb) / 2 + (100% - var(--range-thumb)) * (1 - var(--hi)));
  background: rgb(var(--v-theme-primary));
}
.skin-layer__range--single::after {
  left: 0;
}
.skin-layer__range input {
  position: absolute;
  inset: 0;
  z-index: var(--z-raised);
  width: 100%;
  height: 100%;
  margin: 0;
  background: none;
  pointer-events: none;
  appearance: none;
  -webkit-appearance: none;
}
.skin-layer__range input.skin-layer__range-end--passive::-webkit-slider-thumb {
  pointer-events: none;
}
.skin-layer__range input.skin-layer__range-end--passive::-moz-range-thumb {
  pointer-events: none;
}
.skin-layer__range input::-webkit-slider-runnable-track {
  background: none;
}
.skin-layer__range input::-moz-range-track {
  background: none;
}
.skin-layer__range input::-webkit-slider-thumb {
  -webkit-appearance: none;
  width: var(--range-thumb);
  height: var(--range-thumb);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-primary));
  border: none;
  pointer-events: auto;
  cursor: grab;
}
.skin-layer__range input::-moz-range-thumb {
  width: var(--range-thumb);
  height: var(--range-thumb);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-primary));
  border: none;
  pointer-events: auto;
  cursor: grab;
}
.skin-layer__range input:focus-visible::-webkit-slider-thumb {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: 2px;
}
.skin-layer__range input:focus-visible::-moz-range-thumb {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: 2px;
}
/* High Contrast paints the track, its filled span and the handles Canvas, so
   a freckle slider showed nothing at all. As on a Vuetify slider, the track
   is framed in ButtonText and the span and the handles are Highlight. */
@media (forced-colors: active) {
  .skin-layer__range::before {
    border: 1px solid ButtonText;
  }
  .skin-layer__range::after {
    background: Highlight;
  }
  .skin-layer__range input::-webkit-slider-thumb {
    background: Highlight;
  }
  .skin-layer__range input::-moz-range-thumb {
    background: Highlight;
  }
}

.skin-layer__colour-mark {
  margin-right: var(--space-2);
  vertical-align: middle;
}

.skin-layer__hint {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  opacity: var(--opacity-text-secondary);
}

.skin-layer__error {
  margin: 0;
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-error));
}

.skin-layer__footer {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}
.skin-layer__about {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: rgb(var(--v-theme-on-surface));
  font-size: var(--text-xs);
  text-decoration: underline;
}
</style>
