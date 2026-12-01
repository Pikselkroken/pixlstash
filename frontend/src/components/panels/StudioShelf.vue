<template>
  <section
    class="shelf"
    :class="{ 'shelf--landing': landing }"
    aria-label="Cast and props to put in the scene"
    data-testid="scene-shelf"
  >
    <div v-for="col in columns" :key="col.kind" class="shelf-col" :class="`shelf-col--${col.kind}`">
      <div class="shelf-head">
        <span class="section-label">{{ col.title }}</span>
        <span class="shelf-count">{{ col.items.length }}</span>
        <span v-if="col.kind === 'cast' && narrowed && !find" class="shelf-note"
          >Favourites and this scene's project; Find for everyone</span
        >
        <AppInput
          v-if="col.kind === 'cast'"
          v-model="find"
          class="shelf-find"
          icon="magnify"
          placeholder="Find cast or props"
          aria-label="Find cast or props"
          data-testid="scene-shelf-find"
        />
      </div>
      <div class="shelf-grid" role="list" :aria-label="col.title">
        <!-- Where a box dragged off the stage will land. -->
        <div v-if="landing === col.kind" class="shelf-tile shelf-tile--slot" aria-hidden="true">
          <span class="shelf-thumb"></span>
        </div>
        <div
          v-for="item in col.items"
          :key="item.id"
          class="shelf-tile"
          role="listitem"
        >
          <div
            class="shelf-thumb"
            role="button"
            tabindex="0"
            draggable="true"
            :aria-label="tileLabel(col.kind, item)"
            :data-testid="`scene-shelf-${col.kind}-${item.id}`"
            @dragstart="onDragStart($event, col.kind, item.id)"
            @dragend="emit('drag', null)"
            @keydown.enter.prevent="emit($event.shiftKey ? 'recast' : 'add', col.kind, item.id)"
          >
            <!-- A person shows their face, cropped by the server from their
                 face box; with no face found, their whole picture. -->
            <img
              v-if="col.kind === 'cast' && !faceless.has(item.id)"
              :src="characterThumbnailUrl(item.id)"
              alt=""
              draggable="false"
              loading="lazy"
              @error="faceless.add(item.id)"
            />
            <img
              v-else-if="item.picture"
              :src="pictureThumbnailUrl(item.picture)"
              alt=""
              draggable="false"
              loading="lazy"
            />
            <v-icon v-else size="22" class="shelf-none">{{ STUDIO_KINDS[col.kind].icon }}</v-icon>
          </div>
          <span v-if="col.kind === 'cast' && inScene.has(item.id)" class="shelf-badge" aria-hidden="true"
            ><v-icon size="12">mdi-check</v-icon></span
          >
          <span v-else-if="col.kind === 'prop' && propCounts.get(item.id)" class="shelf-badge" aria-hidden="true"
            >×{{ propCounts.get(item.id) }}</span
          >
          <span class="shelf-name">{{ item.name }}</span>
        </div>
        <div class="shelf-tile shelf-tile--new">
          <button
            type="button"
            class="shelf-thumb"
            :aria-label="col.kind === 'cast' ? 'New cast member…' : 'Draw a new prop…'"
            :data-testid="`scene-shelf-new-${col.kind}`"
            @click="emit('new', col.kind)"
          >
            <v-icon size="22">mdi-plus</v-icon>
          </button>
          <span class="shelf-name">New…</span>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup>
/**
 * The shelf under a scene's stage: the project's cast and props as
 * thumbnails to drag onto the stage. Dropping is the stage's business; the
 * shelf says what is being dragged (`drag`) and what Enter asks for: `add`,
 * or with Shift `recast` the selected box. Find filters both columns.
 */
import { computed, reactive } from "vue";
import { VIcon } from "vuetify/components";
import AppInput from "../widgets/AppInput.vue";
import { characterThumbnailUrl } from "../../api/characters";
import { pictureThumbnailUrl } from "../../api/pictures";
import { STUDIO_KINDS } from "../../utils/studioKinds";

const props = defineProps({
  /** `{ id, name, picture }` each; `picture` is a picture id or null. A
   * person's tile shows their face crop, `picture` when that fails to load
   * (404: no face found). */
  cast: { type: Array, default: () => [] },
  props: { type: Array, default: () => [] },
  /** The cast ids already in the scene. */
  inScene: { type: Set, default: () => new Set() },
  /** How many times each prop is placed, by id. */
  propCounts: { type: Map, default: () => new Map() },
  /** The kind of a box being dragged off the stage over the shelf, or "". */
  landing: { type: String, default: "" },
  /** The lists are narrowed (Any project) until something is typed in Find. */
  narrowed: { type: Boolean, default: false },
});
const emit = defineEmits(["add", "recast", "new", "drag"]);

const find = defineModel("find", { type: String, default: "" });
// Cast ids whose face crop failed to load, almost always a 404 for no face
// found (an <img> cannot see the status): they show `picture` until remount.
const faceless = reactive(new Set());

const matches = (item) => item.name.toLowerCase().includes(find.value.trim().toLowerCase());
const columns = computed(() => [
  { kind: "cast", title: "Cast", items: props.cast.filter(matches) },
  { kind: "prop", title: "Props", items: props.props.filter(matches) },
]);

function tileLabel(kind, item) {
  const where =
    kind === "cast" && props.inScene.has(item.id)
      ? ", in the scene"
      : kind === "prop" && props.propCounts.get(item.id)
        ? `, placed ${props.propCounts.get(item.id)}×`
        : "";
  return `${item.name}${where}. Drag onto the stage, or Enter to add; Shift+Enter recasts the selected box.`;
}

// The stage reads what is dragged from `drag`: a drag's data cannot be read
// until the drop, and the preview needs it before.
function onDragStart(event, kind, id) {
  event.dataTransfer?.setData("text/plain", `${kind}:${id}`);
  if (event.dataTransfer) event.dataTransfer.effectAllowed = "copyMove";
  emit("drag", { kind, id });
}
</script>

<style scoped>
/* The shelf takes every pixel under the stage: Cast beside Props, each a
   grid of thumbnails that scrolls on its own, its last row fading out. */
.shelf {
  flex: 1 0 216px;
  min-height: 216px;
  display: flex;
  gap: var(--space-5);
  padding: var(--space-4) var(--space-5);
  background: rgb(var(--v-theme-sidebar));
  border: 1px solid rgb(var(--v-theme-divider));
  border-radius: var(--radius-md);
  overflow: hidden;
}

.shelf-col {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.shelf-col--cast {
  flex: 4;
}

.shelf-col--prop {
  flex: 3;
  padding-left: var(--space-5);
  border-left: 1px solid rgb(var(--v-theme-divider));
}

.shelf-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
}

.shelf-count {
  font-size: var(--text-xs);
  font-variant-numeric: tabular-nums;
  opacity: var(--opacity-text-secondary);
}

.shelf-find {
  flex: none;
  margin-left: auto;
  width: 180px;
}

.shelf-note {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.shelf-grid {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: grid;
  grid-template-columns: repeat(auto-fill, 78px);
  gap: var(--space-3);
  align-content: start;
  justify-content: space-between;
  padding: var(--space-1);
  -webkit-mask-image: linear-gradient(#000 calc(100% - var(--space-6)), transparent);
  mask-image: linear-gradient(#000 calc(100% - var(--space-6)), transparent);
}

.shelf-tile {
  position: relative;
  width: 78px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--space-1);
}

.shelf-thumb {
  width: 78px;
  height: 78px;
  padding: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  color: inherit;
  cursor: grab;
}

.shelf-thumb:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
}

.shelf-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  pointer-events: none;
}

.shelf-none {
  opacity: var(--opacity-text-secondary);
}

.shelf-name {
  max-width: 80px;
  font-size: var(--text-xs);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* In the scene: a neutral count pill, never a hue (counts are neutral). */
.shelf-badge {
  position: absolute;
  right: calc(-1 * var(--space-1));
  top: 62px;
  min-width: var(--badge-size);
  height: var(--badge-size);
  padding: 0 var(--space-1);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-cancel-button));
  color: rgb(var(--v-theme-cancel-button-text));
  font-size: var(--text-2xs);
  box-shadow: 0 0 0 2px rgb(var(--v-theme-sidebar));
}

.shelf-tile--new .shelf-thumb,
.shelf-tile--slot .shelf-thumb {
  border-style: dashed;
  background: none;
  cursor: pointer;
}

.shelf-tile--new .shelf-thumb {
  opacity: var(--opacity-text-secondary);
}

.shelf-tile--new .shelf-thumb:hover {
  opacity: 1;
  background: var(--hover-wash);
}

/* The drop target: hue-free, neither selected (olive) nor an action (amber). */
.shelf-tile--slot .shelf-thumb {
  border: 2px dashed rgb(var(--v-theme-on-surface));
  background: var(--hover-wash);
}

.shelf-tile--new .shelf-name {
  opacity: var(--opacity-text-secondary);
}
</style>
