<template>
  <!-- How the tree under the Library / Folders switch is ordered. One button
       for both drawings; the caller passes the orders the one on screen has. -->
  <v-menu v-model="open" location="bottom start" :offset="4">
    <template #activator="{ props: menuProps }">
      <AppBarButton
        v-bind="menuProps"
        icon="sort"
        icon-size="16"
        :open="open"
        :tooltip="`Order: ${current.label.toLowerCase()}`"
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
      <div class="section-label ctx-label" role="presentation">Order</div>
      <button
        v-for="option in options"
        :key="option.id"
        type="button"
        class="ctx-item"
        role="menuitemradio"
        :aria-checked="option.id === modelValue ? 'true' : 'false'"
        @click="pick(option.id)"
      >
        <v-icon v-if="option.id === modelValue" class="ctx-icon" aria-hidden="true"
          >mdi-check</v-icon
        >
        <span v-else class="ctx-icon" aria-hidden="true"></span>
        <span class="ctx-label-text">{{ option.label }}</span>
        <span v-if="option.hint" class="ctx-meta">{{ option.hint }}</span>
      </button>
    </div>
  </v-menu>
</template>

<script setup>
import { computed, ref } from "vue";
import { VIcon, VMenu } from "vuetify/components";
import AppBarButton from "../widgets/AppBarButton.vue";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";

const props = defineProps({
  // [{ id, label, hint? }]
  options: { type: Array, required: true },
  modelValue: { type: String, required: true },
});
const emit = defineEmits(["update:modelValue"]);

const open = ref(false);
const current = computed(() =>
  props.options.find((option) => option.id === props.modelValue),
);

function pick(id) {
  open.value = false;
  emit("update:modelValue", id);
}
</script>

<style scoped>
.order-menu {
  width: 248px;
}
</style>
