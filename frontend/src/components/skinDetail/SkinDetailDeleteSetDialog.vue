<template>
  <!-- Delete set confirm (design D v2, section 5). It names the layers that stay
       because other sets use them, and the layers only this set holds. Those
       are kept unless the box is ticked. Pictures already drawn are not touched. -->
  <AppDialog
    :open="open"
    title="Delete set"
    :subtitle="set?.name ?? ''"
    size="sm"
    @close="emit('close')"
  >
    <p class="skin-delete-set__text">
      Delete the set “{{ set?.name }}”? This cannot be undone.
    </p>
    <template v-if="surviving.length">
      <p class="skin-delete-set__text">
        {{ names(surviving) }} stays: other sets use {{ surviving.length === 1 ? "it" : "them" }}.
      </p>
    </template>
    <template v-if="onlyHere.length">
      <p class="skin-delete-set__text">Only in this set:</p>
      <ul class="skin-delete-set__list">
        <li v-for="layer in onlyHere" :key="layer.id">{{ layer.name }}</li>
      </ul>
      <label class="skin-delete-set__check">
        <input v-model="deleteLayers" type="checkbox" data-testid="skin-delete-layers" />
        Delete {{ onlyHere.length === 1 ? "this layer" : `those ${onlyHere.length} layers` }} too
      </label>
      <p class="skin-delete-set__note">
        {{
          deleteLayers
            ? "They are deleted with the set."
            : "Left unticked, they are kept under “Not in a set” in Add layer."
        }}
      </p>
    </template>
    <p class="skin-delete-set__note">
      Pictures that already have {{ set?.name }} applied keep it: nothing is redrawn.
    </p>
    <template #footer>
      <AppButton variant="ghost" @click="emit('close')">Cancel</AppButton>
      <AppButton
        variant="danger"
        data-testid="skin-delete-set-confirm"
        @click="emit('confirm', { deleteLayers })"
        >Delete set</AppButton
      >
    </template>
  </AppDialog>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";

/**
 * @prop plan - `{surviving, onlyHere}` from `deletePlan`.
 * @emits confirm({deleteLayers}) - `deleteLayers` is true only when ticked.
 */
const props = defineProps({
  open: { type: Boolean, default: false },
  set: { type: Object, default: null },
  plan: { type: Object, default: () => ({ surviving: [], onlyHere: [] }) },
});
const emit = defineEmits(["close", "confirm"]);

// Unticked on every open: the safe choice is the default.
const deleteLayers = ref(false);
watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) deleteLayers.value = false;
  },
);

const surviving = computed(() => props.plan.surviving ?? []);
const onlyHere = computed(() => props.plan.onlyHere ?? []);
const names = (layers) => layers.map((l) => `“${l.name}”`).join(", ");
</script>

<style scoped>
.skin-delete-set__text,
.skin-delete-set__note {
  margin: 0 0 var(--space-3);
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
}

.skin-delete-set__note {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.skin-delete-set__list {
  margin: 0 0 var(--space-3);
  padding-left: var(--space-5);
  font-size: var(--text-sm);
}

.skin-delete-set__check {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
}
</style>
