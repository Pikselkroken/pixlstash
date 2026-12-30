<template>
  <!-- One section of a picture pane (`FoldList`): a head that says the
       section's answer while it is folded (`summary`) and holds its verbs
       while it is open (`actions`), over its body. The body stays mounted, so
       a folded section keeps what is typed in it and the list knows how tall
       it would be. Outside a list it is a plain heading over its body. -->
  <section class="fold-section" :class="{ 'fold-section--listed': host }" :aria-label="label">
    <div ref="headRef" class="fold-section__head">
      <SectionHeader
        :label="label"
        :count="count"
        :collapsed="!open"
        :fixed="!host"
        @update:collapsed="toggle"
      >
        <template v-if="$slots.label" #label><slot name="label" /></template>
        <template v-if="$slots.summary" #summary><slot name="summary" /></template>
        <template v-if="open && $slots.actions" #actions><slot name="actions" /></template>
      </SectionHeader>
    </div>
    <div
      class="fold-section__clip"
      :inert="!open || null"
      :style="clipStyle"
      @focusin="use"
      @pointerdown="use"
    >
      <div
        ref="bodyRef"
        class="fold-section__body"
        :style="host?.hold.value && entry.body ? { minHeight: `${entry.body}px` } : null"
      >
        <slot />
      </div>
    </div>
  </section>
</template>

<script setup>
import {
  computed,
  inject,
  onBeforeUnmount,
  onMounted,
  ref,
  shallowReactive,
  watch,
} from "vue";
import { foldSection, openSection } from "../../composables/useFoldSections";
import { FOLD_HOST } from "./FoldList.vue";
import SectionHeader from "./SectionHeader.vue";

const props = defineProps({
  /** The section's name in the app-wide memory ("tags"). */
  name: { type: String, required: true },
  label: { type: String, required: true },
  count: { type: [Number, String], default: null },
  /** Which untouched sections stay open first when room is short: the highest. */
  rank: { type: Number, default: 0 },
  /** False: folded until it is asked for, room or not. */
  defaultOpen: { type: Boolean, default: true },
});

/**
 * `update:open` as the body comes into view or folds, for whatever reason, and
 * once at the start for a section that starts open.
 */
const emit = defineEmits(["update:open"]);

const host = inject(FOLD_HOST, null);
const headRef = ref(null);
const bodyRef = ref(null);
const entry = shallowReactive({
  name: props.name,
  rank: props.rank,
  defaultOpen: props.defaultOpen,
  head: 0,
  body: 0,
});
host?.register(props.name, entry);

const open = computed(() => !host || host.shown.value.has(props.name));
const limit = computed(() => host?.shown.value.get(props.name) ?? null);
// Folded, it is out of sight and reach but still laid out, so its height is
// known before it opens.
const clipStyle = computed(() => {
  if (!open.value) return { height: "0", overflow: "hidden", visibility: "hidden" };
  if (limit.value == null) return null;
  return { maxHeight: `${limit.value}px`, overflowY: "auto" };
});

function toggle() {
  if (open.value) foldSection(props.name);
  else openSection(props.name);
}

/** Working in a section makes it the one used last, so it is not folded. */
function use() {
  if (host && open.value) openSection(props.name);
}

watch(open, (now) => emit("update:open", now));
if (open.value) emit("update:open", true);

function measure() {
  entry.head = headRef.value?.offsetHeight ?? 0;
  entry.body = bodyRef.value?.offsetHeight ?? 0;
}
// What changed size while held was not measured, and need not change again.
if (host) watch(host.hold, (held) => held || measure(), { flush: "post" });

let observer = null;
onMounted(() => {
  if (!host || typeof ResizeObserver === "undefined") return;
  observer = new ResizeObserver(() => {
    if (!host.hold.value) measure();
  });
  observer.observe(headRef.value);
  observer.observe(bodyRef.value);
});
onBeforeUnmount(() => {
  observer?.disconnect();
  host?.unregister(props.name);
});
</script>

<style scoped>
/* The rule over each head closes what is above it. */
.fold-section--listed .fold-section__head {
  padding: 0 var(--space-3) 0 var(--space-4);
  border-top: 1px solid var(--fold-line, rgb(var(--v-theme-divider)));
}

.fold-section--listed .fold-section__head :deep(.section-head) {
  min-height: var(--toolbar-height);
}

/* A box of its own, so a child's margin counts in the measured height. */
.fold-section__body {
  display: flow-root;
}

.fold-section--listed .fold-section__body {
  padding: 0 var(--space-4) var(--space-4);
}
</style>
