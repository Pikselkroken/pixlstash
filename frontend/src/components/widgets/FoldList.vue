<template>
  <!-- A pane's sections, one line each when folded, and open for as long as
       they fit: opening one folds the one used longest ago, so the pane does
       not scroll. What is wanted open is remembered app-wide
       (`useFoldSections`); what fits is worked out here from the measured
       heights. -->
  <div ref="rootRef" class="fold-list">
    <slot />
  </div>
</template>

<script>
export const FOLD_HOST = Symbol("foldHost");
</script>

<script setup>
import {
  computed,
  onBeforeUnmount,
  onMounted,
  provide,
  ref,
  shallowReactive,
  shallowRef,
  toRef,
  watch,
} from "vue";
import { fitSections, foldSignature } from "../../composables/useFoldSections";

const props = defineProps({
  /**
   * The next picture is still being read: the open sections keep their height
   * and nothing folds or opens for want of room, so the pane does not jump.
   */
  hold: { type: Boolean, default: false },
});

const rootRef = ref(null);
const height = ref(0);
// Every mounted section, by name: `{ name, rank, defaultOpen, head, body }`.
const sections = shallowReactive(new Map());

const fit = computed(() => fitSections([...sections.values()], height.value));
// `hold` keeps the last answer about room, but a press on a head is always
// followed.
const shown = shallowRef(new Map());
watch(
  [fit, () => props.hold, foldSignature],
  ([next, hold, signature], old) => {
    if (!hold || signature !== old?.[2]) shown.value = next;
  },
  { immediate: true, flush: "sync" },
);

provide(FOLD_HOST, {
  hold: toRef(props, "hold"),
  shown,
  register: (name, entry) => sections.set(name, entry),
  unregister: (name) => sections.delete(name),
});

let observer = null;
onMounted(() => {
  if (typeof ResizeObserver === "undefined") return;
  observer = new ResizeObserver(() => {
    height.value = rootRef.value?.clientHeight ?? 0;
  });
  observer.observe(rootRef.value);
});
onBeforeUnmount(() => observer?.disconnect());
</script>

<style scoped>
/* It takes what the pane has left, and scrolls when that is less than its heads
   and a little of one section. The basis is the room it asks for in a pane
   that can scroll as a whole (Info); over a pinned footer it gives way. */
.fold-list {
  position: relative;
  flex: 1 1 calc(8 * var(--control-h-bar));
  min-height: 0;
  overflow: hidden auto;
  scrollbar-width: thin;
}

/* Straight under a tab band: the first head's rule lies on the band's. */
.fold-list:first-child {
  margin-top: -1px;
}
</style>
