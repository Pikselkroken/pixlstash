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
import { computed, defineAsyncComponent, onMounted, ref, watch } from "vue";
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
const LINK_ENDED = "The share link is invalid or has expired.";
const UNREACHABLE =
  "The server could not be reached. Reload the page to try again.";

const route = useRoute();

/**
 * A Guide page opens without signing in: ComfyUI links to it, often from a
 * browser that is not signed in here. It is text in this app's own bundle,
 * which the server already gives anyone who asks for the sign-in screen, and
 * it reads nothing from the library. App.vue is never mounted for it. A server
 * that did not answer does not hide the page either; a refused share link does.
 */
const showsGuideOnly = computed(
  () =>
    !isAuthenticated.value &&
    (!tokenError.value || tokenError.value === UNREACHABLE) &&
    route.name === "guide-concept",
);

// A share link can also end while its tab is open. Only a link has a session
// context, and signing out drops it first, so an owner's sign-out says nothing.
watch(isAuthenticated, (signedIn) => {
  tokenError.value = !signedIn && sessionContext.value ? LINK_ENDED : null;
});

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
    } catch (err) {
      // Only these two refuse the link. Any other failure, such as the 503
      // while the library is switched, says nothing about it.
      tokenError.value = [401, 403].includes(err?.response?.status)
        ? LINK_ENDED
        : UNREACHABLE;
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
  } else {
    tokenError.value = UNREACHABLE;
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
