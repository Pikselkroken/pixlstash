<template>
  <div
    class="star-overlay"
    :class="{
      'star-overlay--compact': compact,
      'star-overlay--number': numberMode,
      'star-overlay--fav-on': favouritable && favourite,
      'star-overlay--readonly': !rates,
    }"
    v-bind="numberMode ? ratingImage : {}"
  >
    <template v-if="numberMode">
      <!-- A wrapper per star, so the tip takes the parent form and is built on
           first hover: this renders on every grid tile. Where the host
           takes a rating, the wrapper is the button, so Tab reaches it and
           Enter and Space press it; the glyph is decoration. A display-only
           strip draws a plain wrapper and is no tab stop. -->
      <component
        :is="rates ? 'button' : 'span'"
        class="star-slot"
        v-bind="rateControl(stepTip, cycleRating)"
      >
        <Tooltip :text="stepTip" activator="parent" :describe="false" />
        <v-icon
          :icon="STAR"
          :size="iconSize"
          :color="
            dScore > 0
              ? 'rgba(var(--v-theme-accent))'
              : 'rgba(var(--v-theme-on-background), 0.4)'
          "
          style="vertical-align: middle; display: flex"
        />
      </component>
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
        <!-- Each star is named for what a click does, and set stars differ
             from unset ones only by colour, so the row says the rating. -->
        <span class="star-overlay__full" v-bind="ratingGroup">
          <component
            :is="rates ? 'button' : 'span'"
            v-for="n in max"
            :key="n"
            class="star-slot"
            v-bind="rateControl(`Set rating ${n} (${n})`, () => handleClick(n))"
          >
            <Tooltip
              v-if="rates"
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
            />
          </component>
        </span>
        <!-- The short form, "3★", for a host too narrow for the row: it shows
           only inside a `score-strip` size container (the grid tile's corner)
           below the width the row needs. Unrated is the bare uncoloured star.
           A click steps the rating, as number mode does. -->
        <component
          :is="rates ? 'button' : 'span'"
          v-if="shortens"
          class="star-overlay__short star-slot"
          v-bind="rateControl(stepTip, cycleRating)"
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
          />
        </component>
        <span
          v-if="favouritable"
          class="star-overlay__rule"
          aria-hidden="true"
        ></span>
      </template>
    </span>
    <!-- The favourite heart ends the strip. Red is the ON state only; off is
         the light ink outline the stars use. Every host that makes the strip
         favouritable takes the toggle, so the heart is always a button. Both
         keys stop here: the grid's window handler opens or selects on Enter
         and Space and cancels the key, which would cancel this press too. -->
    <button
      v-if="favouritable && !numberMode"
      type="button"
      class="star-slot star-overlay__heart-button"
      :aria-label="favourite ? 'Unfavourite' : 'Favourite'"
      :aria-pressed="favourite ? 'true' : 'false'"
      @click.stop="emit('toggle-favourite')"
      @keydown.enter.stop
      @keydown.space.stop
    >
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
      />
    </button>
  </div>
</template>

<script setup>
import { computed, getCurrentInstance } from "vue";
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

// A host that listens for a rating gets star buttons. The display-only hosts
// (the dedup row's hover strip, the person editor's reference pictures) listen
// for nothing, and a star there that took focus but did nothing would be a
// tab stop with no action. A read-only strip is display-only too.
const listens = Boolean(getCurrentInstance()?.vnode.props?.onSetScore);
const rates = computed(() => listens && !props.readonly);

// The one-star forms' tip: what a click does, or only the rating when a click
// does nothing.
const stepTip = computed(() => {
  if (!rates.value) {
    return dScore.value > 0 ? `Rated ${dScore.value}` : "Not rated";
  }
  return dScore.value > 0
    ? `Rated ${dScore.value} - click to change`
    : "Click to rate";
});

// A strip that takes no rating says it as one picture, because Vuetify hides
// every icon that takes no click from a screen reader.
const ratingImage = computed(() =>
  rates.value ? {} : { role: "img", "aria-label": stepTip.value },
);

// The full row of star buttons is named for the rating. A strip that takes no
// rating has the picture's name instead.
const ratingGroup = computed(() =>
  rates.value
    ? {
        role: "group",
        "aria-label":
          dScore.value > 0
            ? `Rating: ${dScore.value} of ${props.max}`
            : "Rating: not rated",
      }
    : {},
);

/** The button half of a star slot: its label, its press, and the key stop. */
function rateControl(label, press) {
  if (!rates.value) return {};
  return {
    type: "button",
    "aria-label": label,
    onClick: (event) => {
      event.stopPropagation();
      press();
    },
    onKeydown: keepKeyFromGrid,
  };
}

// The grid's window handler opens the lightbox on Enter and selects on Space,
// and cancels the key, which would cancel the button's own press.
function keepKeyFromGrid(event) {
  if (event.key === "Enter" || event.key === " ") event.stopPropagation();
}

function handleClick(n) {
  emit("set-score", n);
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
   to this element's rect, and a contents box has none. A button with nothing
   of its own to draw: the global reset clears its fill and border, this its
   padding and type, and the app-wide `:focus-visible` rule (style.css) gives
   it the focus ring. */
.star-slot {
  display: inline-flex;
  align-items: center;
  padding: 0;
  margin: 0;
  color: inherit;
  font: inherit;
  line-height: 1;
  border-radius: var(--radius-sm);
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
