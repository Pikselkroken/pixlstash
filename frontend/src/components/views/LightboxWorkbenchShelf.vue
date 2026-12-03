<template>
  <!-- The Workbench shelf: the lightbox band's third view, after the pictures
       in this view and a clip's frames. The pictures on the Workbench of the
       project on show, at the filmstrip's height, the one on screen ringed in
       olive; a press shows one, × takes it off (it stays in the library). -->
  <div class="wb-shelf" data-testid="workbench-shelf">
    <div
      v-if="workbench.pictureIds.length"
      class="wb-shelf-strip"
      role="listbox"
      aria-label="Workbench"
    >
      <div
        v-for="id in workbench.pictureIds"
        :key="id"
        class="wb-shelf-tile"
        :class="{ 'wb-shelf-tile--on': String(id) === String(currentId) }"
        role="option"
        tabindex="0"
        :aria-selected="String(id) === String(currentId) ? 'true' : 'false'"
        :aria-label="`Picture ${id}`"
        :data-testid="`workbench-shelf-${id}`"
        @click="emit('show', id)"
        @keydown.enter.prevent="emit('show', id)"
        @keydown.delete.prevent="workbench.remove([id])"
      >
        <img :src="pictureThumbnailUrl(id)" alt="" loading="lazy" draggable="false" />
        <button
          type="button"
          class="wb-shelf-off"
          :aria-label="`Take picture ${id} off the Workbench`"
          @click.stop="workbench.remove([id])"
        >
          <v-icon size="14">mdi-close</v-icon>
        </button>
      </div>
    </div>
    <div v-else class="wb-shelf-empty">
      <span>Nothing on the Workbench yet. Press <kbd class="fm-kbd">W</kbd> on a picture.</span>
      <AppButton
        size="sm"
        on-dark
        icon-left="plus"
        data-testid="workbench-shelf-add"
        @click="pickerOpen = true"
      >
        Add pictures…
      </AppButton>
    </div>
    <PicturePicker
      v-if="pickerOpen"
      open
      subtitle="for the Workbench"
      :project="typeof workbench.scope === 'number' ? workbench.scope : null"
      @close="pickerOpen = false"
      @pick="onPicked"
    />
  </div>
</template>

<script setup>
import { ref } from "vue";
import AppButton from "../widgets/AppButton.vue";
import PicturePicker from "../widgets/PicturePicker.vue";
import { pictureThumbnailUrl } from "../../api/pictures";
import { useWorkbenchStore } from "../../stores/useWorkbenchStore";

defineProps({
  // The picture on screen, ringed when it is on the shelf.
  currentId: { type: [String, Number], default: null },
});
const emit = defineEmits(["show"]);

const workbench = useWorkbenchStore();
const pickerOpen = ref(false);

async function onPicked(picture) {
  pickerOpen.value = false;
  const id = picture?.id ?? picture;
  if (id != null) await workbench.add([id]);
}
</script>

<style scoped>
.wb-shelf {
  flex: 1;
  min-width: 0;
  height: 100%;
  display: flex;
  align-items: center;
}

.wb-shelf-strip {
  display: flex;
  gap: var(--space-2);
  overflow-x: auto;
  scrollbar-width: thin;
  min-width: 0;
}

.wb-shelf-tile {
  position: relative;
  flex: none;
  height: var(--filmstrip-thumb-h, 96px);
  aspect-ratio: 1;
  cursor: pointer;
}

.wb-shelf-tile img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
  opacity: var(--opacity-text-secondary);
  transition: opacity var(--dur-1) var(--ease-standard);
}

.wb-shelf-tile:hover img,
.wb-shelf-tile:focus-visible img,
.wb-shelf-tile--on img {
  opacity: 1;
}

/* The picture on screen: the filmstrip's olive ring. */
.wb-shelf-tile--on img {
  outline: var(--focus-width) solid rgb(var(--v-theme-dark-surface-primary));
  outline-offset: calc(-1 * var(--focus-width));
}

.wb-shelf-off {
  position: absolute;
  top: var(--space-1);
  right: var(--space-1);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-1);
  border-radius: var(--radius-sm);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-dark-surface));
  opacity: 0;
  transition: opacity var(--dur-1) var(--ease-standard);
}

.wb-shelf-tile:hover .wb-shelf-off,
.wb-shelf-tile:focus-within .wb-shelf-off {
  opacity: 1;
}

.wb-shelf-empty {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  padding-left: var(--space-3);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
}
</style>
