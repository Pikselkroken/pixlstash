<template>
  <div>
    <div v-if="isChecking" class="root-loading" />
    <template v-else>
      <PublicGuide v-if="showsGuideOnly" />
      <LoginScreen v-else-if="!isAuthenticated" :tokenError="tokenError" />
      <RouterView v-else />
    </template>
  </div>
</template>

<script setup>
import { computed, defineAsyncComponent, onMounted, ref } from "vue";
import { RouterView, useRoute } from "vue-router";
import {
  activateShareToken,
  checkSession,
  isAuthenticated,
  sessionContext,
} from "./utils/apiClient";
import { getSessionContext } from "./api/session";
import LoginScreen from "./components/views/LoginScreen.vue";
import { markEnd, markStart } from "./utils/perfMarks";

const PublicGuide = defineAsyncComponent(
  () => import("./components/guide/PublicGuide.vue"),
);

const isChecking = ref(true);
const tokenError = ref(null);
const route = useRoute();

/**
 * A Guide page opens without signing in: ComfyUI links to it, often from a
 * browser that is not signed in here. It is text in this app's own bundle,
 * which the server already gives anyone who asks for the sign-in screen, and
 * it reads nothing from the library. App.vue is never mounted for it.
 */
const showsGuideOnly = computed(
  () =>
    !isAuthenticated.value &&
    !tokenError.value &&
    route.name === "guide-concept",
);

onMounted(async () => {
  // This gate blocks App.vue from rendering at all until it resolves, so its
  // cost is pure "blank screen" time - see the boot-breakdown report.
  markStart("pixlstash:auth-check");
  const params = new URLSearchParams(window.location.search);
  const token = params.get("token");
  if (token) {
    activateShareToken(token);
    try {
      sessionContext.value = await getSessionContext();
      isAuthenticated.value = true;
      isChecking.value = false;
      markEnd("pixlstash:auth-check");
      return;
    } catch {
      // Invalid token - show login screen with error
      tokenError.value = "The share link is invalid or has expired.";
      isChecking.value = false;
      markEnd("pixlstash:auth-check");
      return;
    }
  }
  const session = await checkSession();
  if (session?.status === "ok") {
    isAuthenticated.value = true;
  } else if (session?.status === "invalid") {
    isAuthenticated.value = false;
  }
  isChecking.value = false;
  markEnd("pixlstash:auth-check");
});
</script>

<style scoped>
.root-loading {
  height: 100vh;
  background: rgb(var(--v-theme-dark-surface, 18 18 18));
}
</style>
