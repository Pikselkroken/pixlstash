<template>
  <!-- The way out of a view that stands in for another (the lightbox, a
       training run's page): a chevron, the name of where it goes, and the Esc
       keycap. The keycap is a promise, so the view that mounts this must bind
       Escape to the same exit, or pass `escape-key` false to drop the keycap
       and the shortcut. Narrow windows keep the chevron only; the aria-label
       keeps the name when the label is hidden. -->
  <AppBarButton
    icon="chevron-left"
    :aria-keyshortcuts="escapeKey ? 'Escape' : undefined"
    :aria-label="label"
    :tooltip="tooltip"
  >
    <span class="view-back-label">{{ label }}</span>
    <kbd v-if="escapeKey" class="bar-btn-kbd" aria-hidden="true">Esc</kbd>
  </AppBarButton>
</template>

<script setup>
import AppBarButton from "./AppBarButton.vue";

defineProps({
  // Where the button goes, named as that view names itself.
  label: { type: String, required: true },
  tooltip: { type: String, required: true },
  // Whether Escape takes the same way out. False where the view keeps Escape
  // for itself (the detached Lightbox window, #3331).
  escapeKey: { type: Boolean, default: true },
});
</script>

<style scoped>
@media (max-width: 900px) {
  .view-back-label,
  .bar-btn-kbd {
    display: none;
  }
}
</style>
