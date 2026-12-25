<template>
  <!-- How the tree under the Library / Folders switch is ordered. One button
       for both drawings; the caller passes the choices the one on screen has. -->
  <v-menu v-model="open" location="bottom start" :offset="4">
    <template #activator="{ props: menuProps }">
      <AppBarButton
        v-bind="menuProps"
        icon="sort"
        icon-size="16"
        :open="open"
        :tooltip="`Order: ${summary}`"
        aria-haspopup="menu"
        data-testid="sidebar-order"
      />
    </template>
    <div
      class="ctx-menu order-menu"
      role="menu"
      aria-label="Order"
      tabindex="-1"
      data-testid="sidebar-order-menu"
      @keydown="onMenuKeydown"
    >
      <template v-for="(group, i) in groups" :key="group.label">
        <div v-if="i" class="ctx-sep" role="separator"></div>
        <div role="group" :aria-label="group.label">
          <div class="section-label ctx-label" role="presentation">
            {{ group.label }}
          </div>
          <button
            v-for="option in group.options"
            :key="option.id"
            type="button"
            class="ctx-item"
            role="menuitemradio"
            :aria-checked="option.id === group.value ? 'true' : 'false'"
            @click="pick(group, option.id)"
          >
            <v-icon
              v-if="option.id === group.value"
              class="ctx-icon"
              aria-hidden="true"
              >mdi-check</v-icon
            >
            <span v-else class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">{{ option.label }}</span>
            <span v-if="option.hint" class="ctx-meta">{{ option.hint }}</span>
          </button>
        </div>
      </template>
    </div>
  </v-menu>
</template>

<script setup>
import { computed, ref } from "vue";
import { VIcon, VMenu } from "vuetify/components";
import AppBarButton from "../widgets/AppBarButton.vue";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";

const props = defineProps({
  // [{ label, options: [{ id, label, hint? }], value, pick(id) }]
  groups: { type: Array, required: true },
});

const open = ref(false);
const summary = computed(() =>
  props.groups
    .map(({ options, value }) => options.find((o) => o.id === value).label)
    .join(", ")
    .toLowerCase(),
);

function pick(group, id) {
  open.value = false;
  group.pick(id);
}
</script>

<style scoped>
.order-menu {
  width: 248px;
}
</style>
