<template>
  <!-- Settings › Stacks (#3318): the default order a new stack is sorted in,
       so its first picture is the cover. After that the cover only moves when
       someone presses Make cover, hearts a member or edits a picture. -->
  <SettingsSection
    first
    title="Stack covers"
    desc="The order a new stack is sorted in, so its first picture becomes the cover. After that the cover only changes when you press Make cover, heart a picture in the stack, or edit one: the edit becomes the cover."
  >
    <template #action>
      <AppButton
        size="sm"
        variant="secondary"
        :disabled="isDefault || saving || !loaded"
        @click="save([...DEFAULT_ORDER])"
      >
        Reset to default
      </AppButton>
    </template>
    <ol class="sc-list" aria-label="Default stack order">
      <li
        v-for="(signal, idx) in order"
        :key="signalKey(signal)"
        class="sc-row"
        :class="{ 'sc-row--over': dragOver === idx }"
        :draggable="!saving && loaded"
        @dragstart="dragFrom = idx"
        @dragover.prevent="dragOver = idx"
        @dragleave="dragOver = dragOver === idx ? null : dragOver"
        @drop.prevent="drop(idx)"
        @dragend="dragFrom = dragOver = null"
      >
        <v-icon size="16" class="sc-grip" aria-hidden="true"
          >mdi-drag-vertical</v-icon
        >
        <span class="sc-rank num">{{ idx + 1 }}</span>
        <v-icon size="16" class="sc-icon" aria-hidden="true">{{
          SIGNALS[signalKey(signal)].icon
        }}</v-icon>
        <span class="sc-label">{{ SIGNALS[signalKey(signal)].label }}</span>
        <Segmented
          v-if="signalKey(signal) === 'date'"
          class="sc-date"
          :model-value="signal"
          :options="dateOptions"
          aria-label="Date direction"
          orientation="horizontal"
          @update:model-value="(dir) => replace(idx, dir)"
        />
        <span class="sc-moves">
          <AppButton
            size="sm"
            variant="ghost"
            icon-only
            icon-left="chevron-up"
            :aria-label="`Move ${SIGNALS[signalKey(signal)].label} up`"
            :disabled="idx === 0 || saving || !loaded"
            @click="move(idx, -1)"
          />
          <AppButton
            size="sm"
            variant="ghost"
            icon-only
            icon-left="chevron-down"
            :aria-label="`Move ${SIGNALS[signalKey(signal)].label} down`"
            :disabled="idx === order.length - 1 || saving || !loaded"
            @click="move(idx, 1)"
          />
        </span>
      </li>
    </ol>
    <p v-if="error" class="sc-error" role="alert">{{ error }}</p>
  </SettingsSection>
</template>

<script setup>
import { computed, ref, watch } from "vue";

import { getUserConfig, patchUserConfig } from "../../api/config";
import { errorDetail } from "../../utils/apiError";
import AppButton from "../widgets/AppButton.vue";
import Segmented from "../widgets/Segmented.vue";
import SettingsSection from "./SettingsSection.vue";

const props = defineProps({
  open: { type: Boolean, default: false },
});

// The server's DEFAULT_STACK_COVER_ORDER (pixlstash/stacking.py).
const DEFAULT_ORDER = ["favourite", "stars", "smart_score", "resolution", "newest"];
const SIGNALS = {
  favourite: { label: "Favourite", icon: "mdi-heart-outline" },
  stars: { label: "Star rating", icon: "mdi-star-outline" },
  smart_score: { label: "Smart score", icon: "mdi-star-four-points-outline" },
  resolution: { label: "Highest resolution", icon: "mdi-image-size-select-large" },
  date: { label: "Date", icon: "mdi-calendar-outline" },
};
const DATE_OPTIONS = [
  { id: "newest", label: "Newest" },
  { id: "oldest", label: "Oldest" },
];

const order = ref([...DEFAULT_ORDER]);
const saving = ref(false);
// False until the stored order was read once. A move saves the whole order, so
// one made over the default would replace what is stored.
const loaded = ref(false);
const error = ref("");
const dragFrom = ref(null);
const dragOver = ref(null);
// Saves so far: one save runs at a time (a second gesture would race it and
// could be rolled back over by the first one's failure), and a load that
// started before a save does not overwrite it.
let saveCount = 0;

// Disabled while a save runs, like the move buttons and drag.
const dateOptions = computed(() =>
  DATE_OPTIONS.map((o) => ({ ...o, disabled: saving.value || !loaded.value })),
);

const isDefault = computed(
  () => order.value.join() === DEFAULT_ORDER.join(),
);

function signalKey(signal) {
  return signal === "newest" || signal === "oldest" ? "date" : signal;
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return;
    const savesBefore = saveCount;
    // Each opening reads again; until it does, the order shown may be older
    // than the stored one, and a move would save over it.
    loaded.value = false;
    try {
      const config = await getUserConfig();
      // A save made while this was loading is newer than what it read.
      if (saveCount !== savesBefore) {
        loaded.value = true;
        return;
      }
      if (Array.isArray(config?.stack_cover_order)) {
        order.value = config.stack_cover_order;
      }
      loaded.value = true;
      error.value = "";
    } catch (err) {
      console.warn("Could not read the default stack order", err);
      if (!loaded.value) {
        error.value =
          "Couldn't read the saved order. Close Settings and open it again to change it.";
      }
    }
  },
  { immediate: true },
);

async function save(next) {
  if (saving.value) return;
  saveCount += 1;
  const previous = order.value;
  order.value = next;
  error.value = "";
  saving.value = true;
  try {
    await patchUserConfig({ stack_cover_order: next });
  } catch (err) {
    console.error("Failed to save the default stack order", next, err);
    order.value = previous;
    error.value = `Couldn't save the order. ${errorDetail(err) || "The previous order was restored."}`;
  } finally {
    saving.value = false;
  }
}

function move(idx, step) {
  const target = idx + step;
  if (target < 0 || target >= order.value.length) return;
  const next = [...order.value];
  [next[idx], next[target]] = [next[target], next[idx]];
  save(next);
}

function replace(idx, signal) {
  if (saving.value || order.value[idx] === signal) return;
  const next = [...order.value];
  next[idx] = signal;
  save(next);
}

function drop(idx) {
  const from = dragFrom.value;
  dragFrom.value = dragOver.value = null;
  if (from === null || from === idx) return;
  const next = [...order.value];
  const [moved] = next.splice(from, 1);
  next.splice(idx, 0, moved);
  save(next);
}
</script>

<style scoped>
.sc-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  margin: 0;
  padding: 0;
  list-style: none;
}

.sc-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-2) var(--space-3);
  border: 1px solid rgb(var(--v-theme-divider));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  cursor: grab;
}

.sc-row--over {
  border-color: rgb(var(--v-theme-primary));
}

.sc-grip,
.sc-icon {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.sc-rank {
  width: var(--space-4);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.sc-label {
  flex: 1;
  font-size: var(--text-sm);
}

.sc-moves {
  display: flex;
  gap: var(--space-1);
}

.sc-error {
  margin: var(--space-3) 0 0;
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-error));
}
</style>
