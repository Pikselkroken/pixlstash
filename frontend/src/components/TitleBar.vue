<script setup>
// The app's title bar, in the browser and in the Electron desktop shell alike
// (#2158): logo, the library picker, the workspace switch centred, then the
// tasks pill, Settings and, on the desktop, the window controls. It is the
// same strip in every workspace, so switching Media | Workflows | Models
// changes which segment is lit and nothing else - no control here may size
// itself from the route.
//
// The desktop shell is frameless, so here the strip is also the window's drag
// region and draws min/maximize/close on non-mac platforms (macOS keeps its
// native traffic lights). All desktop calls go through
// `window.pixlstashDesktop?.…`, so they no-op in a browser.
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { useVersionCheck } from "../composables/useVersionCheck";
import {
  GUIDE_ROUTES,
  MODEL_SHELF_ROUTES,
  STUDIO_ROUTES,
  WORKFLOW_ROUTES,
} from "../router/routeNames";
import { useModelShelfStore } from "../stores/useModelShelfStore";
import { useProjectStore } from "../stores/useProjectStore";
import { NOT_IN_PROJECT_QUERY } from "../stores/useViewStore";
import { useTasksStore } from "../stores/useTasksStore";
import { useUserPrefsStore } from "../stores/useUserPrefsStore";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";
import { isReadOnly } from "../utils/apiClient";
import TitleBarCredits from "./TitleBarCredits.vue";
import TitleBarLibraryPicker from "./TitleBarLibraryPicker.vue";
import TitleBarTasks from "./TitleBarTasks.vue";
import ProgressOverlay from "./widgets/ProgressOverlay.vue";
import WordmarkLogo from "./WordmarkLogo.vue";
import AppBarButton from "./widgets/AppBarButton.vue";
import Tooltip from "./widgets/Tooltip.vue";

const props = defineProps({
  installType: { type: String, default: "pip" },
  checkForUpdates: { type: Boolean, default: null },
  // Empty for a share/read-only session, which gets neither the name nor the
  // picker: the registry is owner-only.
  activeLibraryName: { type: String, default: "" },
  // A Lightbox is open in this window: Detach Lightbox is offered (#3331).
  lightboxOpen: { type: Boolean, default: false },
});

const emit = defineEmits(["open-settings", "detach-lightbox", "attach-lightbox"]);

// The detached Lightbox window (#3331) has the slim bar: logo, "Lightbox ·
// library", Attach, the window controls. Workspaces, Tasks, the Guide and
// Settings belong to the main window. Fixed for the window's life.
const lightboxWindow = useLightboxWindowStore();
const slim = lightboxWindow.isLightboxWindow;

// The display-2 pill's glyph flashes each time this window changes what the
// Lightbox window shows, so the change is seen from here. The landing pulse
// of the Tasks pill (TitleBarTasks): two identical keyframes, swapped on each
// change, so a change mid-pulse starts it again.
const display2Pulse = ref("");
watch(
  () => lightboxWindow.showCount,
  () => {
    display2Pulse.value = display2Pulse.value === "a" ? "b" : "a";
  },
);

// Scoped keyframe names carry a hash suffix, so match the prefix. Other
// animations inside the button (a tooltip) bubble here too.
function onDisplay2PulseEnd(event) {
  if (event.animationName?.startsWith("titlebar-display2-land")) {
    display2Pulse.value = "";
  }
}

const desktop = typeof window !== "undefined" ? window.pixlstashDesktop : null;
const isMac = /mac/i.test(
  (typeof navigator !== "undefined" &&
    (navigator.platform || navigator.userAgent)) ||
    "",
);

// A narrow window: Tasks, the Guide and the Lightbox's buttons fold to their
// glyphs, so the window controls stay on screen. Measured on the e2e fixture,
// the labelled end group with a Lightbox open is 526px and folded 346px, the
// switch 398px, and the start column needs ~200px without the wordmark. At
// Electron's minimum width (MAIN_WINDOW_MIN in electron/src/main.ts, 1024) the
// start column gets 280px; change the two together. The wordmark yields at NARROW_WORDMARK_PX.
const NARROW_QUERY = "(max-width: 1280px)";
const narrowMql =
  typeof window !== "undefined" ? (window.matchMedia?.(NARROW_QUERY) ?? null) : null;
const narrow = ref(Boolean(narrowMql?.matches));
function onNarrowChange(event) {
  narrow.value = event.matches;
}
narrowMql?.addEventListener?.("change", onNarrowChange);
onBeforeUnmount(() => narrowMql?.removeEventListener?.("change", onNarrowChange));

const route = useRoute();
const modelShelfStore = useModelShelfStore();
const projectStore = useProjectStore();
const tasksStore = useTasksStore();
const userPrefsStore = useUserPrefsStore();

// Every route outside the workflow library and the model shelf is Media: the
// grid, a set, a person, the Scrapheap, Duplicates, Insights, Moves.
const currentWorkspace = computed(() =>
  WORKFLOW_ROUTES.includes(route.name)
    ? "workflows"
    : MODEL_SHELF_ROUTES.includes(route.name)
      ? "models"
      : STUDIO_ROUTES.includes(route.name)
        ? "studio"
        : // The Guide is not a workspace: with it open, no segment is lit.
          GUIDE_ROUTES.includes(route.name)
          ? "guide"
          : "media",
);

// The project is one choice across Media and the Studio (#2819): the project
// store holds it, Media's route says it and the Studio's `?project=` does.
// "any", "none" or a project id.
const projectScope = computed(() =>
  projectStore.projectViewMode !== "project"
    ? "any"
    : (projectStore.selectedProjectId ?? "none"),
);

/** The project a remembered Media place is in, read off its route. */
function mediaScopeOf(place) {
  const match = /^\/project\/(\d+)/.exec(place?.path || "");
  if (match) return Number(match[1]);
  return place?.query?.project === NOT_IN_PROJECT_QUERY ? "none" : "any";
}

/** Media's front page for a scope, as its own selector would land. */
function mediaFrontPage(scope) {
  // A share session's credential rides in `?token=` (see `at` below).
  const token = route.query.token;
  const query =
    scope === "none" ? { project: NOT_IN_PROJECT_QUERY } : {};
  if (token) query.token = token;
  return { path: scope === "any" || scope === "none" ? "/" : `/project/${scope}`, query };
}

// Where Media and Models were left, so switching back lands on the sidebar
// row you were on (Favourites in a project, a set, Duplicates, the shelf's
// Runs) rather than on the workspace's front page. Overlays over the grid -
// the lightbox with its one-close `?from=`, and a tag review - are not where
// you were. Models keeps its row, the training run open on it (`?run=`,
// `?folder-run=`) and the share `?token=`, but not `?model=`, a one-shot jump
// that would re-select that model on return. Workflows needs nothing, its
// places live in its store.
const OVERLAY_QUERY = [
  "overlay",
  "from",
  "review",
  "review_project",
  "review_set",
  "review_character",
];
const MODELS_KEPT_QUERY = ["run", "folder-run", "token"];
const leftAt = ref({});
watch(
  () => route.fullPath,
  () => {
    if (currentWorkspace.value === "media") {
      const query = { ...route.query };
      for (const key of OVERLAY_QUERY) delete query[key];
      leftAt.value.media = { path: route.path, query };
    } else if (currentWorkspace.value === "studio") {
      // The section and the item open in it; the project goes with the store.
      const query = { ...route.query };
      delete query.project;
      leftAt.value.studio = { path: route.path, query };
    } else if (currentWorkspace.value === "models") {
      const query = {};
      for (const key of MODELS_KEPT_QUERY) {
        if (key in route.query) query[key] = route.query[key];
      }
      leftAt.value.models = { path: route.path, query };
    }
  },
  { immediate: true },
);

// The front-page paths are the ones these places already had, so a bookmark
// still lands. A share session's credential lives in `?token=` and only boot
// reads it, so a link without it would open a session that 401s on reload or
// in a new tab; a remembered Media route carries its own.
const workspaces = computed(() => {
  const token = route.query.token;
  const at = (path) => (token ? { path, query: { token } } : path);
  const current = currentWorkspace.value;
  // Back to Media in the project the Studio was left in: the remembered place
  // when it is in that project, else that project's front page.
  const media = leftAt.value.media;
  const scope = projectScope.value;
  const mediaTo =
    media && mediaScopeOf(media) === scope
      ? media
      : media || scope !== "any"
        ? mediaFrontPage(scope)
        : at("/");
  const studioQuery = { ...(leftAt.value.studio?.query ?? {}) };
  delete studioQuery.project;
  if (scope !== "any") studioQuery.project = String(scope);
  if (token) studioQuery.token = token;
  return [
    { id: "media", label: "Media", to: mediaTo },
    {
      id: "studio",
      label: "Studio",
      to: { path: "/studio", query: studioQuery },
      // Owner-only, like Workflows: scenes are not part of a shared view.
      locked: isReadOnly.value
        ? "The Studio is only available in your own library"
        : "",
    },
    {
      id: "workflows",
      label: "Workflows",
      to: at("/workflows"),
      // Every /workflows route is owner-only. Shown and inert rather than
      // hidden, as the sidebar row was: the demo site is a READ session, and
      // hiding a workspace there advertises a smaller product (#1014).
      locked: isReadOnly.value
        ? "The workflow library is only available in your own library"
        : "",
    },
    {
      id: "models",
      label: "Models",
      to: leftAt.value.models ?? at("/models"),
      locked: isReadOnly.value
        ? "The model shelf is only available in your own library"
        : "",
      // Models arrived from the Downloads folder while the shelf was not
      // open. The sidebar clears it when the shelf opens.
      news: modelShelfStore.unseenArrivals && !isReadOnly.value,
    },
  ].map((workspace) => ({ ...workspace, current: workspace.id === current }));
});

/** The current segment stays put: it names where you are, it is not a reset. */
function follow(workspace, navigate, event) {
  if (workspace.current) {
    event.preventDefault();
    return;
  }
  navigate(event);
}

// The title bar owns the update check in both shells, so it runs once.
const {
  latestVersion,
  latestVersionUrl,
  latestSecurityLevel,
  updateAvailable,
  updateDismissed,
  isHighSecurity,
  securityUpdateTitle,
  dismissUpdateAlert,
} = useVersionCheck(
  () => props.installType,
  () => props.checkForUpdates,
  true,
);

const securityUpdateClass = computed(() => {
  if (!latestSecurityLevel.value) return "titlebar-update-link";
  return isHighSecurity.value
    ? "titlebar-update-link titlebar-update-security titlebar-update-security--high"
    : "titlebar-update-link titlebar-update-security";
});

const telemetryIndicatorTitle = computed(() => {
  const active = [];
  if (userPrefsStore.checkForUpdates) active.push("update checks");
  if (userPrefsStore.telemetrySendInstallId)
    active.push("an anonymous install ID");
  if (userPrefsStore.telemetrySendFeatureUsage) active.push("feature usage");
  if (userPrefsStore.telemetrySendErrorReports) active.push("error reports");
  if (userPrefsStore.telemetrySendHardwareProfile)
    active.push("a hardware profile");
  if (!active.length) return "Telemetry is off";
  if (active.length === 1) return `Sending ${active[0]}`;
  const last = active.pop();
  return `Sending ${active.join(", ")} and ${last}`;
});

const minimize = () => desktop?.windowMinimize?.();
const toggleMaximize = () => desktop?.windowToggleMaximize?.();
const close = () => desktop?.windowClose?.();

// The middle control offers what a click does: Restore while the window is
// maximized, Maximize otherwise. Electron reports each change.
const maximized = ref(false);
Promise.resolve(desktop?.windowIsMaximized?.())
  .then((value) => {
    maximized.value = Boolean(value);
  })
  .catch((err) => console.warn("Could not read whether the window is maximized", err));
const stopMaximizedEvents = desktop?.onWindowMaximized?.((value) => {
  maximized.value = Boolean(value);
});
onBeforeUnmount(() => stopMaximizedEvents?.());
</script>

<template>
  <header
    class="titlebar"
    :class="{ 'titlebar--desktop': desktop, 'titlebar--mac': desktop && isMac }"
  >
    <div class="titlebar-start">
      <a
        href="https://pikselkroken.github.io/pixlstash/"
        target="_blank"
        rel="noopener noreferrer"
        class="titlebar-logo-link"
      >
        <img src="/Logo.png" alt="PixlStash logo" class="titlebar-logo" />
      </a>
      <WordmarkLogo class="titlebar-name" />
      <button
        v-if="userPrefsStore.telemetryActive && !slim"
        type="button"
        class="titlebar-telemetry-dot"
        :aria-label="`${telemetryIndicatorTitle}. Open privacy settings.`"
        @click="emit('open-settings', 'privacy')"
      >
        <Tooltip
          :text="telemetryIndicatorTitle"
          activator="parent"
          :describe="false"
        />
      </button>
      <template v-if="slim">
        <span class="titlebar-divider" aria-hidden="true"></span>
        <span class="titlebar-window-title">{{
          activeLibraryName ? `Lightbox · ${activeLibraryName}` : "Lightbox"
        }}</span>
      </template>
      <template v-else-if="activeLibraryName">
        <span
          class="titlebar-divider titlebar-divider--library"
          aria-hidden="true"
        ></span>
        <TitleBarLibraryPicker
          :active-library-name="activeLibraryName"
          @open-settings="(tab) => emit('open-settings', tab)"
        />
      </template>
      <TitleBarCredits v-if="!isReadOnly && !slim" :compact="narrow" />
    </div>

    <span v-if="slim" aria-hidden="true"></span>
    <nav v-else class="titlebar-workspaces" aria-label="Workspace">
      <template v-for="workspace in workspaces" :key="workspace.id">
        <!-- Locked: a button, so `aria-disabled` reaches the accessibility
             tree as a disabled state and the segment stays tabbable for its
             explanation. A link has no disabled state to carry it. -->
        <button
          v-if="workspace.locked"
          type="button"
          class="titlebar-ws titlebar-ws--locked"
          aria-disabled="true"
        >
          <Tooltip :text="workspace.locked" activator="parent" />
          {{ workspace.label }}
        </button>
        <RouterLink
          v-else
          v-slot="{ href, navigate }"
          :to="workspace.to"
          custom
        >
          <a
            :href="href"
            class="titlebar-ws"
            :class="{ 'titlebar-ws--current': workspace.current }"
            :aria-current="workspace.current ? 'page' : undefined"
            :data-workspace="workspace.id"
            @click="follow(workspace, navigate, $event)"
          >
            {{ workspace.label }}
            <span
              v-if="workspace.news"
              class="titlebar-ws-news"
              aria-hidden="true"
            ></span>
            <span v-if="workspace.news" class="visually-hidden"
              >, new models arrived</span
            >
          </a>
        </RouterLink>
      </template>
    </nav>

    <div class="titlebar-end">
      <div class="titlebar-drag" @dblclick="toggleMaximize"></div>
      <!-- Detach and Attach (#3331): the first item of this group, in both
           windows. Detach only while a Lightbox is open here; while it is
           out, the pill says where it is and offers Attach beside it. -->
      <AppBarButton
        v-if="slim"
        icon="dock-window"
        tooltip="Put the Lightbox back in the main window"
        data-testid="titlebar-attach"
        @click="emit('attach-lightbox')"
        >Attach to main window</AppBarButton
      >
      <div
        v-else-if="lightboxWindow.detached"
        class="bar-split-button bar-split-button--open"
        data-testid="titlebar-detached"
      >
        <AppBarButton
          :class="[
            'bar-split-toggle',
            {
              [`titlebar-display2--pulse-${display2Pulse}`]: display2Pulse,
            },
          ]"
          icon="monitor-multiple"
          :icon-size="18"
          :tooltip="
            lightboxWindow.live
              ? 'Bring the Lightbox window to the front'
              : 'The next picture you open shows there'
          "
          :disabled="!lightboxWindow.live"
          data-testid="titlebar-display2"
          @click="lightboxWindow.focus()"
          @animationend="onDisplay2PulseEnd"
          ><template v-if="!narrow" #default
            >Lightbox on display 2</template
          ></AppBarButton
        >
        <AppBarButton
          class="bar-split-menu"
          tooltip="Put the Lightbox back in this window"
          data-testid="titlebar-attach"
          @click="emit('attach-lightbox')"
          >Attach</AppBarButton
        >
      </div>
      <AppBarButton
        v-else-if="lightboxOpen"
        icon="open-in-new"
        :icon-size="18"
        tooltip="Move the Lightbox to a window of its own, for a second display"
        data-testid="titlebar-detach"
        @click="emit('detach-lightbox')"
        ><template v-if="!narrow" #default>Detach Lightbox</template></AppBarButton
      >
      <div
        v-if="updateAvailable && !updateDismissed && !slim"
        class="titlebar-update"
      >
        <a
          :href="latestVersionUrl"
          target="_blank"
          rel="noopener noreferrer"
          :class="securityUpdateClass"
          ><Tooltip
            :text="securityUpdateTitle || ''"
            activator="parent"
          />&#x2191; v{{ latestVersion
          }}{{ latestSecurityLevel ? " security" : " available"
          }}<span
            v-if="latestSecurityLevel"
            class="titlebar-update-warn"
            aria-hidden="true"
            >⚠️</span
          ></a
        >
        <AppBarButton
          icon="close"
          :icon-size="18"
          aria-label="Dismiss update alert"
          :tooltip="`Dismiss v${latestVersion} update alert`"
          @click.prevent="dismissUpdateAlert"
        />
      </div>
      <!-- A short wait the user cannot abort (the grid's sort or search):
           beside the tasks pill, not over the grid. Outside the read-only
           gate, since a share session sorts too. -->
      <ProgressOverlay
        v-if="!slim"
        :visible="tasksStore.transientProgress.visible"
        :status="tasksStore.transientProgress.status"
        :message="tasksStore.transientProgress.message"
        :percent="tasksStore.transientProgress.percent"
        anchor="inline"
      />
      <TitleBarTasks v-if="!isReadOnly && !slim" :compact="narrow" />
      <!-- The Guide (#2825): what PixlStash can do, and where to click. -->
      <RouterLink
        v-if="!isReadOnly && !slim"
        v-slot="{ navigate }"
        to="/guide"
        custom
      >
        <AppBarButton
          icon="book-open-variant"
          :icon-size="18"
          tooltip="What PixlStash can do (F1)"
          :active="currentWorkspace === 'guide'"
          :aria-current="currentWorkspace === 'guide' ? 'page' : undefined"
          data-testid="titlebar-guide"
          @click="navigate"
          ><template v-if="!narrow" #default>Guide</template></AppBarButton
        >
      </RouterLink>
      <AppBarButton
        v-if="!slim"
        class="titlebar-settings"
        icon="cog-outline"
        :icon-size="18"
        tooltip="Settings"
        @click="emit('open-settings')"
      />
      <div v-if="desktop && !isMac" class="titlebar-controls">
        <button
          class="tb-btn"
          type="button"
          aria-label="Minimize"
          @click="minimize"
        >
          <svg width="10" height="10" viewBox="0 0 10 10">
            <rect x="0" y="4.5" width="10" height="1" fill="currentColor" />
          </svg>
        </button>
        <button
          class="tb-btn"
          type="button"
          :aria-label="maximized ? 'Restore' : 'Maximize'"
          @click="toggleMaximize"
        >
          <svg
            v-if="maximized"
            width="10"
            height="10"
            viewBox="0 0 10 10"
            data-testid="titlebar-restore-glyph"
          >
            <path
              d="M2.5,2.5 V0.5 H9.5 V7.5 H7.5"
              fill="none"
              stroke="currentColor"
            />
            <rect
              x="0.5"
              y="2.5"
              width="7"
              height="7"
              fill="none"
              stroke="currentColor"
            />
          </svg>
          <svg v-else width="10" height="10" viewBox="0 0 10 10">
            <rect
              x="0.5"
              y="0.5"
              width="9"
              height="9"
              fill="none"
              stroke="currentColor"
            />
          </svg>
        </button>
        <button
          class="tb-btn tb-close"
          type="button"
          aria-label="Close"
          @click="close"
        >
          <svg width="10" height="10" viewBox="0 0 10 10">
            <path
              d="M1,1 L9,9 M9,1 L1,9"
              stroke="currentColor"
              stroke-width="1.1"
            />
          </svg>
        </button>
      </div>
    </div>
  </header>
</template>

<style scoped>
.titlebar {
  /* Three columns, the outer two equal: the switch sits at the true centre
     whatever the library is called, so nothing it holds can move it. The end
     column will not shrink below its content (the window controls must stay
     on screen); the start column gives way first and the library name
     truncates. */
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(max-content, 1fr);
  align-items: center;
  /* MUST stay in sync with --titlebar-h in style.css (the reserved strip every
     full-screen overlay anchors its top at) and with the macOS
     `titleBarOverlay.height` in electron/src/main.ts (this less the 1px
     border: the strip the traffic lights centre in). If you change this,
     change those.
     The switch's track is --control-h-bar, with --space-2 above and below. */
  height: 40px;
  /* The strip's height is fixed by the window controls, so the Font size
     setting cannot grow it. Its controls keep their Medium sizes here (only
     their text follows the setting), or at Large the 40px track would not fit
     the 40px strip. */
  --control-h: 28px;
  --control-h-bar: 32px;
  --control-h-sm: 24px;
  --space-2: 4px;
  flex-shrink: 0;
  box-sizing: border-box;
  /* Positioned + the `--z-titlebar` rung so the title bar (and its drag region
     + window controls) is NEVER covered by an in-app overlay: occluding it
     costs the user the ability to move or close the window. The title bar is a
     child of .app-viewport alongside the in-app overlays, and .app-viewport is
     `position: fixed; z-index: 0`, so this rung competes with exactly those
     siblings. It sits ABOVE `--z-modal` (4000) on purpose - the title bar is
     the FIRST child of .app-viewport and ReviewSessionsOverlay (its own 4000
     stacking context, with `inset: 0` sub-scrims) is a later one, so a tie at
     4000 would be resolved by DOM order against the strip. It sits BELOW
     `--z-notice` (5000) so an error notice is still readable over the chrome.
     (Vuetify dialogs/overlays teleport to <body> at ~2000 and so live outside
     this stacking context; they are kept off the strip by anchoring their top
     at var(--titlebar-h) instead, not by this z-index.) */
  position: relative;
  z-index: var(--z-titlebar);
  border-bottom: 1px solid rgba(var(--v-theme-on-background), 0.12);
  /* Paint from the `toolbar` token so the title bar and the toolbar strip below it
     read as one continuous piece. Both now track `toolbar`, which the theme can set
     equal to or distinct from `background` (the grid canvas) and `sidebar`. */
  background: rgb(var(--v-theme-toolbar));
  color: rgb(var(--v-theme-on-background));
  user-select: none;
}

/* The frameless window moves by this strip; every control in it opts out. */
.titlebar--desktop {
  -webkit-app-region: drag;
}

.titlebar--desktop :is(a, button, nav) {
  -webkit-app-region: no-drag;
}

/* Electron never delivers a click on a drag region to the page, so an open
   Vuetify menu (the library picker, the tasks popover, any v-menu elsewhere)
   would not see one there as a click outside and would stay open. Give the
   strip back to the page while one is up: the click lands and closes it. */
:root:has(.v-menu.v-overlay--active) .titlebar--desktop {
  -webkit-app-region: no-drag;
}

.titlebar-start {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
  padding: 0 var(--space-4);
  /* The library picker keeps a minimum width, so in a window too narrow for
     it the column cuts it off rather than painting it over the switch. Only
     across: a focus ring above or below still shows. */
  overflow-x: clip;
}

/* Comfy Cloud's credits take the wordmark's room: the end group is at its
   widest just above the fold (1281px). */
@media (max-width: 1500px) {
  .titlebar-start:has(.tcc) .titlebar-name {
    display: none;
  }
}

/* Room for the picker and the credits in the narrowest windows. */
@media (max-width: 1100px) {
  .titlebar-start {
    gap: var(--space-2);
    padding-right: var(--space-2);
  }

  .titlebar-divider--library {
    display: none;
  }
}

/* Leave room for the native traffic lights on macOS. */
.titlebar--mac .titlebar-start {
  padding-left: 78px;
}

.titlebar-end {
  display: flex;
  align-items: center;
  align-self: stretch;
  gap: var(--space-2);
  min-width: 0;
  padding-left: var(--space-4);
}

/* No window controls in a browser, so the last control keeps a margin. */
.titlebar:not(.titlebar--desktop) .titlebar-end,
.titlebar--mac .titlebar-end {
  padding-right: var(--space-3);
}

.titlebar-logo-link {
  display: flex;
  align-items: center;
  flex-shrink: 0;
  border-radius: var(--radius-sm);
}

.titlebar-logo {
  /* Sized to sit close to the wordmark's letter height rather than towering
     over it. The icon is the largest element by a hair, as the brand anchor,
     but reads as part of the same group. */
  width: 20px;
  height: 20px;
  object-fit: contain;
  transition:
    filter 0.2s ease,
    transform 0.2s ease;
}

.titlebar-logo-link:hover .titlebar-logo {
  filter: drop-shadow(0 0 6px rgba(var(--v-theme-accent), 0.9));
  transform: scale(1.08);
}

.titlebar-name {
  /* Tiny5 brand wordmark (WordmarkLogo.vue), sized by font-size. "Pixl"
     tracks the title-bar text colour; "Stash" is the accent, the same two-tone
     split the login screen and website use (DESIGN.md, "Wordmark amber"). */
  font-size: var(--text-lg);
  flex-shrink: 0;
  color: rgb(var(--v-theme-on-background));
  --wordmark-accent: rgb(var(--v-theme-accent));
}

/* Telemetry is on: an amber dot beside the wordmark that opens Privacy. */
.titlebar-telemetry-dot {
  width: var(--badge-size-dot);
  height: var(--badge-size-dot);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-accent));
  padding: 0;
  flex-shrink: 0;
}

/* The display-2 pill's glyph: the landing pulse (visual-language §10), the
   same as the Tasks pill's, when this window sends the Lightbox a picture.
   Reduced motion cuts it to an instant, and animationend still clears it. */
.titlebar-display2--pulse-a :deep(.v-icon) {
  animation: titlebar-display2-land-a 2.2s ease-out;
}

.titlebar-display2--pulse-b :deep(.v-icon) {
  animation: titlebar-display2-land-b 2.2s ease-out;
}

@keyframes titlebar-display2-land-a {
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

@keyframes titlebar-display2-land-b {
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

/* The detached Lightbox window's name, where the library picker sits. */
.titlebar-window-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-background), var(--opacity-text-secondary));
}

.titlebar-divider {
  width: 1px;
  height: 20px;
  flex-shrink: 0;
  background: rgb(var(--v-theme-divider));
}

/* ── Workspace switch ─────────────────────────────────────────────────────
   The Segmented track (widgets/Segmented.vue), but a nav of links: it goes
   somewhere rather than setting a value. Every segment is one fixed width, so
   the bold current label cannot widen its segment and nudge the others. The
   current one is a selection, so it takes the olive wash with a hairline ring
   (as the active sidebar row does), never the solid primary fill. */
.titlebar-workspaces {
  display: flex;
  gap: var(--space-1);
  box-sizing: border-box;
  height: var(--control-h-bar);
  padding: var(--space-2);
  background: var(--track-trough);
  /* Inset, so the track stays 32px. A 1px border would make it 34. */
  box-shadow: inset 0 0 0 1px var(--track-ring);
  border-radius: var(--radius-md);
}

.titlebar-ws {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 96px;
  height: var(--control-h-sm);
  padding: 0;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgba(var(--v-theme-on-background), var(--opacity-text-secondary));
  font-family: var(--font-ui);
  /* The app's top-level navigation, so it is never smaller than the bar
     buttons beside it: the control tier (visual-language.md §3). */
  font-size: var(--text-base);
  font-weight: var(--weight-regular);
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background var(--dur-1) var(--ease-standard),
    color var(--dur-1) var(--ease-standard);
}

.titlebar-ws:not(.titlebar-ws--current, .titlebar-ws--locked):hover {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-on-background));
}

.titlebar-ws--current {
  background: var(--active-wash);
  box-shadow: inset 0 0 0 1px var(--active-bar);
  color: var(--active-text);
  font-weight: var(--weight-semibold);
  cursor: default;
}

/* High Contrast drops the wash and the ring, leaving only the weight to tell
   the current workspace. The system's selected pair, as Segmented does. */
@media (forced-colors: active) {
  .titlebar-ws--current {
    forced-color-adjust: none;
    background-color: Highlight;
    color: HighlightText;
  }
  /* The global focus outline is Highlight, drawn inside the box, so on this
     fill it would vanish. HighlightText is the colour that reads on it. */
  .titlebar-ws--current:focus-visible {
    outline-color: HighlightText !important;
  }
}

/* Visible and tabbable for its explanation, but offers no response. */
.titlebar-ws--locked {
  opacity: var(--opacity-disabled);
  cursor: not-allowed;
}

/* "New models arrived": the attention dot, amber because it asks for a look. */
.titlebar-ws-news {
  position: absolute;
  top: var(--space-2);
  right: var(--space-3);
  width: var(--badge-size-dot);
  height: var(--badge-size-dot);
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-accent));
}

.titlebar-drag {
  flex: 1;
  align-self: stretch;
  min-width: var(--space-6);
}

.titlebar-update {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  white-space: nowrap;
}

.titlebar-update-link {
  display: inline-flex;
  align-items: center;
  font-size: var(--text-2xs);
  line-height: 1;
  color: rgb(var(--v-theme-on-background));
  text-decoration: none;
  white-space: nowrap;
}

/* Isolate the ⚠️ emoji in its own centered box so its tall glyph metrics don't
   baseline-shift the update text. */
.titlebar-update-warn {
  display: inline-flex;
  align-items: center;
  margin-left: var(--space-2);
  line-height: 1;
}

.titlebar-update-link:hover {
  text-decoration: underline;
}

.titlebar-update-security {
  color: rgb(var(--v-theme-surface-warning));
}

.titlebar-update-security:hover {
  color: rgba(var(--v-theme-surface-warning), 0.85);
}

.titlebar-update-security--high {
  color: rgb(var(--v-theme-surface-error));
}

.titlebar-update-security--high:hover {
  color: rgba(var(--v-theme-surface-error), 0.85);
}

.titlebar-controls {
  display: flex;
  align-self: stretch;
}

.tb-btn {
  width: 46px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: inherit;
  opacity: 0.8;
  cursor: default;
}

.tb-btn:hover {
  background: var(--hover-wash);
  opacity: 1;
}

.tb-close:hover {
  background: rgb(var(--v-theme-error));
  color: rgb(var(--v-theme-on-error));
  opacity: 1;
}

/* A narrow window: the wordmark and the update line yield before the switch
   is pushed off centre or the library name is squeezed to a sliver. 1100px
   (NARROW_WORDMARK_PX): below it the folded end group leaves the start column
   too little for the wordmark as well as the picker. */
@media (max-width: 1100px) {
  .titlebar-name {
    display: none;
  }
}

@media (max-width: 850px) {
  .titlebar-update {
    display: none;
  }

  /* The bar alone still says "working"; its label is the screen reader's. */
  .titlebar-end :deep(.progress-overlay__title) {
    display: none;
  }
}
</style>
