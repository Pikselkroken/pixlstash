<template>
  <!-- The right rail beside an operation's page: what its menu will list,
       and which one it starts on. -->
  <AppInspector
    v-model="tab"
    class="opi"
    label="Inspector"
    :open="sidebarStore.workflowInspectorOpen"
    :tabs="tabs"
  >
    <div class="inspector-section">
      <span class="section-label">The menu</span>
      <p class="opi-quiet">{{ op.where }} lists these.</p>
      <ol v-if="menu.length" class="opi-menu" data-testid="opi-menu">
        <li
          v-for="(card, index) in menu"
          :key="card.id"
          class="opi-row"
          :class="{ 'opi-row--first': index === 0 }"
        >
          <span class="opi-name">{{ card.name }}</span>
          <span class="opi-kind">{{ card.type_label }}</span>
        </li>
      </ol>
      <p v-else class="opi-quiet opi-empty">
        Nothing. Tick a workflow on the page to list it.
      </p>
    </div>

    <div v-if="menu.length" class="inspector-section">
      <span class="section-label">Default</span>
      <AppSelect
        :model-value="defaultValue"
        label="Default workflow"
        hide-label
        :options="defaultOptions"
        @update:model-value="setDefault"
      />
      <p class="opi-quiet">The menu starts on this one.</p>
    </div>
  </AppInspector>
</template>

<script setup>
import { computed, ref } from "vue";

import AppInspector from "../widgets/AppInspector.vue";
import AppSelect from "../widgets/AppSelect.vue";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useWorkflowOperationsStore } from "../../stores/useWorkflowOperationsStore";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { operationById } from "../../utils/workflowOperations";

const sidebarStore = useSidebarStore();
const store = useWorkflowsStore();
const operations = useWorkflowOperationsStore();

const tab = ref("menu");
const tabs = [{ value: "menu", label: "Menu", icon: "mdi-format-list-bulleted" }];

const op = computed(() => operationById(operations.shown));
const menu = computed(() => operations.menu(operations.shown, store.cards));

// "" is no default chosen: the menu starts on its first.
const FIRST = "";
const defaultValue = computed(() => {
  const chosen = operations.choiceOf(operations.shown).default_id;
  return menu.value.some((card) => card.id === chosen) ? chosen : FIRST;
});
const defaultOptions = computed(() => [
  { value: FIRST, label: "The first one" },
  ...[...menu.value]
    .sort((a, b) => (a.name || "").localeCompare(b.name || ""))
    .map((card) => ({ value: card.id, label: card.name })),
]);

function setDefault(value) {
  void operations.save(operations.shown, { default_id: value || null });
}
</script>

<style scoped>
.opi-quiet {
  margin: var(--space-2) 0 0;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.opi-empty {
  margin-top: var(--space-3);
}

/* A drawing of the menu, not a menu: the panel's surface, its rows. */
.opi-menu {
  margin: var(--space-3) 0 0;
  padding: var(--space-2);
  list-style: none;
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-panel));
}

.opi-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: var(--control-h);
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
  font-size: var(--text-xs);
}

/* The one it starts on, marked as the selected row is. */
.opi-row--first {
  background: var(--active-wash);
  box-shadow: inset 2px 0 0 var(--active-bar);
}

.opi-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.opi-kind {
  flex: none;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
</style>
