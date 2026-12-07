<template>
  <!-- Layer editor (design D v2, section 2): a drill-in that replaces the set's
       layer list. The breadcrumb keeps the set in view. Moles are placed on the
       open picture; freckles and blemishes are sliders and a count. -->
  <div class="skin-layer" data-testid="skin-layer-editor">
    <nav class="skin-layer__crumbs" aria-label="Where this layer is">
      <span>{{ setName }}</span>
      <span aria-hidden="true">›</span>
      <span class="skin-layer__crumb-current" aria-current="page">{{ title }}</span>
    </nav>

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
          <circle
            v-for="(ring, index) in rings"
            :key="index"
            :cx="ring.x"
            :cy="ring.y"
            :r="Math.max(ring.d / 2, 2)"
            :class="{ 'skin-layer__ring--selected': index === selected }"
          />
        </svg>
      </div>
      <p class="skin-layer__hint">Click her face to add a mole. Up to {{ maxMoles }}.</p>
      <button
        type="button"
        class="skin-layer__copy"
        :disabled="moles.length >= maxMoles"
        data-testid="skin-layer-add-mole"
        @click="addMoleAtCentre"
      >
        Add a mole at the face centre
      </button>
      <ol class="skin-layer__moles" aria-label="Moles">
        <li v-for="(mole, index) in moles" :key="index">
          <button
            type="button"
            class="skin-layer__mole"
            :class="{ 'skin-layer__mole--selected': index === selected }"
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

    <!-- Freckles: amount and nose. -->
    <template v-if="kind === 'freckles'">
      <label class="skin-layer__field">
        <span>Amount</span>
        <input
          v-model.number="amount"
          type="range"
          :min="limits.freckles.amount[0]"
          :max="limits.freckles.amount[1]"
          step="0.01"
          data-testid="skin-layer-amount"
        />
        <output>{{ fmt(amount) }}</output>
      </label>
      <label class="skin-layer__field">
        <span>Nose</span>
        <input
          v-model.number="nose"
          type="range"
          :min="limits.freckles.nose[0]"
          :max="limits.freckles.nose[1]"
          step="0.01"
          data-testid="skin-layer-nose"
        />
        <output>{{ fmt(nose) }}</output>
      </label>
    </template>

    <!-- Blemishes: a count and a reshuffle. -->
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
      <button
        type="button"
        class="skin-layer__copy"
        data-testid="skin-layer-reshuffle"
        @click="emit('reshuffle')"
      >
        Reshuffle
      </button>
    </template>

    <label class="skin-layer__field">
      <span>Darkness</span>
      <input
        v-model.number="strengthDraft"
        type="range"
        :min="range.min"
        :max="range.max"
        step="0.01"
        data-testid="skin-layer-strength"
      />
      <output>{{ fmt(strengthDraft) }}</output>
    </label>
    <p class="skin-layer__hint">
      Darkness belongs to the layer ({{ fmt(range.min) }}–{{ fmt(range.max) }}). Each mole
      keeps its own place and size on her face map.
    </p>

    <p v-if="error" class="skin-layer__error" role="alert">{{ error }}</p>

    <footer class="skin-layer__footer">
      <AppButton variant="ghost" @click="emit('cancel')">Cancel</AppButton>
      <AppButton
        variant="primary"
        :loading="saving"
        data-testid="skin-layer-save"
        @click="save"
        >Save layer</AppButton
      >
    </footer>
  </div>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import { VIcon } from "vuetify/components";
import AppButton from "../widgets/AppButton.vue";
import { faceMapForPicture } from "../../api/skinDetail.js";
import { kindLabel, strengthRange } from "../../utils/skinDetail.js";

/**
 * @prop layer - the Layer being edited, or null for a new one.
 * @prop kind - "moles" | "freckles" | "blemishes".
 * @prop pictureSrc - the picture's own URL (from the api layer), for moles.
 * @prop strength - the layer's strength in this set now.
 * @emits save({ body, strength }) - `body` is the layer request for the kind.
 * @emits copy, reshuffle, cancel
 */
const props = defineProps({
  layer: { type: Object, default: null },
  kind: { type: String, required: true },
  characterId: { type: Number, required: true },
  pictureId: { type: [Number, String], default: null },
  pictureSrc: { type: String, default: "" },
  setName: { type: String, default: "" },
  otherSets: { type: Array, default: () => [] },
  limits: { type: Object, required: true },
  strength: { type: Number, default: null },
  saving: { type: Boolean, default: false },
});
const emit = defineEmits(["save", "copy", "reshuffle", "cancel"]);

const imgRef = ref(null);
const natural = ref({ w: 0, h: 0 });
const selected = ref(0);
const error = ref("");
const rings = ref([]);
const moles = ref([]);
const amount = ref(props.layer?.amount ?? props.limits.freckles?.amount?.[2] ?? 0);
const nose = ref(props.layer?.nose ?? props.limits.freckles?.nose?.[2] ?? 0);
const count = ref(props.limits.blemish_count?.[2] ?? 6);
const maxMoles = computed(() => props.limits.max_moles ?? 3);
const range = computed(() => strengthRange(props.limits, props.kind) ?? { min: 0, max: 1, default: 1 });
const strengthDraft = ref(props.strength ?? range.value.default);
const sizeRange = computed(() => {
  const r = props.limits.moles_d_mm;
  return Array.isArray(r) && r.length >= 2 ? { min: r[0], max: r[1] } : null;
});
const selectedMole = computed(() => moles.value[selected.value] ?? null);
const title = computed(() =>
  props.layer?.name ?? `${kindLabel(props.kind)} · new`,
);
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
    moles.value = (layer?.moles ?? []).map((m) => ({ ...m }));
    selected.value = 0;
    if (layer) {
      amount.value = layer.amount ?? amount.value;
      nose.value = layer.nose ?? nose.value;
      // An existing blemish layer opens at its own count, so saving keeps it.
      if (Array.isArray(layer.blemishes)) count.value = layer.blemishes.length;
    }
  },
  { immediate: true },
);

// A size change moves the ring, so the picture's rings are asked again.
watch(
  () => moles.value.map((m) => m.d_mm).join(","),
  () => refreshRings(),
);

watch(
  () => props.strength,
  (value) => {
    if (value != null) strengthDraft.value = value;
  },
);

/** Ask the server where the moles sit on the picture, for the rings. */
async function refreshRings() {
  if (!props.pictureId || !moles.value.length || !natural.value.w) {
    rings.value = [];
    return;
  }
  try {
    const answer = await faceMapForPicture(props.pictureId, {
      character_id: props.characterId,
      to_picture: moles.value.map((m) => ({ u: m.u, v: m.v, d_mm: m.d_mm })),
    });
    rings.value = (answer.to_picture ?? []).map((p) => ({ x: p.x, y: p.y, d: p.d_px }));
  } catch (e) {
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

/** Keyboard route to add a mole: the centre of the picture, moved after. */
async function addMoleAtCentre() {
  if (!natural.value.w) return;
  await addMoleAt(natural.value.w / 2, natural.value.h / 2);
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
    error.value =
      e?.response?.data?.detail || "That spot is not on a face that can be mapped.";
  }
}

function removeMole(index) {
  moles.value = moles.value.filter((_, i) => i !== index);
  selected.value = Math.max(0, Math.min(selected.value, moles.value.length - 1));
  refreshRings();
}

function save() {
  error.value = "";
  const strength = Number(strengthDraft.value);
  if (props.kind === "moles") {
    if (!moles.value.length) {
      error.value = "Add at least one mole, or cancel.";
      return;
    }
    emit("save", {
      strength,
      body: { moles: moles.value.map(({ u, v, d_mm }) => ({ u, v, d_mm })) },
    });
  } else if (props.kind === "freckles") {
    emit("save", { strength, body: { amount: Number(amount.value), nose: Number(nose.value) } });
  } else {
    emit("save", { strength, body: { count: Number(count.value) } });
  }
}
</script>

<style scoped>
.skin-layer {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-3);
}

.skin-layer__crumbs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.skin-layer__crumb-current {
  font-weight: var(--weight-semibold);
  opacity: 1;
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
  pointer-events: none;
}

/* Rings: hue-free and dashed, so they read as marks, not as a colour. The
   selected mole is outlined in the olive selection ink. */
.skin-layer__rings circle {
  fill: none;
  stroke: rgb(var(--v-theme-on-surface));
  stroke-width: 2;
  stroke-dasharray: 6 4;
  vector-effect: non-scaling-stroke;
}

.skin-layer__ring--selected {
  stroke: rgb(var(--v-theme-selected-ink)) !important;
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

.skin-layer__mole--selected {
  box-shadow: inset 3px 0 0 rgb(var(--v-theme-selected-ink));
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
  justify-content: flex-end;
  gap: var(--space-2);
}
</style>
