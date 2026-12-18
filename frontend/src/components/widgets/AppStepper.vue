<template>
  <div class="app-stepper" :style="{ width: width + 'px' }">
    <button
      type="button"
      class="app-stepper__btn"
      aria-label="Decrease"
      :disabled="disabled"
      @click="bump(-step)"
    >
      <Tooltip text="Decrease" activator="parent" :describe="false" />
      <v-icon size="17">mdi-minus</v-icon>
    </button>
    <input
      class="app-stepper__input"
      :class="{ 'app-stepper__input--mono': mono }"
      type="text"
      inputmode="numeric"
      :aria-label="ariaLabel"
      :value="modelValue"
      :disabled="disabled"
      @input="onInput"
      @blur="onBlur"
    />
    <button
      type="button"
      class="app-stepper__btn"
      aria-label="Increase"
      :disabled="disabled"
      @click="bump(step)"
    >
      <Tooltip text="Increase" activator="parent" :describe="false" />
      <v-icon size="17">mdi-plus</v-icon>
    </button>
  </div>
</template>

<script setup>
import { VIcon } from "vuetify/components";
import Tooltip from "./Tooltip.vue";

const props = defineProps({
  modelValue: { type: [String, Number], default: "" },
  min: { type: Number, default: 0 },
  max: { type: Number, default: 65535 },
  step: { type: Number, default: 1 },
  disabled: { type: Boolean, default: false },
  width: { type: Number, default: 116 },
  // A port or an id takes the mono face (docs/design/buttons.md, "Fields").
  mono: { type: Boolean, default: false },
  // The input's name: the row label beside the stepper is not tied to it.
  ariaLabel: { type: String, default: undefined },
});

const emit = defineEmits(["update:modelValue"]);

function clamp(v) {
  return Math.max(props.min, Math.min(props.max, v));
}

function bump(delta) {
  if (props.disabled) return;
  const n = parseInt(props.modelValue, 10) || 0;
  emit("update:modelValue", String(clamp(n + delta)));
}

function onInput(e) {
  // Keep digits only while typing; clamp on blur so partial entry is allowed.
  emit("update:modelValue", e.target.value.replace(/[^0-9]/g, ""));
}

function onBlur(e) {
  const parsed = parseInt(e.target.value, 10);
  if (Number.isNaN(parsed)) {
    emit("update:modelValue", String(props.min));
  } else {
    emit("update:modelValue", String(clamp(parsed)));
  }
}
</script>

<style scoped>
.app-stepper {
  display: inline-flex;
  align-items: center;
  height: var(--control-h);
  overflow: hidden;
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-input-background));
}

/* `overflow: hidden` clips an outline on anything inside, so the box rings
   for its field and the flush buttons take the inset form. */
.app-stepper:has(.app-stepper__input:focus-visible) {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  box-shadow: var(--focus-glow);
}

.app-stepper__btn:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring-inset);
}

.app-stepper__btn {
  width: 30px;
  height: 100%;
  flex-shrink: 0;
  padding: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: rgb(var(--v-theme-on-surface));
  transition: background var(--dur-1) var(--ease-standard);
}

.app-stepper__btn:hover:not(:disabled) {
  background: var(--hover-wash);
}

.app-stepper__btn:disabled {
  color: rgba(var(--v-theme-on-surface), 0.5);
  cursor: default;
}

.app-stepper__input {
  flex: 1;
  min-width: 0;
  height: 100%;
  border: none;
  outline: none;
  text-align: center;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font-family: var(--font-ui);
  font-size: var(--text-sm);
  font-variant-numeric: tabular-nums;
  border-left: 1px solid rgb(var(--v-theme-border));
  border-right: 1px solid rgb(var(--v-theme-border));
}

.app-stepper__input--mono {
  font-family: var(--font-mono);
}

.app-stepper__input:disabled {
  color: rgba(var(--v-theme-on-surface), 0.5);
}
</style>
