<template>
  <!-- The tasks pill (#2158): how much is running, and the task list as a
       popover under it. A popover and not a fourth workspace: the list is
       glanced at from wherever you are, not gone to. The one host of
       TasksPanel; no right rail has a Tasks tab. -->
  <v-menu
    v-model="open"
    location="bottom end"
    :offset="6"
    :close-on-content-click="false"
  >
    <template #activator="{ props: menuProps }">
      <AppBarButton
        v-bind="menuProps"
        :class="[
          'ttp-pill',
          {
            'ttp-pill--busy': tasksStore.hasActiveTasks,
            [`ttp-pill--pulse-${pulse}`]: pulse,
          },
        ]"
        :tooltip="compact ? 'Tasks' : ''"
        chevron
        :open="open"
        :aria-label="label"
        aria-haspopup="dialog"
        data-testid="titlebar-tasks"
        @animationend="onPulseEnd"
      >
        <!-- The glyph is a load graph: how many tasks ran over the last
             minute or so, as a system monitor draws CPU load. -->
        <svg
          class="ttp-graph"
          :viewBox="`0 0 ${GRAPH_W} ${GRAPH_H}`"
          :width="GRAPH_W"
          :height="GRAPH_H"
          aria-hidden="true"
          data-testid="titlebar-tasks-graph"
        >
          <path class="ttp-graph-area" :d="graph.area" />
          <path class="ttp-graph-line" :d="graph.line" />
        </svg>
        {{ text }}
      </AppBarButton>
    </template>
    <div
      class="tbm ttp-panel"
      role="dialog"
      aria-label="Tasks"
      tabindex="-1"
      data-testid="titlebar-tasks-panel"
    >
      <span class="tbm-caret tbm-caret--end"></span>
      <div class="tbm-header">
        <span class="ttp-title">Tasks</span>
        <AppBarButton
          class="ttp-close"
          icon="close"
          tooltip="Close the task list"
          @click="open = false"
        />
      </div>
      <div class="ttp-body">
        <TasksPanel />
      </div>
    </div>
  </v-menu>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { VMenu } from "vuetify/components";
import { useSidebarStore } from "../stores/useSidebarStore";
import { useTasksStore } from "../stores/useTasksStore";
import TasksPanel from "./panels/TasksPanel.vue";
import AppBarButton from "./widgets/AppBarButton.vue";

// A narrow window folds the pill to its glyph and the bare count (TitleBar).
const props = defineProps({ compact: { type: Boolean, default: false } });

const tasksStore = useTasksStore();
const sidebarStore = useSidebarStore();
const open = ref(false);
// A notice's *Show* while a picture is open: the lightbox hands it here.
watch(
  () => sidebarStore.tasksPillRequest,
  () => {
    open.value = true;
  },
);

// The glyph's one-shot landing pulse, replayed each time the count changes:
// a task started or finished. Two identical keyframes, swapped on each change,
// so a change that lands mid-pulse starts it again (as TbGlobalActions' nudge).
const pulse = ref("");
watch(
  () => tasksStore.activeCount,
  () => {
    pulse.value = pulse.value === "a" ? "b" : "a";
  },
);

// Scoped keyframe names carry a hash suffix, so match the prefix. Other
// animations inside the button (a tooltip) bubble here too.
function onPulseEnd(event) {
  if (event.animationName?.startsWith("ttp-glyph-land")) pulse.value = "";
}

// The load graph: a sample every 2 s (the store's poll while work runs), the
// newest point always the live count so a change shows at once. 20px wide, so
// the narrow fold's pill grows by 2px over the 18px glyph it replaced.
const GRAPH_W = 20;
const GRAPH_H = 16;
const SAMPLES = 30;
const SAMPLE_MS = 2000;
// One task should not fill the graph: below this the scale stays put.
const MIN_CEILING = 4;
const history = ref(Array(SAMPLES - 1).fill(0));
const sampler = setInterval(() => {
  const n = tasksStore.activeCount;
  // Idle with a flat history: nothing would move, so do not re-render.
  if (!n && history.value.every((v) => !v)) return;
  history.value = [...history.value.slice(1), n];
}, SAMPLE_MS);
onBeforeUnmount(() => clearInterval(sampler));

const graph = computed(() => {
  const points = [...history.value, tasksStore.activeCount];
  const ceiling = Math.max(MIN_CEILING, ...points);
  const step = GRAPH_W / (points.length - 1);
  // A 1-unit inset keeps the stroke inside the box at both ends of the scale.
  const line = points
    .map((n, i) => {
      const y = GRAPH_H - 1 - (n / ceiling) * (GRAPH_H - 2);
      return `${i ? "L" : "M"}${+(i * step).toFixed(2)} ${+y.toFixed(2)}`;
    })
    .join(" ");
  return { line, area: `${line} L${GRAPH_W} ${GRAPH_H} L0 ${GRAPH_H} Z` };
});

const text = computed(() => {
  const n = tasksStore.activeCount;
  if (props.compact) return n ? String(n) : "";
  if (!n) return "Tasks";
  return `${n} task${n === 1 ? "" : "s"}`;
});

const label = computed(() => {
  const n = tasksStore.activeCount;
  if (!n) return "No active tasks. Open the task list";
  return `${n} active task${n === 1 ? "" : "s"}. Open the task list`;
});
</script>

<style scoped>
.ttp-graph {
  display: block;
  flex: none;
}

.ttp-graph-line {
  fill: none;
  stroke: currentColor;
  stroke-width: 1.25;
  stroke-linejoin: round;
}

/* A filled sparkline, as the task rows draw theirs (TasksPanel), but in the
   pill's own colour so it turns amber with it. */
.ttp-graph-area {
  fill: currentColor;
  fill-opacity: 0.18;
}

/* Running work turns the glyph amber, the attention colour (visual-language
   §12). It stays still while tasks run, which can be hours; it pulses once
   when the count changes, the landing pulse (§10, gridNewPulse). */
.ttp-pill--busy .ttp-graph {
  color: rgb(var(--v-theme-accent));
}

.ttp-pill--pulse-a .ttp-graph {
  animation: ttp-glyph-land-a 2.2s ease-out;
}

.ttp-pill--pulse-b .ttp-graph {
  animation: ttp-glyph-land-b 2.2s ease-out;
}

@keyframes ttp-glyph-land-a {
  0% {
    transform: scale(1);
    color: rgb(var(--v-theme-accent));
    filter: drop-shadow(0 0 0 rgba(var(--v-theme-accent), 0));
  }
  35% {
    transform: scale(1.2);
    filter: drop-shadow(0 0 4px rgba(var(--v-theme-accent), 0.8));
  }
  100% {
    transform: scale(1);
    filter: drop-shadow(0 0 0 rgba(var(--v-theme-accent), 0));
  }
}

@keyframes ttp-glyph-land-b {
  0% {
    transform: scale(1);
    color: rgb(var(--v-theme-accent));
    filter: drop-shadow(0 0 0 rgba(var(--v-theme-accent), 0));
  }
  35% {
    transform: scale(1.2);
    filter: drop-shadow(0 0 4px rgba(var(--v-theme-accent), 0.8));
  }
  100% {
    transform: scale(1);
    filter: drop-shadow(0 0 0 rgba(var(--v-theme-accent), 0));
  }
}

/* Reduced motion: the global reset in design-tokens.css cuts the pulse to an
   instant, so the glyph simply turns amber, and animationend still clears it. */

.ttp-panel {
  display: flex;
  flex-direction: column;
  width: 380px;
  max-height: calc(100vh - var(--titlebar-h) - var(--space-7));
}

.ttp-title {
  flex: 1;
  font-size: var(--text-md);
  font-weight: var(--weight-semibold);
}

/* TasksPanel has no box of its own (`display: contents`), so its rows are
   this column's children and take its gap, as they take an inspector body's. */
.ttp-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  min-height: 0;
  padding: var(--space-4) var(--space-5) var(--space-5);
  overflow-y: auto;
}
</style>
