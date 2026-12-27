<template>
  <!-- The set band of the Skin detail section (design D v2): the shape of the
       Media sidebar's project slot. Its dropdown lists the person's sets, with
       the same menu rows (check, colour dot, count, separator, New / Edit).
       Right-clicking a set gives its own menu. -->
  <div
    class="skin-band"
    :class="{ 'skin-band--set': current }"
    :style="current ? { '--set-colour': setColour(current.colour) } : null"
  >
    <v-menu v-model="open" location="bottom start" :offset="4">
      <template #activator="{ props: menuProps }">
        <button
          v-bind="withRef(menuProps, (el) => (trigger = el))"
          type="button"
          class="skin-band__trigger"
          :aria-label="
            current
              ? `Skin detail set: ${current.name}, ${current.layers.length} layers. Choose a set`
              : 'Skin detail: no set. Choose a set'
          "
          aria-haspopup="menu"
          data-testid="skin-detail-band"
          @contextmenu.prevent="onTriggerContext"
        >
          <span class="skin-band__tile" aria-hidden="true">
            <v-icon size="12">mdi-layers-outline</v-icon>
          </span>
          <span class="skin-band__name">{{ current ? current.name : "No set" }}</span>
          <v-icon size="16" class="skin-band__chevron" aria-hidden="true"
            >mdi-unfold-more-horizontal</v-icon
          >
        </button>
      </template>
      <div
        class="ctx-menu skin-band__menu"
        role="menu"
        aria-label="Skin detail sets"
        tabindex="-1"
        data-testid="skin-detail-band-menu"
        @keydown="onMenuKeydown"
      >
        <span class="section-label skin-band__menu-label" role="none"
          >Skin detail set</span
        >
        <button
          v-for="set in sets"
          :key="set.id"
          type="button"
          class="ctx-item"
          role="menuitemradio"
          :aria-checked="current?.id === set.id ? 'true' : 'false'"
          @click="pick(set)"
          @contextmenu.prevent="!choiceOnly && openSetMenu(set, $event)"
        >
          <v-icon v-if="current?.id === set.id" class="ctx-icon" aria-hidden="true"
            >mdi-check</v-icon
          >
          <span v-else class="ctx-icon" aria-hidden="true"></span>
          <span
            class="skin-band__dot"
            :style="{ background: setColour(set.colour) }"
            aria-hidden="true"
          ></span>
          <span class="ctx-label-text">{{ set.name }}</span>
          <span class="ctx-meta">{{ layerCountText(set) }}</span>
        </button>
        <template v-if="!choiceOnly">
        <div class="ctx-sep" role="separator"></div>
        <button type="button" class="ctx-item" role="menuitem" @click="act('new')">
          <span class="ctx-icon" aria-hidden="true"></span>
          <span class="ctx-label-text">New set…</span>
        </button>
        <template v-if="current">
          <button
            type="button"
            class="ctx-item"
            role="menuitem"
            @click="act('duplicate', current)"
          >
            <span class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">Duplicate “{{ current.name }}”…</span>
          </button>
          <button type="button" class="ctx-item" role="menuitem" @click="act('edit', current)">
            <span class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">Edit “{{ current.name }}”…</span>
          </button>
        </template>
        </template>
      </div>
    </v-menu>

    <!-- Right-click on a set: its own menu, Delete last and in the danger
         colour, as for projects. Anchored to the pointer. -->
    <v-menu
      v-if="!choiceOnly"
      v-model="setMenuOpen"
      :target="setMenuTarget"
      location="bottom start"
    >
      <div
        v-if="setMenuSet"
        class="ctx-menu skin-band__menu"
        role="menu"
        :aria-label="`Set ${setMenuSet.name}`"
        tabindex="-1"
        data-testid="skin-detail-set-menu"
        @keydown="onMenuKeydown"
      >
        <button type="button" class="ctx-item" role="menuitem" @click="act('edit', setMenuSet)">
          <span class="ctx-icon" aria-hidden="true"></span>
          <span class="ctx-label-text">Edit…</span>
        </button>
        <button type="button" class="ctx-item" role="menuitem" @click="act('duplicate', setMenuSet)">
          <span class="ctx-icon" aria-hidden="true"></span>
          <span class="ctx-label-text">Duplicate…</span>
        </button>
        <div class="ctx-sep" role="separator"></div>
        <button
          type="button"
          class="ctx-item ctx-item--danger"
          role="menuitem"
          @click="act('delete', setMenuSet)"
        >
          <span class="ctx-icon" aria-hidden="true"></span>
          <span class="ctx-label-text">Delete…</span>
        </button>
      </div>
    </v-menu>
  </div>
</template>

<script setup>
import { computed, ref } from "vue";
import { VIcon, VMenu } from "vuetify/components";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import { withRef } from "../../utils/withRef.js";
import { setColour } from "../../utils/skinDetail.js";

/**
 * The set band and its menus. It shows the chosen set and reports the user's
 * choice; it never changes the data itself.
 * @emits choose(set) - a set was picked for the preview.
 * @emits act(verb, set|null) - "new", "duplicate", "edit" or "delete".
 */
const props = defineProps({
  sets: { type: Array, default: () => [] },
  currentId: { type: Number, default: null },
  // The Finish step's band only picks: no New, Duplicate, Edit or Delete.
  choiceOnly: { type: Boolean, default: false },
});
const emit = defineEmits(["choose", "act"]);

const trigger = ref(null);
const open = ref(false);
const setMenuOpen = ref(false);
const setMenuSet = ref(null);
const setMenuTarget = ref(null);

const current = computed(
  () => props.sets.find((s) => s.id === props.currentId) ?? null,
);

function layerCountText(set) {
  const n = set.layers?.length ?? 0;
  return `${n} ${n === 1 ? "layer" : "layers"}`;
}

function pick(set) {
  open.value = false;
  emit("choose", set);
}

function act(verb, set = null) {
  open.value = false;
  setMenuOpen.value = false;
  emit("act", verb, set);
}

function openSetMenu(set, event) {
  open.value = false;
  setMenuSet.value = set;
  setMenuTarget.value = [event.clientX, event.clientY];
  setMenuOpen.value = true;
}

function onTriggerContext(event) {
  if (current.value && !props.choiceOnly) openSetMenu(current.value, event);
}

/** Focus goes back here when a dialog a set action opened closes. */
function focusTrigger() {
  trigger.value?.focus?.();
}

defineExpose({ focusTrigger });
</script>

<style scoped>
/* The band is the project slot's shape (SidebarScopeSlot, 32 px). The set's
   colour is worn quieter: the band's wash is --set-band-wash, the tile is
   --set-tile-strength of the colour. */
.skin-band {
  flex-shrink: 0;
  height: var(--control-h-bar);
  box-sizing: border-box;
  border-block: 1px solid rgb(var(--v-theme-border));
  overflow: hidden;
}

.skin-band--set {
  background: color-mix(in srgb, var(--set-colour) var(--set-band-wash), transparent);
  border-color: transparent;
}

.skin-band__trigger {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  height: 100%;
  padding: 0 var(--space-3);
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.skin-band__trigger:hover,
.skin-band__trigger[aria-expanded="true"] {
  background-image: linear-gradient(var(--hover-wash), var(--hover-wash));
}

.skin-band__trigger:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}

.skin-band__tile {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 20px;
  height: 20px;
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-on-surface), 0.12);
  color: rgb(var(--v-theme-on-surface));
}

.skin-band--set .skin-band__tile {
  background: color-mix(in srgb, var(--set-colour) var(--set-tile-strength), transparent);
}

.skin-band__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-base);
  font-weight: var(--weight-semibold);
  line-height: 1.2;
}

.skin-band__chevron {
  flex-shrink: 0;
  opacity: var(--opacity-text-secondary);
}

.skin-band__menu {
  width: 240px;
}

.skin-band__menu-label {
  display: block;
  padding: var(--space-2) var(--space-3) var(--space-1);
}

.skin-band__dot {
  flex-shrink: 0;
  width: var(--badge-size-dot);
  height: var(--badge-size-dot);
  margin-right: var(--space-3);
  border-radius: var(--radius-pill);
}

/* High Contrast replaced the dot's fill with Canvas. It is the set's colour,
   so it keeps it. */
@media (forced-colors: active) {
  .skin-band__dot {
    forced-color-adjust: none;
  }
}
</style>
