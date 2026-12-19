<template>
  <!-- One Guide concept for somebody not signed in: its Documentation, and a
       way in. ComfyUI's guide panel links here. Nothing is read from the
       server, so no task is greyed for what a library lacks. -->
  <div v-if="concept" class="pg" data-testid="public-guide">
    <header class="pg-bar">
      <img src="/Logo.png" alt="" class="pg-logo" />
      <WordmarkLogo class="pg-wordmark" />
      <span class="pg-spacer"></span>
      <AppButton size="sm" variant="outline" @click="router.push('/')"
        >Open PixlStash</AppButton
      >
    </header>
    <main class="pg-scroll">
      <h1 class="pg-name">{{ concept.name }}</h1>
      <p class="pg-summary">{{ concept.summary }}</p>
      <GuideArticle :concept="concept" :focus-task="focusTask" />
    </main>
  </div>
</template>

<script setup>
import { computed, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { CONCEPTS } from "../../guide/catalogue";
import AppButton from "../widgets/AppButton.vue";
import WordmarkLogo from "../WordmarkLogo.vue";
import GuideArticle from "./GuideArticle.vue";

const route = useRoute();
const router = useRouter();

const concept = computed(
  () =>
    CONCEPTS.find((c) => c.id === route.params.concept && c.tasks.length) ??
    null,
);
const focusTask = computed(() =>
  typeof route.query.task === "string" ? route.query.task : null,
);

// An address that names no concept is the app's own to answer.
watch(
  concept,
  (found) => {
    if (!found && route.name === "guide-concept") router.replace("/");
  },
  { immediate: true },
);
</script>

<style scoped>
.pg {
  display: flex;
  flex-direction: column;
  height: 100vh;
  background: rgb(var(--v-theme-background));
  color: rgb(var(--v-theme-on-background));
}

.pg-bar {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  height: var(--toolbar-height);
  padding: 0 var(--space-3) 0 var(--space-4);
  background: rgb(var(--v-theme-toolbar));
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}

.pg-logo {
  width: var(--gutter-glyph);
}

.pg-wordmark {
  font-size: var(--text-lg);
  --wordmark-accent: rgb(var(--v-theme-accent));
}

.pg-spacer {
  flex: 1;
}

/* GuideArticle sets its columns by this container, as by GuideConcept's. */
.pg-scroll {
  container-type: inline-size;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: var(--space-6) var(--space-6) var(--space-8);
}

.pg-name {
  margin: 0 0 var(--space-3);
  font-size: var(--text-xl);
  font-weight: var(--weight-semibold);
  line-height: var(--leading-tight);
}

.pg-summary {
  margin: 0 0 var(--space-5);
  font-size: var(--text-md);
  line-height: var(--leading-body);
}
</style>
