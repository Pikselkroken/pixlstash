<template>
  <!-- The Skin detail step of the Studio's Finish dialog (design D v2, section 4).
       Per person on the takes: the set band and its layers, with the strengths
       open for this run. A changed value is marked, and can be saved back to
       the set or as a new set. Nothing is saved until the user asks. -->
  <div class="skin-finish" data-testid="skin-finish-step">
    <p v-if="loading" class="skin-finish__note">Reading the people on these takes…</p>
    <p v-else-if="loadError" class="skin-finish__note" role="alert">{{ loadError }}</p>
    <p v-else-if="!people.length" class="skin-finish__note">
      No one with a face on these takes has skin detail yet.
    </p>

    <section v-for="p in people" :key="p.id" class="skin-finish__person">
      <h3 class="skin-finish__name">{{ p.name }}</h3>
      <p v-if="!p.sets.length" class="skin-finish__note">{{ p.name }} has no skin detail sets.</p>
      <template v-else>
        <SkinDetailSetBand
          :sets="p.sets"
          :current-id="p.setId"
          choice-only
          @choose="(set) => chooseSet(p, set)"
        />
        <ul class="skin-finish__rows">
          <li v-for="layer in membersOf(p)" :key="layer.id" class="skin-finish__row">
            <span class="skin-finish__row-name">{{ layer.name }}</span>
            <span v-if="p.drafts[layer.id] != null && p.drafts[layer.id] !== layer.strength" class="skin-finish__in-set">
              {{ fmt(layer.strength) }} in {{ setOf(p).name }}
            </span>
            <input
              type="range"
              :min="rangeOf(layer.kind).min"
              :max="rangeOf(layer.kind).max"
              step="0.01"
              :value="p.drafts[layer.id] ?? layer.strength"
              :aria-label="`Visibility of ${layer.name} for this run`"
              :aria-valuetext="fmt(p.drafts[layer.id] ?? layer.strength)"
              :data-testid="`skin-finish-strength-${layer.id}`"
              @input="setDraft(p, layer.id, Number($event.target.value))"
            />
            <output>{{ fmt(p.drafts[layer.id] ?? layer.strength) }}</output>
          </li>
        </ul>
        <div v-if="changedFor(p)" class="skin-finish__changed" role="status">
          <span>Changed for this run.</span>
          <span class="skin-finish__actions">
            <button type="button" class="skin-finish__action" @click="saveToSet(p)">
              Save to {{ setOf(p).name }}
            </button>
            <button type="button" class="skin-finish__action" @click="openNewSet(p)">
              Save as new set…
            </button>
          </span>
        </div>
      </template>
    </section>

    <SkinDetailSetDialog
      v-if="newSet.open"
      :open="newSet.open"
      mode="new"
      :copy="true"
      :set="newSet.set"
      :sets="newSet.person?.sets ?? []"
      :character-name="newSet.person?.name ?? ''"
      @close="newSet.open = false"
      @save="saveAsNewSet"
    />
  </div>
</template>

<script setup>
import { ref, reactive, watch } from "vue";
import SkinDetailSetBand from "./SkinDetailSetBand.vue";
import SkinDetailSetDialog from "./SkinDetailSetDialog.vue";
import { getCharacterName } from "../../api/characters.js";
import { listPictureFaces } from "../../api/pictures.js";
import {
  createSkinSet,
  getSkinDetail,
  patchSkinSet,
} from "../../api/skinDetail.js";
import { useNoticeStore } from "../../stores/useNoticeStore.js";
import { errorMessage } from "../../utils/apiError.js";
import {
  changedLayerIds,
  layersOfSet,
  peopleParam,
  strengthRange,
  strengthsOf,
} from "../../utils/skinDetail.js";

/**
 * @prop pictureIds - the takes the step runs on. The people are those on the
 *   first take.
 * @emits change(people|null) - the `people` parameter for the run, or null
 *   when no one has a set to run.
 */
const props = defineProps({
  pictureIds: { type: Array, default: () => [] },
});
const emit = defineEmits(["change"]);
const noticeStore = useNoticeStore();

const loading = ref(false);
const loadError = ref("");
const people = ref([]);
// createdId: a set this dialog already made, kept so a retry after a failed copy
// finishes that set rather than making a second one.
const newSet = reactive({ open: false, person: null, set: null, createdId: null });

function rangeOf(kind) {
  return strengthRange(
    people.value[0]?.limits ?? null,
    kind,
  ) ?? { min: 0, max: 1, default: 1 };
}

function fmt(v) {
  return v == null ? "" : Number(v).toFixed(2);
}

function setOf(p) {
  return p.sets.find((s) => s.id === p.setId) ?? p.sets[0];
}

function membersOf(p) {
  return layersOfSet(setOf(p), p.layers);
}

function changedFor(p) {
  const set = setOf(p);
  return !!set && changedLayerIds(strengthsOf(set), p.drafts).length > 0;
}

function setDraft(p, layerId, value) {
  p.drafts[layerId] = value;
}

// Only the newest reading of the takes' people may set them or end the loading state.
let peopleSeq = 0;

async function loadPeople(ids) {
  const seq = (peopleSeq += 1);
  people.value = [];
  if (!ids.length) {
    loading.value = false;
    return;
  }
  loading.value = true;
  loadError.value = "";
  try {
    const faces = await listPictureFaces(ids[0]);
    const list = Array.isArray(faces) ? faces : (faces?.faces ?? []);
    const cids = [...new Set(list.map((f) => f.character_id).filter((c) => c != null))];
    const rows = await Promise.all(
      cids.map(async (cid) => {
        const [name, data] = await Promise.all([
          getCharacterName(cid).then((d) => d?.name || `Person ${cid}`),
          getSkinDetail(cid),
        ]);
        return {
          id: cid,
          name,
          sets: data.sets ?? [],
          layers: data.layers ?? [],
          limits: data.limits,
          setId: data.sets?.[0]?.id ?? null,
          drafts: {},
        };
      }),
    );
    if (seq !== peopleSeq) return;
    people.value = rows;
  } catch (e) {
    if (seq !== peopleSeq) return;
    console.error("Couldn't read the skin detail of these takes", e);
    loadError.value = errorMessage(e, "Couldn't read the skin detail of these takes.");
  } finally {
    if (seq === peopleSeq) loading.value = false;
  }
}

/** Another set for a person: the strengths changed for this run were the old set's, so they go. */
function chooseSet(p, set) {
  if (p.setId === set.id) return;
  p.setId = set.id;
  p.drafts = {};
}

watch(() => props.pictureIds.join(","), () => loadPeople(props.pictureIds), { immediate: true });

// What the run sends: each person with a set, at the strengths shown.
watch(
  people,
  (list) => {
    const picks = list
      .filter((p) => setOf(p))
      .map((p) => ({
        characterId: p.id,
        set: {
          ...setOf(p),
          layers: membersOf(p).map((l) => ({
            layer_id: l.id,
            strength: p.drafts[l.id] ?? l.strength,
          })),
        },
      }));
    emit("change", picks.length ? peopleParam(picks) : null);
  },
  { deep: true },
);

async function reread(p) {
  const data = await getSkinDetail(p.id);
  p.sets = data.sets ?? [];
  p.layers = data.layers ?? [];
  if (!p.sets.some((s) => s.id === p.setId)) {
    p.setId = p.sets[0]?.id ?? null;
    p.drafts = {};
  }
}

async function saveToSet(p) {
  // Taken together: another set can be chosen, and a slider moved, meanwhile.
  const set = setOf(p);
  const drafts = { ...p.drafts };
  try {
    // The set's layers as stored now, not as the step opened: another window
    // may have added one since, and the write replaces them all.
    const data = await getSkinDetail(p.id);
    const stored = (data.sets ?? []).find((s) => s.id === set.id) ?? set;
    await patchSkinSet(p.id, set.id, {
      layers: layersOfSet(stored, data.layers ?? []).map((l) => ({
        layer_id: l.id,
        strength: drafts[l.id] ?? l.strength,
      })),
    });
    await reread(p);
    // Only what was saved is no longer a change for this run.
    if (p.setId !== set.id) return;
    for (const id of Object.keys(drafts)) {
      if (p.drafts[id] === drafts[id]) delete p.drafts[id];
    }
  } catch (e) {
    console.error("Couldn't save the strengths to the set", e);
    noticeStore.error(errorMessage(e, "Couldn't save those strengths. Please try again."), {
      key: "skin-finish-save",
    });
  }
}

function openNewSet(p) {
  newSet.person = p;
  newSet.set = setOf(p);
  newSet.createdId = null;
  newSet.open = true;
}

async function saveAsNewSet(body) {
  const p = newSet.person;
  if (!p) return;
  try {
    if (newSet.createdId == null) {
      newSet.createdId = (await createSkinSet(p.id, { ...body })).id;
    }
    const createdId = newSet.createdId;
    // A copy holds the set's saved strengths; move them to the run's. A set
    // started empty stays empty.
    if (body.copy_of != null) {
      await patchSkinSet(p.id, createdId, {
        layers: membersOf(p).map((l) => ({
          layer_id: l.id,
          strength: p.drafts[l.id] ?? l.strength,
        })),
      });
    }
    newSet.open = false;
    newSet.createdId = null;
    await reread(p);
    p.drafts = {};
    p.setId = createdId;
  } catch (e) {
    console.error("Couldn't save the strengths as a new set", e);
    noticeStore.error(errorMessage(e, "Couldn't save the new set. Please try again."), {
      key: "skin-finish-save",
    });
  }
}

</script>

<style scoped>
.skin-finish {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.skin-finish__note {
  margin: 0;
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.skin-finish__name {
  margin: 0 0 var(--space-2);
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
}

.skin-finish__rows {
  display: flex;
  flex-direction: column;
  margin: var(--space-2) 0 0;
  padding: 0;
  list-style: none;
}

.skin-finish__row {
  display: grid;
  grid-template-columns: 1fr auto 9rem 3rem;
  align-items: center;
  gap: var(--space-2);
  min-height: 40px;
  font-size: var(--text-sm);
}

.skin-finish__row output {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.skin-finish__in-set {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.skin-finish__changed {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: var(--space-2);
  margin-top: var(--space-2);
  font-size: var(--text-xs);
}

.skin-finish__actions {
  display: inline-flex;
  gap: var(--space-3);
}

.skin-finish__action {
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  text-decoration: underline;
  cursor: pointer;
}

.skin-finish__action:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}
</style>
