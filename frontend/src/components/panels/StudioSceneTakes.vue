<script setup>
/**
 * The open scene's takes, in the Studio sidebar under the scene: the shoots
 * still drawing, then its stills and clips, newest first. The scene's
 * lightbox reads them (`store.sceneTakes`). They select as a picture grid's
 * pictures do (`store.selectedTakes`): click selects, Ctrl adds, Shift
 * ranges, a click on the one selected goes back to the stage, a double click
 * opens the Lightbox. One selected shows on the scene's stage; its pill, its
 * menu (a right-click here, `store.takeMenuRequest`) and Delete act on them.
 */
import { computed } from "vue";
import { pictureThumbnailUrl } from "../../api/pictures";
import { useOpenInLightbox } from "../../composables/useOpenInLightbox";
import { useStudioStore } from "../../stores/useStudioStore";

const props = defineProps({
  sceneId: { type: Number, required: true },
});

const store = useStudioStore();

const read = computed(() =>
  store.sceneTakes?.sceneId === props.sceneId ? store.sceneTakes : null,
);

const openInLightbox = useOpenInLightbox();
const isOn = (pictureId) => store.selectedTakes.includes(pictureId);

// The Shift anchor is the take clicked last, as the photo grid's is.
let lastPicked = null;

function pick(pictureId, event) {
  const selected = store.selectedTakes;
  const ids = read.value?.takes.map((t) => t.picture_id) ?? [];
  if (event?.shiftKey) {
    const index = ids.indexOf(pictureId);
    const anchor = ids.indexOf(lastPicked);
    const from = anchor < 0 ? index : anchor;
    const [start, end] = from <= index ? [from, index] : [index, from];
    store.selectedTakes = ids.slice(start, end + 1);
    return;
  }
  lastPicked = pictureId;
  if (event?.ctrlKey || event?.metaKey) {
    store.selectedTakes = selected.includes(pictureId)
      ? selected.filter((id) => id !== pictureId)
      : [...selected, pictureId];
  } else {
    store.selectedTakes = selected.length === 1 && selected[0] === pictureId ? [] : [pictureId];
  }
}

/** A right-click: it selects the take unless it is already in the selection,
 * and asks the scene's lightbox for the menu, where the verbs run. */
function menu(pictureId, event) {
  if (!isOn(pictureId)) store.selectedTakes = [pictureId];
  store.takeMenuRequest = {
    sceneId: props.sceneId,
    pictureId,
    clientX: event.clientX,
    clientY: event.clientY,
    currentTarget: event.currentTarget,
  };
}
</script>

<template>
  <div v-if="read" class="studio-takes" data-testid="studio-takes">
    <span class="studio-takes__label">Takes</span>
    <div
      v-if="read.runs.length || read.takes.length"
      class="studio-takes__grid"
      role="list"
      aria-label="Takes"
      @click.self="store.selectedTakes = []"
    >
      <div
        v-for="run in read.runs"
        :key="run.key"
        class="studio-take studio-take--drawing"
        role="listitem"
      >
        {{ run.kind === "clip" ? "Filming…" : "Drawing…" }}
      </div>
      <div v-for="(take, i) in read.takes" :key="take.picture_id" role="listitem">
        <button
          type="button"
          class="studio-take"
          :class="{ 'studio-take--on': isOn(take.picture_id) }"
          :aria-label="`Take ${read.takes.length - i}, a ${take.kind === 'clip' ? 'clip' : 'still'}`"
          :aria-pressed="isOn(take.picture_id)"
          :data-testid="`scene-take-${take.picture_id}`"
          @click="pick(take.picture_id, $event)"
          @dblclick="openInLightbox(take.picture_id)"
          @contextmenu.prevent="menu(take.picture_id, $event)"
        >
          <img :src="pictureThumbnailUrl(take.picture_id)" alt="" loading="lazy" />
          <span v-if="take.kind === 'clip'" class="studio-take__clip"
            ><v-icon size="12">mdi-play</v-icon>Clip</span
          >
        </button>
      </div>
    </div>
    <p v-else class="studio-takes__hint">
      No takes yet. Shoot draws the scene as it stands.
    </p>
  </div>
</template>

<style scoped>
/* On the rows' left edge (rail + pad), one step under the scene's row unless
   the parent sets --depth. */
.studio-takes {
  padding: var(--space-2) var(--sidebar-right-edge, var(--space-3)) var(--space-2)
    calc(3px + var(--space-3) + var(--depth, 1) * var(--indent-step));
}

.studio-takes__label {
  display: block;
  margin-bottom: var(--space-2);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  letter-spacing: var(--tracking-label);
  text-transform: uppercase;
  color: rgba(var(--v-theme-sidebar-text), 0.7);
}

.studio-takes__grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(64px, 1fr));
  gap: var(--space-1);
}

.studio-take {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  aspect-ratio: 1;
  padding: 0;
  border: 0;
  border-radius: var(--radius-sm);
  overflow: hidden;
  background: rgba(var(--v-theme-sidebar-text), 0.08);
  cursor: pointer;
}

.studio-take img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.studio-take:focus-visible {
  outline: 2px solid var(--active-bar);
  outline-offset: 1px;
}

.studio-take--on {
  box-shadow: 0 0 0 2px var(--active-bar);
}

.studio-take--drawing {
  border: 1px dashed rgba(var(--v-theme-sidebar-text), 0.35);
  background: transparent;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-sidebar-text), 0.7);
  cursor: default;
}

.studio-take__clip {
  position: absolute;
  left: var(--space-1);
  bottom: var(--space-1);
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 0 var(--space-2) 0 var(--space-1);
  border-radius: var(--radius-pill);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-secondary));
  font-size: var(--text-2xs);
}

.studio-takes__hint {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: rgba(var(--v-theme-sidebar-text), 0.7);
}
</style>
