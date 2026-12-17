<template>
  <AppInput
    ref="nameInputRef"
    v-model="person.name"
    label="Name *"
    placeholder="Name"
    icon="account-outline"
    @enter="emit('enter')"
  />
  <AppTextarea
    v-model="person.description"
    label="Description"
    placeholder="A short description of this person…"
    :rows="3"
  />
  <AppTextarea
    v-model="person.extra_metadata"
    label="Metadata"
    placeholder="Notes, source, tags…"
    :rows="2"
  />
  <AppSelect
    v-model="projectSelection"
    label="Projects"
    :options="projectOptions"
    :multiple="true"
  />
</template>

<script setup>
/**
 * A person's own fields: name, description, metadata and projects. The New
 * person / Edit person dialog (CharacterEditor) and the first step of the
 * new-person wizard (CharacterSheetsDialog) both fill them, so the two forms
 * cannot drift. The model is the form's object (`project_ids` numeric); the
 * fields write into it in place.
 */
import { computed, ref } from "vue";
import AppInput from "../widgets/AppInput.vue";
import AppSelect from "../widgets/AppSelect.vue";
import AppTextarea from "../widgets/AppTextarea.vue";

const person = defineModel({ type: Object, required: true });

const props = defineProps({
  projects: { type: Array, default: () => [] },
});

const emit = defineEmits(["enter"]);

const projectOptions = computed(() =>
  props.projects.map((p) => ({ value: String(p.id), label: p.name })),
);

const projectSelection = computed({
  get: () => (person.value.project_ids ?? []).map(String),
  set: (v) => {
    person.value.project_ids = v.map(Number);
  },
});

const nameInputRef = ref(null);

defineExpose({
  focus: () => nameInputRef.value?.focus?.(),
  select: () => nameInputRef.value?.select?.(),
});
</script>
