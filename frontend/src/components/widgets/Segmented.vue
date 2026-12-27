<template>
  <div
    role="radiogroup"
    class="seg"
    :class="[`seg--${variant}`, { 'seg--full': full }]"
    :aria-label="ariaLabel || undefined"
    :aria-orientation="orientation === 'horizontal' ? 'horizontal' : undefined"
    @keydown="onKeydown"
  >
    <button
      v-for="o in options"
      :key="String(o.id)"
      type="button"
      role="radio"
      class="seg__opt"
      :class="{
        'seg__opt--on': o.id === modelValue,
        'seg__opt--icon': isIcon(o),
      }"
      :aria-checked="o.id === modelValue ? 'true' : 'false'"
      :tabindex="o.id === tabStop ? 0 : -1"
      :disabled="o.disabled"
      :data-testid="o.testid"
      :aria-label="optionName(o)"
      @click="select(o)"
    >
      <Tooltip
        v-if="isIcon(o)"
        :text="o.label"
        activator="parent"
        :describe="false"
      />
      <Tooltip
        v-else-if="variant === 'media'"
        activator="parent"
        :describe="false"
      >
        <!-- One child: the tip's body is a row (name, then shortcut). -->
        <span
          ><strong>{{ optionName(o) }}</strong
          ><template v-if="o.tip"><br />{{ o.tip }}</template></span
        >
      </Tooltip>
      <span v-if="variant === 'stacked' || variant === 'media'" class="seg__media">
        <slot name="media" :option="o">
          <v-icon v-if="o.icon" size="24">{{ iconName(o.icon) }}</v-icon>
        </slot>
      </span>
      <v-icon
        v-else-if="(variant === 'icon-label' || isIcon(o)) && o.icon"
        size="16"
        class="seg__icon"
        >{{ iconName(o.icon) }}</v-icon
      >
      <span v-if="!isIcon(o) && variant !== 'media'" class="seg__label">{{
        o.label
      }}</span>
    </button>
    <!-- A control that belongs on the track but is not one of its values
         (the camera band's "+n" menu). -->
    <slot name="after" />
  </div>
</template>

<script setup>
/**
 * Pick one of two to five short options (docs/design/buttons.md, "Pick
 * one"). A long or server-supplied list is OptionRows instead.
 *
 * The track is a trough with an INSET ring, so it stays --control-h-bar:
 * 4 + --control-h-sm + 4. Corners are concentric: a --radius-md track with
 * --space-2 padding holds --radius-sm segments, 8 - 4 = 4.
 *
 * Selected is olive (amber acts, olive selects). ARIA is radiogroup/radio
 * with aria-checked, never tablist: this sets a value.
 */
import { computed } from "vue";
import { VIcon } from "vuetify/components";
import Tooltip from "./Tooltip.vue";
import { arrowStep, tabStopId } from "../../utils/radioGroup.js";

const props = defineProps({
  // [{ id, label, icon?, iconOnly?, disabled?, testid?, tip? }]
  // `iconOnly` draws one option of a label track as in the `icon` variant,
  // where its word would not fit beside the others.
  options: { type: Array, required: true },
  modelValue: { type: [String, Number, Boolean, null], default: null },
  // label | icon-label | icon | stacked | media. `icon` shows the label as
  // the segment's accessible name and tooltip only. `media` draws only the
  // `media` slot, a 28px picture in a 32px segment on a 40px track, and names
  // it "<ariaLabel>: <label>" in its tooltip (with `tip` under it) and to a
  // screen reader.
  variant: { type: String, default: "label" },
  // Segments fill the track, in equal shares. Beside an `iconOnly` option each
  // word takes its own width plus an equal share of what is left.
  full: { type: Boolean, default: false },
  ariaLabel: { type: String, default: "" },
  // both | horizontal. Horizontal leaves Up/Down to the container.
  orientation: { type: String, default: "both" },
});

// `pick` fires for every click, the current value included, like OptionRows:
// a group whose value has SLACK (the zoom snaps match within 1%) reads as
// already selected while the thing it names is off the stop.
const emit = defineEmits(["update:modelValue", "pick"]);

const tabStop = computed(() => tabStopId(props.options, props.modelValue));

/** Drawn as its icon alone, the label in the tooltip. */
function isIcon(option) {
  return props.variant === "icon" || Boolean(option.iconOnly);
}

/** The radio's own name where no word is drawn, else the visible label's. */
function optionName(option) {
  if (isIcon(option)) return option.label;
  if (props.variant !== "media") return undefined;
  return props.ariaLabel ? `${props.ariaLabel}: ${option.label}` : option.label;
}

function iconName(icon) {
  return icon.startsWith("mdi-") ? icon : `mdi-${icon}`;
}

function select(option) {
  if (option.disabled) return;
  if (option.id !== props.modelValue) emit("update:modelValue", option.id);
  emit("pick", option.id);
}

function onKeydown(event) {
  const id = arrowStep(
    event,
    props.options,
    props.modelValue,
    props.orientation,
  );
  if (id !== undefined && id !== props.modelValue) {
    emit("update:modelValue", id);
  }
}
</script>

<style scoped>
.seg {
  display: inline-flex;
  box-sizing: border-box;
  padding: var(--space-2);
  background: var(--track-trough);
  /* Inset, so the track stays 32px. A 1px border would make it 34. */
  box-shadow: inset 0 0 0 1px var(--track-ring);
  border-radius: var(--radius-md);
}

.seg--full {
  display: flex;
  width: 100%;
}

.seg__opt {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  height: var(--control-h-sm);
  min-width: 56px;
  padding: 0 var(--space-3);
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-family: var(--font-ui);
  font-size: var(--text-sm);
  font-weight: var(--weight-regular);
  white-space: nowrap;
  cursor: pointer;
  transition:
    background var(--dur-1) var(--ease-standard),
    color var(--dur-1) var(--ease-standard);
}

.seg--full .seg__opt {
  flex: 1 1 0;
  min-width: 0;
}

.seg__label {
  overflow: hidden;
  text-overflow: ellipsis;
}

.seg__opt:disabled {
  opacity: var(--opacity-disabled);
  cursor: not-allowed;
}

.seg__opt:not(:disabled):not(.seg__opt--on):hover {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-on-surface));
}

/* Olive fill, warm-white label (4.86:1). The elevation is a second cue beyond
   hue, which matters most in light where olive sits 3.72:1 off the trough. */
.seg__opt--on {
  background-color: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
  box-shadow: var(--elevation-1);
}

.seg__opt--on:not(:disabled):hover {
  background-image: var(--hover-shade);
}

/* High Contrast drops the olive fill and the elevation, which left the chosen
   option looking like the others. The system's selected pair instead, unforced
   so the browser does not lay a Canvas plate behind the label. */
@media (forced-colors: active) {
  .seg__opt--on {
    forced-color-adjust: none;
    background-color: Highlight;
    color: HighlightText;
  }
  /* The global focus outline is Highlight, drawn inside the box, so on this
     fill it would vanish. HighlightText is the colour that reads on it. */
  .seg__opt--on:focus-visible {
    outline-color: HighlightText !important;
  }
}

.seg .seg__opt--icon {
  min-width: var(--control-h-bar);
  padding: 0;
}

/* One icon among words keeps its own width. Each word takes its
   own width plus a share of what is left: in equal segments the longest word
   is cut while the others have room to spare. */
.seg--full:not(.seg--icon):has(.seg__opt--icon) .seg__opt {
  flex: 1 1 auto;
}
.seg--full:not(.seg--icon) .seg__opt.seg__opt--icon {
  flex: none;
}

.seg--stacked .seg__opt {
  flex-direction: column;
  height: var(--seg-stacked-h);
  min-width: 76px;
  padding: var(--space-3);
  font-size: var(--text-xs);
}

.seg__media {
  display: grid;
  place-items: center;
  height: var(--seg-media-h);
}

/* Media only: a picture is the whole segment. 4 + 32 + 4 is a 40px track,
   and the corners stay concentric (8 - 4 = 4; the picture's 2px follows from
   the segment's --space-1 padding). */
.seg--media .seg__opt {
  height: var(--control-h-bar);
  min-width: 0;
  padding: var(--space-1);
}

.seg--media .seg__media {
  height: calc(var(--control-h-bar) - 2 * var(--space-1));
}
</style>
