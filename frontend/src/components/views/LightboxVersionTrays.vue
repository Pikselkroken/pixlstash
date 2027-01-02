<template>
  <!-- In the filmstrip's place while two versions of one picture are compared:
       every version stands in Keeping or in Going to the Scrapheap, so where it
       stands is what happens to it. Nothing moves until the key button. -->
  <div
    ref="root"
    class="version-trays"
    :class="{ hidden }"
    role="group"
    aria-label="Versions of this picture"
    data-testid="version-trays"
    @click.stop
  >
    <section
      v-for="tray in trays"
      :key="tray.key"
      class="version-tray"
      :class="`version-tray--${tray.key}`"
      :data-testid="`version-tray-${tray.key}`"
    >
      <h4 class="version-tray-title" :class="{ 'version-tray-title--empty': !tray.versions.length }">
        <v-icon size="18" aria-hidden="true">{{ tray.icon }}</v-icon>
        {{ tray.title }}
        <span v-if="tray.versions.length" class="version-tray-count">{{ tray.versions.length }}</span>
      </h4>
      <ul v-if="tray.versions.length" class="version-tiles">
        <li v-for="version in tray.versions" :key="version.id" class="version-tile" :data-version="version.id">
          <button
            type="button"
            class="version-thumb"
            :aria-label="`Show ${version.name} as After`"
            @click="emit('show', version.id, $event.shiftKey ? 'before' : 'after')"
          >
            <Tooltip
              text="Click to show it on the right, Shift-click on the left"
              activator="parent"
              :describe="false"
            />
            <img :src="version.thumb" alt="" draggable="false" decoding="async" />
            <span v-if="sideOf(version)" class="version-side" :class="`version-side--${sideOf(version)}`">{{
              sideOf(version) === "after" ? "After" : "Before"
            }}</span>
            <span v-if="tray.key === 'going'" class="version-bin" aria-hidden="true">
              <v-icon size="14">mdi-trash-can-outline</v-icon>
            </span>
            <span class="version-name">{{ version.name }}</span>
          </button>
          <span v-if="version.locked" class="version-locked">
            <Tooltip text="In a locked set, so it stays" activator="parent" />
            <v-icon size="14" aria-hidden="true">mdi-lock-outline</v-icon>
            Locked
          </span>
          <AppButton
            v-else
            size="sm"
            on-dark
            block
            class="version-move"
            :disabled="tray.key === 'keeping' && tray.versions.length === 1"
            :aria-label="`${tray.verb} ${version.name}`"
            @click="move(version)"
          >
            {{ tray.verb }}
          </AppButton>
        </li>
      </ul>
      <p v-else class="version-tray-empty">Press Remove on a version you don’t want.</p>
    </section>

    <div class="version-end">
      <p v-if="originalGoes" class="version-end-note" role="status" data-testid="version-original-note">
        Skin detail can’t be changed without the original.
      </p>
      <AppButton
        :variant="going.length ? 'primary' : 'secondary'"
        on-dark
        block
        data-testid="version-tidy"
        @click="emit('tidy')"
      >
        {{ going.length ? `Move ${going.length} to the Scrapheap` : "Done" }}
      </AppButton>
      <AppButton
        v-for="quick in quicks"
        :key="quick.label"
        variant="ghost"
        size="sm"
        on-dark
        block
        :disabled="quick.off"
        @click="keepOnly(quick.ids)"
      >
        {{ quick.label }}
      </AppButton>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, ref } from "vue";
import { VIcon } from "vuetify/components";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { cssDurationMs } from "../../utils/dom";

/**
 * @prop versions - `{id, name, thumb, original, locked}` in the order they were made, the original first.
 * @prop beforeId, afterId - the two on the picture, left and right.
 * @prop going - ids on their way to the Scrapheap; the rest are kept.
 * @prop hidden - the chrome is hidden: the trays keep their room and fade.
 * @emits update:going
 * @emits show(id, "before"|"after") - put a version on one side of the picture.
 * @emits tidy - act on the trays: move the going ones, or just leave when there are none.
 */
const props = defineProps({
  versions: { type: Array, required: true },
  beforeId: { type: String, default: "" },
  afterId: { type: String, default: "" },
  going: { type: Array, default: () => [] },
  hidden: { type: Boolean, default: false },
});
const emit = defineEmits(["update:going", "show", "tidy"]);

const root = ref(null);
const goes = (version) => props.going.includes(version.id);

const trays = computed(() => {
  const going = props.versions.filter(goes);
  return [
    {
      key: "keeping",
      title: "Keeping",
      icon: "mdi-check-circle",
      verb: "Remove",
      versions: props.versions.filter((v) => !goes(v)),
    },
    {
      key: "going",
      title: going.length ? "Going to the Scrapheap" : "Nothing is going",
      icon: "mdi-trash-can-outline",
      verb: "Keep",
      versions: going,
    },
  ];
});

const originalGoes = computed(() => props.versions.some((v) => v.original && goes(v)));

function sideOf(version) {
  if (version.id === props.afterId) return "after";
  return version.id === props.beforeId ? "before" : "";
}

/** The going list that keeps only these, and every locked one. */
const without = (ids) =>
  props.versions.filter((v) => !ids.includes(v.id) && !v.locked).map((v) => v.id);

const quicks = computed(() => {
  const after = props.versions.find((v) => v.id === props.afterId);
  return [
    { label: `Keep only ${after?.name ?? "After"}`, ids: [props.afterId] },
    { label: "Keep only these two", ids: [props.beforeId, props.afterId] },
  ].map((quick) => ({ ...quick, off: String(without(quick.ids)) === String(props.going) }));
});

function move(version) {
  const next = goes(version)
    ? props.going.filter((id) => id !== version.id)
    : props.versions.filter((v) => goes(v) || v === version).map((v) => v.id);
  void change(next, version.id);
}

function keepOnly(ids) {
  void change(without(ids));
}

const tiles = () => [...(root.value?.querySelectorAll(".version-tile") ?? [])];

/** Each tile slides from where it stood. The one pressed is drawn anew in the other tray, so its button takes the
 * focus back. */
async function change(next, pressedId = null) {
  const was = new Map(tiles().map((el) => [el.dataset.version, el.getBoundingClientRect().left]));
  emit("update:going", next);
  await nextTick();
  if (!root.value) return;
  const style = getComputedStyle(root.value);
  const duration = cssDurationMs(style, "--dur-2", 200);
  const easing = style.getPropertyValue("--ease-standard").trim() || "ease";
  const calm = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  for (const el of tiles()) {
    const by = was.get(el.dataset.version) - el.getBoundingClientRect().left;
    if (by && !calm) {
      el.animate?.([{ transform: `translateX(${by}px)` }, { transform: "none" }], {
        duration,
        easing,
      });
    }
  }
  // Last: the focus may scroll the trays, and every tile is measured by now.
  const pressed = pressedId && tiles().find((el) => el.dataset.version === pressedId);
  if (pressed) pressed.querySelector(".version-move")?.focus();
}
</script>

<!-- Not scoped: the app's "?" button floats over this corner, where the last button is. The ? key still works. -->
<style>
body:has(.version-trays) .shortcuts-fab {
  display: none;
}
</style>

<style scoped>
/* Dark in both themes, as the filmstrip it stands in for. */
.version-trays {
  --version-thumb: 80px;

  flex: 0 0 auto;
  display: flex;
  gap: var(--space-3);
  min-width: 0;
  padding: var(--space-3);
  overflow-x: auto;
  background: rgb(var(--v-theme-dark-surface));
  border-top: 1px solid rgba(var(--v-theme-on-dark-surface), 0.12);
  color: rgb(var(--v-theme-on-dark-surface));
  transition: opacity var(--dur-2) var(--ease-standard);
}

.version-trays.hidden {
  opacity: 0;
  pointer-events: none;
}

.version-tray {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  flex: none;
  padding: var(--space-3);
  border-radius: var(--radius-md);
}

.version-tray--keeping {
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.4);
  background: rgba(var(--v-theme-on-dark-surface), 0.12);
}

.version-tray--going {
  flex: 1 0 auto;
  min-width: 172px;
  border: 1px dashed rgba(var(--v-theme-on-dark-surface), 0.28);
  background: rgba(var(--v-theme-scrim), 0.34);
}

.version-tray-title {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--badge-size);
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
  white-space: nowrap;
}

.version-tray--keeping .version-tray-title .v-icon {
  color: rgb(var(--v-theme-dark-surface-primary));
}

.version-tray--going .version-tray-title {
  color: rgb(var(--v-theme-dark-surface-error));
}

.version-tray--going .version-tray-title--empty {
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}

.version-tray-count {
  display: grid;
  place-items: center;
  min-width: var(--badge-size);
  height: var(--badge-size);
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
  color: rgb(var(--v-theme-on-dark-surface));
  font-size: var(--text-2xs);
}

.version-tiles {
  display: flex;
  gap: var(--space-2);
  list-style: none;
}

.version-tile {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  width: var(--version-thumb);
}

.version-thumb {
  position: relative;
  width: var(--version-thumb);
  height: var(--version-thumb);
  border-radius: var(--radius-sm);
  overflow: hidden;
  cursor: pointer;
}

.version-thumb img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.version-thumb:hover {
  outline: 2px solid rgb(var(--v-theme-on-dark-surface));
  outline-offset: -2px;
}

.version-thumb:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  box-shadow: var(--focus-glow);
}

.version-tray--going .version-thumb img {
  filter: grayscale(1);
  opacity: 0.5;
}

.version-name {
  position: absolute;
  inset: auto 0 0;
  background: var(--scrim-photo-strong);
  font-size: var(--text-xs);
  font-weight: var(--weight-medium);
  line-height: var(--leading-body);
  text-align: center;
  font-variant-numeric: tabular-nums;
}

.version-tray--going .version-name {
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
  text-decoration: line-through;
}

.version-side {
  position: absolute;
  top: var(--space-1);
  left: var(--space-1);
  padding: 0 var(--kbd-side-tight);
  border-radius: var(--radius-pill);
  font-size: var(--text-2xs);
  font-weight: var(--weight-medium);
  line-height: var(--leading-body);
}

.version-side--before {
  background: rgb(var(--v-theme-secondary));
  color: rgb(var(--v-theme-on-secondary));
}

.version-side--after {
  background: rgb(var(--v-theme-tertiary));
  color: rgb(var(--v-theme-on-tertiary));
}

.version-bin {
  position: absolute;
  top: var(--space-1);
  right: var(--space-1);
  display: grid;
  place-items: center;
  width: var(--badge-size);
  height: var(--badge-size);
  border-radius: var(--radius-sm);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-dark-surface-error));
}

.version-locked {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  height: var(--control-h-sm);
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
  font-size: var(--text-xs);
}

.version-tray-empty,
.version-end-note {
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  text-align: center;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}

.version-tray-empty {
  max-width: 152px;
  margin: auto;
}

/* Always on screen: with many versions the trays scroll under it. */
.version-end {
  position: sticky;
  right: calc(-1 * var(--space-3));
  z-index: var(--z-raised);
  flex: 0 0 196px;
  margin: calc(-1 * var(--space-3));
  margin-left: 0;
  padding: var(--space-3);
  background: rgb(var(--v-theme-dark-surface));
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: var(--space-2);
}
</style>
