<template>
  <!-- A row's fit on an operation's page: Fits, the reason it does not, or
       that it is being or has yet to be checked. -->
  <span
    class="ofs"
    :class="{
      'ofs--ok': fit.fits,
      'ofs--no': fit.checked && !fit.fits,
    }"
  >
    <Tooltip v-if="fit.tip" :text="fit.tip" activator="parent" />
    <v-progress-circular v-if="fit.busy" indeterminate size="14" width="2" />
    <v-icon v-else-if="fit.fits" size="14" aria-hidden="true">mdi-check</v-icon>
    <v-icon v-else-if="fit.checked" size="14" aria-hidden="true"
      >mdi-alert-outline</v-icon
    >
    <span>{{ words }}</span>
  </span>
</template>

<script setup>
import { computed } from "vue";
import { VIcon } from "vuetify/components";

import Tooltip from "../widgets/Tooltip.vue";

const props = defineProps({
  /** `{fits, checked, text, tip, pending?, busy?}` from the page. */
  fit: { type: Object, required: true },
});

const words = computed(() => {
  if (props.fit.busy) return "Checking…";
  if (props.fit.pending) return "Waiting to check";
  return props.fit.text;
});
</script>

<style scoped>
.ofs {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: var(--space-2);
  width: calc(2 * var(--space-9) + var(--space-7));
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.ofs--ok {
  color: rgb(var(--v-theme-surface-success));
}

.ofs--no {
  color: rgb(var(--v-theme-surface-warning));
}
</style>
