<template>
  <!-- Countries picked from a searchable list, each with its flag (#4581).
       Vuetify's autocomplete does the list, the search and the keyboard; this
       adds the flags and the app's tokens. Typing a name or a code finds it. -->
  <div class="cms">
    <FieldLabel v-if="label">{{ label }}</FieldLabel>
    <v-autocomplete
      :model-value="modelValue"
      :items="items"
      :custom-filter="matches"
      :placeholder="modelValue.length ? '' : placeholder"
      :aria-label="label || 'Countries'"
      multiple
      chips
      closable-chips
      clear-on-select
      auto-select-first
      hide-details
      density="compact"
      variant="outlined"
      menu-icon="mdi-chevron-down"
      :menu-props="{ maxHeight: 320 }"
      class="cms-field"
      data-testid="country-multi-select"
      @update:model-value="(codes) => emit('update:modelValue', codes)"
    >
      <template #chip="{ props: chipProps, item }">
        <v-chip v-bind="chipProps" size="small" class="cms-chip">
          <img
            v-if="flagUrl(item.value)"
            :src="flagUrl(item.value)"
            alt=""
            class="cms-flag"
          />
          {{ item.title }}
        </v-chip>
      </template>
      <template #item="{ props: itemProps, item }">
        <v-list-item v-bind="itemProps" class="cms-item">
          <template #prepend>
            <v-icon
              v-if="modelValue.includes(item.value)"
              size="16"
              class="cms-check"
              aria-hidden="true"
              >mdi-check</v-icon
            >
            <span v-else class="cms-check" aria-hidden="true"></span>
            <img
              v-if="flagUrl(item.value)"
              :src="flagUrl(item.value)"
              alt=""
              class="cms-flag"
            />
          </template>
          <template #title>
            <span class="cms-name">{{ item.title }}</span>
            <span class="cms-code">{{ item.value }}</span>
          </template>
        </v-list-item>
      </template>
    </v-autocomplete>
  </div>
</template>

<script setup>
import { VAutocomplete, VChip, VIcon, VListItem } from "vuetify/components";

import { countryItems, flagUrl } from "../../utils/countries.js";
import FieldLabel from "./FieldLabel.vue";

defineProps({
  // Two-letter codes, upper case.
  modelValue: { type: Array, default: () => [] },
  label: { type: String, default: "" },
  placeholder: { type: String, default: "Type a country" },
});

const emit = defineEmits(["update:modelValue"]);

const items = countryItems();

/** A name containing the text, or the code itself. */
function matches(title, query, item) {
  const text = String(query || "").trim().toLowerCase();
  if (!text) return true;
  const code = String(item?.value ?? "").toLowerCase();
  return String(title).toLowerCase().includes(text) || code === text;
}
</script>

<style scoped>
.cms {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.cms-field :deep(.v-field) {
  border-radius: var(--radius-sm);
  font-size: var(--text-sm);
  background: rgb(var(--v-theme-surface));
}

.cms-chip {
  border-radius: var(--radius-sm);
  font-size: var(--text-xs);
}

/* A 4:3 flag at the row's text height, with a hairline so white flags show. */
.cms-flag {
  flex-shrink: 0;
  width: 16px;
  height: 12px;
  margin-right: var(--space-2);
  box-shadow: 0 0 0 1px rgba(var(--v-theme-on-surface), 0.2);
  object-fit: cover;
}

.cms-check {
  width: var(--gutter-glyph);
  margin-right: var(--space-2);
  color: var(--selected-ink);
}

.cms-item {
  min-height: var(--control-h-bar);
  font-size: var(--text-sm);
}

.cms-item :deep(.v-list-item-title) {
  display: flex;
  align-items: baseline;
  font-size: var(--text-sm);
  letter-spacing: normal;
}

.cms-name {
  flex: 1;
}

.cms-code {
  margin-left: var(--space-3);
  font-family: var(--font-mono);
  font-size: var(--text-2xs);
  opacity: var(--opacity-text-secondary);
}
</style>
