<template>
  <div
    class="star-overlay"
    :class="{
      'star-overlay--compact': compact,
      'star-overlay--number': numberMode,
      'star-overlay--fav-on': favouritable && favourite,
      'star-overlay--readonly': readonly,
    }"
    v-bind="numberMode ? ratingImage : {}"
  >
    <template v-if="numberMode">
      <!-- A wrapper per star, so the tip takes the parent form and is built on
           first hover: this renders on every grid tile. -->
      <span class="star-slot">
        <Tooltip :text="stepTip" activator="parent" :describe="false" />
        <v-icon
          :icon="STAR"
          :size="iconSize"
          :color="
            dScore > 0
              ? 'rgba(var(--v-theme-accent))'
              : 'rgba(var(--v-theme-on-background), 0.4)'
          "
          :aria-label="readonly ? undefined : stepTip"
          :style="{ cursor, verticalAlign: 'middle', display: 'flex' }"
          v-on="onStep"
        />
      </span>
      <span
        class="star-number-label"
        :style="{ opacity: dScore > 0 ? 1 : 0 }"
        >{{ dScore > 0 ? dScore : 1 }}</span
      >
    </template>
    <!-- The stars and the hairline after them in one box, so a host can
         collapse the strip to its heart (a favourite at rest on a grid tile). -->
    <span v-else class="star-overlay__stars" v-bind="stars ? ratingImage : {}">
      <template v-if="stars">
      <span class="star-overlay__full">
        <span v-for="n in max" :key="n" class="star-slot">
          <Tooltip
            v-if="!readonly"
            :text="`Set rating ${n} (${n})`"
            activator="parent"
            :describe="false"
          />
          <v-icon
            :icon="STAR"
            :size="iconSize"
            :color="
              n <= dScore
                ? 'rgba(var(--v-theme-accent))'
                : 'rgba(var(--v-theme-on-background), 0.6)'
            "
            :aria-label="readonly ? undefined : `Set rating ${n} (${n})`"
            :style="{ cursor }"
            v-on="onStar(n)"
          />
        </span>
      </span>
      <!-- The short form, "3★", for a host too narrow for the row: it shows
           only inside a `score-strip` size container (the grid tile's corner)
           below the width the row needs. Unrated is the bare uncoloured star.
           A click steps the rating, as number mode does. -->
      <span
        v-if="shortens"
        class="star-overlay__short star-slot"
        v-on="onStep"
      >
        <Tooltip :text="stepTip" activator="parent" :describe="false" />
        <span v-if="dScore > 0" class="star-overlay__short-n">{{
          dScore
        }}</span>
        <v-icon
          :icon="STAR"
          :size="iconSize"
          :color="
            dScore > 0
              ? 'rgba(var(--v-theme-accent))'
              : 'rgba(var(--v-theme-on-background), 0.6)'
          "
          :aria-label="readonly ? undefined : stepTip"
          :style="{ cursor }"
        />
      </span>
      <span
        v-if="favouritable"
        class="star-overlay__rule"
        aria-hidden="true"
      ></span>
      </template>
    </span>
    <!-- The favourite heart ends the strip. Red is the ON state only; off is
         the light ink outline the stars use. -->
    <span v-if="favouritable && !numberMode" class="star-slot">
      <Tooltip
        :text="favourite ? 'Unfavourite' : 'Favourite'"
        shortcut="H"
        activator="parent"
        :describe="false"
      />
      <v-icon
        :icon="favourite ? HEART : HEART_OUTLINE"
        :size="iconSize"
        class="star-overlay__heart"
        :class="{ 'star-overlay__heart--on': favourite }"
        role="button"
        :aria-label="favourite ? 'Unfavourite' : 'Favourite'"
        :aria-pressed="favourite ? 'true' : 'false'"
        style="cursor: pointer"
        @click.stop="emit('toggle-favourite')"
      />
    </span>
  </div>
</template>

<script setup>
import { computed, withModifiers } from "vue";
import Tooltip from "./Tooltip.vue";
import { HEART, HEART_OUTLINE, STAR } from "../../utils/iconPaths";

const props = defineProps({
  score: { type: Number, default: 0 },
  max: { type: Number, default: 5 },
  iconSize: { type: [Number, String], default: "large" },
  compact: { type: Boolean, default: false },
  numberMode: { type: Boolean, default: false },
  /** Draw the stars. Off, a favouritable strip is its heart alone. */
  stars: { type: Boolean, default: true },
  /** Also render the "3★" short form, which a `score-strip` container shows when narrow. */
  shortens: { type: Boolean, default: false },
  /** End the strip with the favourite heart. */
  favouritable: { type: Boolean, default: false },
  /** Is this picture a favourite now? */
  favourite: { type: Boolean, default: false },
  /**
   * Show the rating but take no click, and offer none in a tip: a locked
   * picture, or one in the Scrapheap, which the server does not rate.
   */
  readonly: { type: Boolean, default: false },
});

const emit = defineEmits(["set-score", "toggle-favourite"]);

const dScore = computed(() => Math.max(0, props.score || 0));

const cursor = computed(() => (props.readonly ? "default" : "pointer"));

// The one-star forms' tip: what a click does, or only the rating when a click
// does nothing.
const stepTip = computed(() => {
  if (props.readonly) {
    return dScore.value > 0 ? `Rated ${dScore.value}` : "Not rated";
  }
  return dScore.value > 0
    ? `Rated ${dScore.value} - click to change`
    : "Click to rate";
});

// A read-only strip says its rating as one picture. Its icons are hidden from a
// screen reader, because Vuetify hides every icon that takes no click.
const ratingImage = computed(() =>
  props.readonly ? { role: "img", "aria-label": stepTip.value } : {},
);

// A read-only strip binds no click at all: any click listener makes Vuetify
// draw the icon as a focusable button.
const onStep = computed(() =>
  props.readonly ? {} : { click: withModifiers(cycleRating, ["stop"]) },
);

function onStar(n) {
  if (props.readonly) return {};
  return { click: withModifiers(() => emit("set-score", n), ["stop"]) };
}

function cycleRating() {
  const next = dScore.value >= props.max ? 0 : dScore.value + 1;
  emit("set-score", next);
}
</script>

<style scoped>
.star-overlay {
  display: flex;
  flex-direction: row;
  align-items: center;
  gap: 0;
  box-shadow: none;
}

/* Shrink-wraps its star. A real box, not `display: contents`: the tip anchors
   to this element's rect, and a contents box has none. */
.star-slot {
  display: inline-flex;
  align-items: center;
}

.star-overlay--compact {
  z-index: var(--z-raised);
  font-size: 0.6em;
  gap: 0;
}

.star-overlay--compact .v-icon {
  width: 1em;
  height: 1em;
}

/* Hover marks the star a click would set. Every mount sits over a photo or the
   always-dark lightbox, so the wash is the dark-surface ink in both themes. A
   read-only strip has no such star, but its heart still takes a click. */
.star-overlay:not(.star-overlay--readonly) .v-icon:hover,
.star-overlay__heart:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
  border-radius: var(--radius-sm);
}

.star-overlay__stars,
.star-overlay__full {
  display: inline-flex;
  align-items: center;
}

.star-overlay__short {
  display: none;
  cursor: pointer;
}

.star-overlay__short-n {
  margin-right: var(--space-1);
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
  line-height: 1;
  font-variant-numeric: tabular-nums;
  color: rgb(var(--v-theme-accent));
}

/* The container is the tile's width. Below the room the full row needs beside
   the stack count in the other corner, the strip says the score as "3★". The
   host sets the container's em to the star size, so the threshold is in stars:
   five stars and the heart are 6em, and the hairline, the pill padding, a
   two-digit stack count and the gap to it are the 64px. Named, so a host that
   passes `shortens` without declaring the container keeps the full row. */
@container score-strip (max-width: calc(6em + 64px)) {
  .star-overlay__full {
    display: none;
  }

  .star-overlay__short {
    display: inline-flex;
  }
}

/* The hairline between the score and the heart: the strip says two things. */
.star-overlay__rule {
  flex: none;
  width: 1px;
  height: 1em;
  margin: 0 var(--space-2);
  background: rgba(var(--v-theme-on-dark-surface), 0.35);
}

.star-overlay__heart {
  color: rgba(var(--v-theme-on-dark-surface), 0.75);
}

/* Every mount is over a photo or the always-dark lightbox, so the red is the
   dark-surface one in both themes. */
.star-overlay__heart--on {
  color: rgb(var(--v-theme-dark-surface-favourite));
}

.star-overlay--number {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  cursor: pointer;
  line-height: 1;
}

.star-overlay--readonly .star-overlay__short,
.star-overlay--readonly.star-overlay--number {
  cursor: default;
}

.star-overlay--number :deep(.v-icon) {
  font-size: inherit;
  width: 1em;
  height: 1em;
  display: flex;
  align-items: center;
  justify-content: center;
}

.star-number-label {
  font-size: 0.9em;
  font-weight: var(--weight-semibold);
  color: rgba(var(--v-theme-accent));
  line-height: 1;
  display: flex;
  align-items: center;
}
</style>
