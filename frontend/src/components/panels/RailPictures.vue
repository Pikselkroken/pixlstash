<template>
  <!-- Several selected pictures in the grid's rail, tag-first: who they are
       (one row of thumbnails that scrolls sideways, so hundreds cost the
       height of six) and the tag field T focuses, then a line each for the
       tags they carry, the tags rejected across them and how their ratings
       spread. -->
  <div class="rail-pictures">
    <RailTags
      :ids="ids"
      takes-tag-key
      pane
      @tags-applied="emit('tags-applied', $event)"
    >
      <template #lead>
        <div class="rail-pictures__thumbs" aria-label="Selected pictures">
          <img
            v-for="card in shownCards"
            :key="card.id"
            :src="card.thumbnail || pictureThumbnailUrl(card.id)"
            alt=""
            draggable="false"
            loading="lazy"
          />
          <span v-if="ids.length > shownCards.length" class="rail-pictures__more"
            >+{{ (ids.length - shownCards.length).toLocaleString() }}</span
          >
        </div>
      </template>
      <template #sections>
        <FoldSection name="ratings" label="Ratings" :rank="2">
          <template #summary>{{ ratingSummary }}</template>
          <!-- One column per rating, the count over each. Read from the
               loaded cards: a select-all past what the grid has read counts
               what it has. -->
          <div class="rail-hist" role="img" :aria-label="histLabel">
            <span v-for="col in histogram" :key="col.label" class="rail-hist__col">
              <span class="rail-hist__n">{{ col.count }}</span>
              <i
                :class="{ 'rail-hist__bar--zero': !col.count }"
                class="rail-hist__bar"
                :style="{ height: `${col.height}px` }"
              ></i>
            </span>
          </div>
          <div class="rail-hist__labels" aria-hidden="true">
            <span v-for="col in histogram" :key="col.label">{{ col.label }}</span>
          </div>
        </FoldSection>
      </template>
    </RailTags>
  </div>
</template>

<script setup>
import { computed } from "vue";
import { pictureThumbnailUrl } from "../../api/pictures";
import FoldSection from "../widgets/FoldSection.vue";
import RailTags from "./RailTags.vue";

const props = defineProps({
  /** The selected picture ids, in selection order. */
  ids: { type: Array, required: true },
  /** The grid's cards for them, where loaded: thumbnails and ratings. */
  cards: { type: Array, default: () => [] },
});

const emit = defineEmits(["tags-applied"]);

const BAR_MAX = 28; // px, the tallest column; the count sits over it
// The strip draws this many pictures and counts the rest: an element each for
// a select-all of a large library holds the window for seconds.
const MAX_THUMBS = 200;

const shownCards = computed(() => props.cards.slice(0, MAX_THUMBS));

const histogram = computed(() => {
  const counts = [0, 0, 0, 0, 0, 0];
  for (const card of props.cards) {
    const score = Math.round(Number(card.score) || 0);
    counts[Math.min(5, Math.max(0, score))] += 1;
  }
  const top = Math.max(1, ...counts);
  return counts.map((count, score) => ({
    label: score ? `★${score}` : "unrated",
    count,
    height: Math.round((count / top) * BAR_MAX),
  }));
});

const histLabel = computed(() =>
  histogram.value.map((col) => `${col.label}: ${col.count}`).join(", "),
);

/** "10 of 12 rated, average 3.4", over the loaded cards as the bars are. */
const ratingSummary = computed(() => {
  const counts = histogram.value.map((col) => col.count);
  const total = counts.reduce((a, b) => a + b, 0);
  const rated = total - counts[0];
  // No card is loaded yet: nothing is known about the ratings.
  if (!total) return "";
  if (!rated) return "None rated";
  const sum = counts.reduce((a, count, score) => a + count * score, 0);
  return `${rated.toLocaleString()} of ${total.toLocaleString()} rated, average ${(sum / rated).toFixed(1)}`;
});
</script>

<style scoped>
.rail-pictures {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  overflow: hidden auto;
  font-size: var(--text-xs);
}

/* One row that scrolls sideways under a 2px scrollbar, which says only how
   much is hidden. */
.rail-pictures__thumbs {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding-bottom: var(--space-2);
  overflow-x: auto;
  scrollbar-width: thin;
  scrollbar-color: rgba(var(--v-theme-on-surface), 0.28)
    rgba(var(--v-theme-on-surface), 0.06);
}

.rail-pictures__thumbs::-webkit-scrollbar {
  height: 2px;
}

.rail-pictures__thumbs::-webkit-scrollbar-track {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.rail-pictures__thumbs::-webkit-scrollbar-thumb {
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.28);
}

.rail-pictures__thumbs img {
  flex: none;
  width: 40px;
  height: 40px;
  border-radius: var(--radius-sm);
  object-fit: cover;
  object-position: top center;
}

.rail-pictures__more {
  flex: none;
  padding: 0 var(--space-2);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  font-variant-numeric: tabular-nums;
}

.rail-hist,
.rail-hist__labels {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: var(--space-2);
}

.rail-hist {
  align-items: end;
  height: 44px;
}

.rail-hist__col {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-1);
  height: 100%;
  min-height: 0;
}

.rail-hist__n,
.rail-hist__labels {
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-hist__bar {
  display: block;
  flex: 0 1 auto;
  width: 100%;
  min-height: 2px;
  border-radius: var(--radius-sm) var(--radius-sm) 0 0;
  background: rgb(var(--v-theme-tertiary));
}

.rail-hist__bar--zero {
  background: rgba(var(--v-theme-on-surface), 0.12);
}

.rail-hist__labels {
  padding-top: var(--space-2);
  border-top: 1px solid rgb(var(--v-theme-divider));
  text-align: center;
}
</style>
