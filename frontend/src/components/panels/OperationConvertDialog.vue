<template>
  <!-- Names the copy an operation's page is about to make, for Convert and for
       Clone & edit. Mounted for one question: the name starts as suggested,
       selected, so Enter is enough. -->
  <AppDialog
    open
    :title="title"
    size="sm"
    @close="emit('close')"
    @accept="accept"
  >
    <p class="ocd-lead">{{ lead }}</p>
    <AppInput
      v-model="name"
      label="Name of the copy"
      autofocus
      autoselect
      :error="error"
    />
    <template #footer>
      <AppButton variant="secondary" key-hint="esc" @click="emit('close')"
        >Cancel</AppButton
      >
      <AppButton
        variant="primary"
        key-hint="enter"
        :icon-left="action.icon"
        :disabled="!ok"
        data-testid="operation-accept"
        @click="accept"
        >{{ action.label }}</AppButton
      >
    </template>
  </AppDialog>
</template>

<script setup>
import { computed, ref } from "vue";

import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";

/** The server's own cap on a workflow's name. */
const MAX_NAME_LENGTH = 200;

const props = defineProps({
  title: { type: String, required: true },
  lead: { type: String, required: true },
  suggested: { type: String, required: true },
  /** The verb: `{label, icon}`. */
  action: { type: Object, required: true },
});
const emit = defineEmits(["close", "accept"]);

const name = ref(props.suggested);
const error = computed(() =>
  name.value.trim().length > MAX_NAME_LENGTH
    ? `At most ${MAX_NAME_LENGTH} characters.`
    : "",
);
const ok = computed(() => !!name.value.trim() && !error.value);

function accept() {
  if (ok.value) emit("accept", name.value.trim());
}
</script>

<style scoped>
.ocd-lead {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-body);
}
</style>
