<template>
  <div
    class="plugin-ui-root"
    :class="{
      'plugin-ui--dark': tone === 'dark',
      'plugin-ui--auto': tone !== 'dark',
    }"
  >
    <div v-if="!plugin" class="plugin-ui-note">No plugin selected.</div>
    <div v-else>
      <div
        v-if="showDescription && plugin.description"
        class="plugin-ui-description"
      >
        {{ plugin.description }}
      </div>
      <div v-if="!parameterFields.length" class="plugin-ui-note">
        This plugin has no parameters.
      </div>
      <div
        v-for="(field, index) in parameterFields"
        :key="field.name"
        class="plugin-ui-field"
        :class="{
          'plugin-ui-field--after-description':
            index === 0 && showDescription && !!plugin.description,
        }"
      >
        <label
          :for="fieldControlId(index)"
          :class="['plugin-ui-label', labelClass]"
        >
          {{ field.label || field.name }}
        </label>

        <select
          v-if="
            field.type === 'string' &&
            Array.isArray(field.enum) &&
            field.enum.length
          "
          :id="fieldControlId(index)"
          v-model="formValues[field.name]"
          :class="inputClass ? [inputClass] : ['plugin-ui-input']"
          :aria-describedby="fieldDescriptionId(field, index)"
        >
          <option v-for="choice in field.enum" :key="choice" :value="choice">
            {{ (field.enumLabels && field.enumLabels[choice]) || choice }}
          </option>
        </select>

        <!-- A number with fixed stops (`enum`) is a slider over them. -->
        <div v-else-if="isStops(field)" class="plugin-ui-stops">
          <input
            :id="fieldControlId(index)"
            type="range"
            class="plugin-ui-range"
            min="0"
            :max="field.enum.length - 1"
            step="1"
            :value="stopIndex(field)"
            :aria-valuetext="stopLabel(field, formValues[field.name])"
            :aria-describedby="fieldDescriptionId(field, index)"
            @input="
              formValues[field.name] = field.enum[Number($event.target.value)]
            "
          />
          <div class="plugin-ui-stops__scale" aria-hidden="true">
            <span
              v-for="stop in field.enum"
              :key="stop"
              :class="{
                'plugin-ui-stops__on': stop === formValues[field.name],
              }"
              >{{ stopLabel(field, stop) }}</span
            >
          </div>
        </div>

        <input
          v-else-if="field.type === 'number' || field.type === 'integer'"
          :id="fieldControlId(index)"
          v-model.number="formValues[field.name]"
          type="number"
          :class="inputClass ? [inputClass] : ['plugin-ui-input']"
          :min="field.min ?? undefined"
          :max="field.max ?? undefined"
          :step="field.step ?? (field.type === 'integer' ? 1 : undefined)"
          :aria-describedby="fieldDescriptionId(field, index)"
        />

        <label
          v-else-if="field.type === 'boolean'"
          class="plugin-ui-checkbox-row"
        >
          <input
            :id="fieldControlId(index)"
            v-model="formValues[field.name]"
            type="checkbox"
            :aria-describedby="fieldDescriptionId(field, index)"
          />
          <span>Enabled</span>
        </label>

        <input
          v-else
          :id="fieldControlId(index)"
          v-model="formValues[field.name]"
          type="text"
          :class="inputClass ? [inputClass] : ['plugin-ui-input']"
          :aria-describedby="fieldDescriptionId(field, index)"
        />

        <div
          v-if="field.description"
          :id="fieldHelpId(index)"
          class="plugin-ui-help"
        >
          {{ field.description }}
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, reactive, ref, useId, watch } from "vue";

const props = defineProps({
  plugin: { type: Object, default: null },
  modelValue: { type: Object, default: () => ({}) },
  showDescription: { type: Boolean, default: true },
  tone: { type: String, default: "auto" },
  inputClass: { type: String, default: "" },
  labelClass: { type: String, default: "" },
});

const emit = defineEmits(["update:modelValue"]);

const formValues = reactive({});
const isSyncingFromProps = ref(false);
const lastEmittedSignature = ref("");
const formId = useId();

function fieldControlId(index) {
  return `${formId}-plugin-parameter-${index}`;
}

function fieldHelpId(index) {
  return `${fieldControlId(index)}-help`;
}

function fieldDescriptionId(field, index) {
  return field.description ? fieldHelpId(index) : undefined;
}

function isStops(field) {
  return (
    (field.type === "number" || field.type === "integer") &&
    Array.isArray(field.enum) &&
    field.enum.length > 1
  );
}

function stopIndex(field) {
  return Math.max(0, field.enum.indexOf(formValues[field.name]));
}

function stopLabel(field, stop) {
  return field.enumLabels?.[stop] ?? `${stop}${field.unit ?? ""}`;
}

const parameterFields = computed(() => {
  if (!props.plugin || !Array.isArray(props.plugin.parameters)) return [];
  return props.plugin.parameters.filter((field) => field && field.name);
});

function coerceDefault(field) {
  if (field.default !== undefined) return cloneParameterValue(field.default);
  if (field.type === "boolean") return false;
  if (field.type === "number" || field.type === "integer") return 0;
  if (Array.isArray(field.enum) && field.enum.length) return field.enum[0];
  return "";
}

function cloneParameterValue(value) {
  if (value == null) return value;
  if (typeof value !== "object") return value;
  try {
    return structuredClone(value);
  } catch {
    try {
      return JSON.parse(JSON.stringify(value));
    } catch {
      return value;
    }
  }
}

function stableStringify(value) {
  if (value === null || value === undefined) return String(value);
  if (typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) {
    return `[${value.map((entry) => stableStringify(entry)).join(",")}]`;
  }
  const keys = Object.keys(value).sort();
  return `{${keys
    .map((key) => `${JSON.stringify(key)}:${stableStringify(value[key])}`)
    .join(",")}}`;
}

function currentPayloadFromForm() {
  const payload = {};
  for (const field of parameterFields.value) {
    payload[field.name] = formValues[field.name];
  }
  return payload;
}

function syncModelValueIntoForm() {
  isSyncingFromProps.value = true;
  const incoming =
    props.modelValue && typeof props.modelValue === "object"
      ? props.modelValue
      : {};

  const fieldNames = new Set(parameterFields.value.map((field) => field.name));

  for (const key of Object.keys(formValues)) {
    if (!fieldNames.has(key)) {
      delete formValues[key];
    }
  }

  for (const field of parameterFields.value) {
    const name = field.name;
    const nextValue = Object.prototype.hasOwnProperty.call(incoming, name)
      ? cloneParameterValue(incoming[name])
      : coerceDefault(field);
    const currentSignature = stableStringify(formValues[name]);
    const nextSignature = stableStringify(nextValue);
    if (currentSignature !== nextSignature) {
      formValues[name] = nextValue;
    }
  }

  lastEmittedSignature.value = stableStringify(currentPayloadFromForm());
  isSyncingFromProps.value = false;
}

function resetFormFromPlugin() {
  syncModelValueIntoForm();
}

watch(
  () => props.plugin,
  () => {
    resetFormFromPlugin();
  },
  { immediate: true },
);

watch(
  () => props.modelValue,
  () => {
    syncModelValueIntoForm();
  },
);

watch(
  formValues,
  () => {
    if (isSyncingFromProps.value) return;
    emitValue();
  },
  { deep: true },
);

function emitValue() {
  const payload = currentPayloadFromForm();
  const signature = stableStringify(payload);
  if (signature === lastEmittedSignature.value) return;
  lastEmittedSignature.value = signature;
  emit("update:modelValue", payload);
}
</script>

<style scoped>
.plugin-ui-stops {
  display: grid;
  gap: var(--space-1);
}

.plugin-ui-range {
  width: 100%;
  margin: 0;
  accent-color: rgb(var(--v-theme-primary));
  cursor: pointer;
}

.plugin-ui-stops__scale {
  display: flex;
  justify-content: space-between;
  font-size: var(--text-xs);
}

.plugin-ui-stops__scale span {
  opacity: var(--opacity-text-secondary);
}

.plugin-ui-stops__scale .plugin-ui-stops__on {
  font-weight: var(--weight-semibold);
  opacity: 1;
}

.plugin-ui-root {
  display: grid;
  gap: var(--space-3);
  min-width: 0;
}

.plugin-ui--auto {
  color: rgb(var(--v-theme-on-surface));
}

.plugin-ui--dark {
  color: rgb(var(--v-theme-on-dark-surface));
}

.plugin-ui-description {
  font-size: var(--text-xs);
  opacity: 0.75;
  overflow-wrap: anywhere;
}

.plugin-ui-note {
  opacity: 0.8;
  overflow-wrap: anywhere;
}

.plugin-ui-field {
  display: grid;
  gap: var(--space-2);
  min-width: 0;
}

.plugin-ui-field--after-description {
  margin-top: var(--space-3);
}

.plugin-ui-label {
  display: block;
  font-size: var(--text-sm);
  margin-bottom: var(--space-2);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: inherit;
  overflow-wrap: anywhere;
}

.plugin-menu-label {
  display: block;
  font-size: var(--text-xs);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  margin-bottom: var(--space-2);
  opacity: 0.9;
}

.lightbox-comfy-field-label {
  font-size: var(--text-2xs);
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}

.plugin-ui-input {
  width: 100%;
  min-width: 0;
  min-height: 32px;
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
}

.plugin-run-select {
  width: 100%;
  height: 32px;
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-primary), 0.4);
  background: rgba(var(--v-theme-background), 0.7);
  color: rgb(var(--v-theme-on-background));
  padding: 0 var(--space-3);
}

.lightbox-comfy-select {
  width: 100%;
  background: rgba(var(--v-theme-shadow), 0.45);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  color: rgb(var(--v-theme-on-dark-surface));
  border-radius: var(--radius-md);
  padding: var(--space-2) var(--space-3);
  font-size: var(--text-xs);
}

.plugin-ui--auto .plugin-ui-input {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.25);
  background: rgba(var(--v-theme-surface), 0.9);
  color: rgb(var(--v-theme-on-surface));
}

.plugin-ui--dark .plugin-ui-input {
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.18);
  background: rgba(var(--v-theme-shadow), 0.45);
  color: rgb(var(--v-theme-on-dark-surface));
}

.plugin-ui-checkbox-row {
  display: inline-flex;
  align-items: center;
  gap: var(--space-3);
}

.plugin-ui--auto .plugin-ui-checkbox-row {
  color: rgb(var(--v-theme-on-surface));
}

.plugin-ui--dark .plugin-ui-checkbox-row {
  color: rgb(var(--v-theme-on-dark-surface));
}

.plugin-ui-help {
  font-size: var(--text-xs);
  opacity: 0.75;
  overflow-wrap: anywhere;
}

.plugin-ui--auto .plugin-ui-help,
.plugin-ui--auto .plugin-ui-description,
.plugin-ui--auto .plugin-ui-note {
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.plugin-ui--dark .plugin-ui-help,
.plugin-ui--dark .plugin-ui-description,
.plugin-ui--dark .plugin-ui-note {
  color: rgba(var(--v-theme-on-dark-surface), 0.72);
}
</style>
