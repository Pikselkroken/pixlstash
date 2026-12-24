<template>
  <!-- A concept's Documentation: one feature per task, in the catalogue's
       order, each with its figure from the Demo Data library
       (frontend/e2e/screenshots/guide.spec.js shoots it by running the task's
       own wizard). Figures alternate sides on a wide page and stack on a
       narrow one; a task with no figure is text alone. -->
  <article class="ga" data-testid="guide-docs">
    <nav class="ga-contents" aria-label="In this article">
      <span class="ga-kicker">In this article</span>
      <ol class="ga-contents-list">
        <li v-for="(task, i) in concept.tasks" :key="task.id">
          <button type="button" class="ga-contents-link" @click="jump(task)">
            <span class="ga-contents-num" aria-hidden="true">{{ number(i) }}</span>
            {{ task.name }}
          </button>
        </li>
      </ol>
    </nav>

    <section
      v-for="(task, i) in concept.tasks"
      :id="`guide-docs-${task.id}`"
      :key="task.id"
      class="ga-feature"
      :class="{
        'ga-feature--flip': i % 2 === 1,
        'ga-feature--text': !figure(task),
      }"
      :aria-labelledby="`guide-docs-${task.id}-name`"
    >
      <figure v-if="figure(task)" class="ga-figure">
        <img
          :src="figure(task)"
          :alt="`Screenshot: ${task.name}`"
          loading="lazy"
        />
        <figcaption class="ga-caption">
          <span class="ga-label">Where</span> {{ task.entry }}
        </figcaption>
      </figure>

      <div class="ga-copy">
        <span class="ga-num" aria-hidden="true">{{ number(i) }}</span>
        <h2 :id="`guide-docs-${task.id}-name`" class="ga-name" tabindex="-1">
          {{ task.name }}
          <span v-if="task.unstable" class="ga-badge">Unstable</span>
        </h2>
        <p class="ga-standfirst">{{ task.sentence }}</p>
        <p v-if="!figure(task)" class="ga-where">
          <span class="ga-label">Where</span> {{ task.entry }}
        </p>
        <p v-if="missing(task)" class="ga-first">
          <span class="ga-label">First</span>
          {{ needLabel(missing(task)) }}:
          <button
            type="button"
            class="ga-first-link"
            :data-testid="`guide-docs-first-${task.id}`"
            @click="emit('first', missing(task))"
          >
            {{ firstName(missing(task)) }}
          </button>
        </p>
        <ol class="ga-steps">
          <li v-for="(step, n) in task.steps" :key="n">{{ step.say }}</li>
        </ol>
      </div>
    </section>
  </article>
</template>

<script setup>
import { onMounted, watch } from "vue";
import { NEEDS } from "../../guide/catalogue";
import { firstConceptFor, useGuideStore } from "../../stores/useGuideStore";
import { reducedMotion } from "../../utils/reducedMotion.js";

const props = defineProps({
  concept: { type: Object, required: true },
  /** The task a link asked for (`?task=`): the page opens on it. */
  focusTask: { type: String, default: null },
});
const emit = defineEmits(["first"]);

const guide = useGuideStore();

// tasks/<concept>/<task>.jpg → its URL, keyed "<concept>/<task>".
const FIGURES = Object.fromEntries(
  Object.entries(
    import.meta.glob("../../assets/guide/tasks/*/*.jpg", {
      eager: true,
      import: "default",
    }),
  ).map(([path, url]) => [
    path.split("/").slice(-2).join("/").replace(/\.jpg$/, ""),
    url,
  ]),
);

const figure = (task) => FIGURES[`${props.concept.id}/${task.id}`] ?? null;
const missing = (task) => guide.missing(task);
const needLabel = (key) => NEEDS[key]?.label ?? key;
const firstName = (key) => firstConceptFor(key)?.name ?? needLabel(key);
const number = (i) => String(i + 1).padStart(2, "0");

function jump(task) {
  const heading = document.getElementById(`guide-docs-${task.id}-name`);
  heading?.scrollIntoView?.({
    block: "start",
    behavior: reducedMotion.value ? "auto" : "smooth",
  });
  heading?.focus?.({ preventScroll: true });
}

/** Open on the linked task, its number and figure with it. */
function openOnTask() {
  const task = props.concept.tasks.find((t) => t.id === props.focusTask);
  if (task) document.getElementById(`guide-docs-${task.id}`)?.scrollIntoView?.();
}
onMounted(openOnTask);
watch(() => [props.concept.id, props.focusTask], openOnTask, { flush: "post" });
</script>

<style scoped>
.ga {
  max-width: 1080px;
}

.ga-kicker,
.ga-label {
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  letter-spacing: var(--tracking-label);
  text-transform: uppercase;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* ── Contents: a ruled strip under the bar, like a magazine's "inside". ── */
.ga-contents {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4) 0 var(--space-5);
  border-top: 1px solid rgb(var(--v-theme-divider));
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}

.ga-contents-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: var(--space-2) var(--space-5);
  margin: 0;
  padding: 0;
  list-style: none;
}

.ga-contents-link {
  display: flex;
  align-items: baseline;
  gap: var(--space-3);
  width: 100%;
  padding: var(--space-2) var(--space-2);
  border: 0;
  border-radius: var(--radius-sm);
  background: none;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-sm);
  text-align: left;
  cursor: pointer;
}

.ga-contents-link:hover {
  background: var(--hover-wash);
}

.ga-contents-link:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring-inset);
}

.ga-contents-num {
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* ── Features: figure and copy side by side, alternating; stacked narrow. ── */
.ga-feature {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-5);
  padding: var(--space-8) 0;
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}

.ga-feature:last-child {
  border-bottom: 0;
}

.ga-figure {
  margin: 0;
}

.ga-figure img {
  display: block;
  width: 100%;
  aspect-ratio: 16 / 10;
  object-fit: cover;
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  box-shadow: var(--elevation-2);
  background: rgb(var(--v-theme-surface));
}

.ga-caption {
  margin-top: var(--space-3);
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.ga-caption .ga-label {
  margin-right: var(--space-2);
}

.ga-copy {
  display: flex;
  flex-direction: column;
  min-width: 0;
  max-width: 60ch;
}

.ga-num {
  font-size: var(--text-2xl);
  font-weight: var(--weight-semibold);
  line-height: var(--leading-tight);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.ga-name {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3);
  margin: var(--space-2) 0 var(--space-4);
  font-size: var(--text-xl);
  font-weight: var(--weight-semibold);
  line-height: var(--leading-tight);
}

.ga-name:focus {
  outline: none;
}

/* The contents strip moves focus here: show it when that came from a key. */
.ga-name:focus-visible {
  border-radius: var(--radius-sm);
  box-shadow: var(--focus-ring-inset);
}

.ga-standfirst {
  margin: 0 0 var(--space-5);
  font-size: var(--text-md);
  line-height: var(--leading-body);
}

.ga-where,
.ga-first {
  margin: 0 0 var(--space-4);
  font-size: var(--text-sm);
  line-height: var(--leading-body);
}

.ga-where .ga-label,
.ga-first .ga-label {
  margin-right: var(--space-2);
}

.ga-first-link {
  padding: 0;
  border: 0;
  border-radius: var(--radius-sm);
  background: none;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  text-decoration: underline;
  text-underline-offset: 2px;
  cursor: pointer;
}

.ga-first-link:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring-inset);
}

/* Steps: numbered discs down a hairline, so a page of them reads as a path. */
.ga-steps {
  display: grid;
  gap: var(--space-4);
  margin: 0;
  padding: 0;
  list-style: none;
  counter-reset: ga-step;
}

.ga-steps li {
  position: relative;
  padding-left: calc(var(--control-h-sm) + var(--space-4));
  min-height: var(--control-h-sm);
  font-size: var(--text-base);
  line-height: var(--leading-body);
  counter-increment: ga-step;
}

.ga-steps li::before {
  content: counter(ga-step);
  position: absolute;
  left: 0;
  top: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.08);
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
}

.ga-steps li + li::after {
  content: "";
  position: absolute;
  left: calc(var(--control-h-sm) / 2);
  bottom: calc(100% + var(--space-1));
  height: calc(var(--space-4) - 2 * var(--space-1));
  border-left: 1px solid rgb(var(--v-theme-divider));
}

.ga-badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 var(--space-3);
  border-radius: var(--radius-pill);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  white-space: nowrap;
  color: rgb(var(--v-theme-surface-warning));
  box-shadow: inset 0 0 0 1px rgb(var(--v-theme-surface-warning));
}

/* The page's container is GuideConcept's .gc-scroll. */
@container (min-width: 880px) {
  .ga-feature {
    grid-template-columns: minmax(0, 7fr) minmax(0, 5fr);
    gap: var(--space-7);
    align-items: start;
  }

  .ga-feature--flip .ga-figure {
    order: 2;
  }

  .ga-feature--text {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
