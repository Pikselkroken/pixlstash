<template>
  <!-- The Workbench tray: rises from the foot of Media's grid or the
       lightbox while W (or the selection pill's Workbench) puts pictures on
       the Workbench or takes them off, so nothing lands on a bench you cannot
       see. It sinks back when the hairline has drained; pointing at it stops
       the drain, the pin keeps it up, Esc or × puts it away. -->
  <Transition name="wb-tray">
    <section
      v-if="store.trayOpen"
      class="wb-tray"
      role="region"
      aria-label="Workbench"
      data-testid="workbench-tray"
      @mouseenter="store.holdTray(true)"
      @mouseleave="store.holdTray(false)"
      @focusin="store.holdTray(true)"
      @focusout="onFocusOut"
    >
      <span
        v-if="!store.trayPinned && !store.trayHeld"
        :key="store.drainRun"
        class="wb-tray-drain"
        :style="{ '--wb-drain': `${DRAIN_MS}ms` }"
        aria-hidden="true"
      ></span>
      <div class="wb-tray-label">
        <span class="section-label">Workbench</span>
        <b class="wb-tray-name">{{ benchName }} · {{ store.pictureIds.length }}</b>
        <span class="wb-tray-status">{{ status }}</span>
      </div>
      <div ref="stripEl" class="wb-tray-strip">
        <div
          v-for="tile in tiles"
          :key="tile.id"
          class="wb-tray-tile"
          :class="{
            'wb-tray-tile--landing': tile.landing,
            'wb-tray-tile--leaving': tile.leaving,
          }"
        >
          <img :src="pictureThumbnailUrl(tile.id)" alt="" loading="lazy" />
          <span v-if="tile.landing || tile.leaving" class="wb-tray-mark">
            <v-icon size="12">{{ tile.leaving ? "mdi-minus" : "mdi-plus" }}</v-icon>
          </span>
        </div>
      </div>
      <div class="wb-tray-controls">
        <AppButton
          variant="outline"
          size="sm"
          data-testid="workbench-tray-open"
          @click="openInStudio"
          >Open in the Studio<v-icon size="16">mdi-arrow-right</v-icon></AppButton
        >
        <AppBarButton
          icon-only
          :icon="store.trayPinned ? 'mdi-pin' : 'mdi-pin-outline'"
          :active="store.trayPinned"
          :aria-pressed="store.trayPinned ? 'true' : 'false'"
          :tooltip="store.trayPinned ? 'Let the tray sink back' : 'Keep the tray up'"
          tooltip-location="top"
          data-testid="workbench-tray-pin"
          @click="store.togglePin()"
        />
        <AppBarButton
          icon-only
          icon="mdi-close"
          tooltip="Put the tray away (Esc)"
          tooltip-location="top"
          data-testid="workbench-tray-close"
          @click="store.closeTray()"
        />
      </div>
      <span class="visually-hidden" role="status" aria-live="polite">{{ announcement }}</span>
    </section>
  </Transition>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { useRouter } from "vue-router";
import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import { listProjects } from "../../api/projects";
import { pictureThumbnailUrl } from "../../api/pictures";
import { DRAIN_MS, useWorkbenchStore } from "../../stores/useWorkbenchStore";
import { isTypingTarget } from "../../utils/dom";

const store = useWorkbenchStore();
const router = useRouter();
const stripEl = ref(null);

// The project names, read once the tray first rises.
const projectNames = ref(new Map());
async function readProjectNames() {
  try {
    const list = await listProjects();
    projectNames.value = new Map(
      (Array.isArray(list) ? list : []).map((p) => [p.id, p.name]),
    );
  } catch (e) {
    console.warn("Couldn't read the project names for the Workbench tray", e);
  }
}

const benchName = computed(() => {
  const scope = store.scope;
  if (scope === "any") return "Any project";
  if (scope === "none") return "No project";
  return projectNames.value.get(scope) ?? "This project";
});

const status = computed(() => {
  const on = store.landing.length;
  const off = store.leaving.length;
  if (off) return `${off} taken off`;
  if (on) return `${on} added`;
  return "";
});

const announcement = computed(() =>
  status.value ? `${status.value}, Workbench of ${benchName.value}` : "",
);

// What is on the bench, then what just left it, faded, so you see it go.
const tiles = computed(() => {
  const landing = new Set(store.landing);
  const on = store.pictureIds.map((id) => ({
    id,
    landing: landing.has(id),
    leaving: false,
  }));
  const gone = store.leaving.map((id) => ({ id, landing: false, leaving: true }));
  return [...on, ...gone];
});

// Each change scrolls the strip to its end, where the newest pictures are.
watch(
  () => [store.trayOpen, store.drainRun],
  async ([open]) => {
    if (!open) return;
    if (!projectNames.value.size) readProjectNames();
    await nextTick();
    const el = stripEl.value;
    if (el) el.scrollLeft = el.scrollWidth;
  },
);

function onFocusOut(event) {
  if (!event.currentTarget.contains(event.relatedTarget)) store.holdTray(false);
}

function openInStudio() {
  const scope = store.scope;
  store.closeTray();
  router.push({
    path: "/studio",
    query: {
      section: "workbench",
      ...(scope === "any" ? {} : { project: String(scope) }),
    },
  });
}

// Esc puts the tray away before anything under it (the lightbox) hears it.
// Not while a menu or dialog is open, or a field is being typed in: their Esc
// is theirs.
function onKey(event) {
  if (event.key !== "Escape" || !store.trayOpen) return;
  if (isTypingTarget(event.target) || document.querySelector(".v-overlay--active")) {
    return;
  }
  event.stopImmediatePropagation();
  event.preventDefault();
  store.closeTray();
}
window.addEventListener("keydown", onKey, true);
onBeforeUnmount(() => window.removeEventListener("keydown", onKey, true));
</script>

<style scoped>
.wb-tray {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  /* Over the lightbox (--z-drawer) and its filmstrip: an app-level overlay. */
  z-index: var(--z-overlay);
  display: flex;
  align-items: center;
  gap: var(--space-4);
  height: var(--workbench-tray-h);
  padding: 0 var(--space-3) 0 var(--space-5);
  background: rgb(var(--v-theme-panel));
  border-top: 1px solid rgb(var(--v-theme-border));
  /* --elevation-3, cast upward: the tray rises from the bottom edge. */
  box-shadow: 0 -4px 16px rgba(var(--v-theme-shadow), 0.22);
  color: rgb(var(--v-theme-on-panel));
  --workbench-tile: calc(var(--workbench-tray-h) - 2 * var(--space-5));
}

.wb-tray-drain {
  position: absolute;
  left: 0;
  right: 0;
  top: -1px;
  height: var(--countdown-h);
  background: rgba(var(--v-theme-on-panel), 0.7);
  transform-origin: left center;
  animation: wb-drain var(--wb-drain) linear forwards;
  pointer-events: none;
}

@keyframes wb-drain {
  from {
    transform: scaleX(1);
  }
  to {
    transform: scaleX(0);
  }
}

.wb-tray-label {
  width: 120px;
  flex: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-panel), 0.7);
}

.wb-tray-name {
  color: rgb(var(--v-theme-on-panel));
  font-size: var(--text-sm);
  font-weight: var(--weight-medium);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.wb-tray-strip {
  flex: 1;
  min-width: 0;
  display: flex;
  gap: var(--space-3);
  overflow-x: auto;
  scrollbar-width: thin;
}

.wb-tray-tile {
  position: relative;
  width: var(--workbench-tile);
  height: var(--workbench-tile);
  flex: none;
  border-radius: var(--radius-md);
  overflow: hidden;
  background: rgb(var(--v-theme-input-background));
}

.wb-tray-tile img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

/* A picture just put on lands with the one-shot flight; reduced motion
   collapses the animation, so it simply appears. */
.wb-tray-tile--landing {
  animation: wb-land var(--dur-4) var(--ease-spring);
}

@keyframes wb-land {
  from {
    transform: translateY(-24px) scale(1.1) rotate(-4deg);
    opacity: 0;
  }
  to {
    transform: none;
    opacity: 1;
  }
}

.wb-tray-tile--leaving {
  opacity: var(--opacity-disabled);
}

.wb-tray-mark {
  position: absolute;
  right: var(--space-2);
  top: var(--space-2);
  display: inline-flex;
  align-items: center;
  height: var(--tag-h-xs);
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-dark-surface), 0.78);
  color: rgb(var(--v-theme-on-dark-surface));
}

.wb-tray-controls {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.wb-tray-enter-active,
.wb-tray-leave-active {
  transition: transform var(--dur-3) var(--ease-decelerate);
}

.wb-tray-leave-active {
  transition-timing-function: var(--ease-accelerate);
}

.wb-tray-enter-from,
.wb-tray-leave-to {
  transform: translateY(100%);
}

@media (prefers-reduced-motion: reduce) {
  /* The drain is the time-remaining readout, not decoration: it stays, as
     the action receipt's does. */
  .wb-tray-drain {
    animation-duration: var(--wb-drain) !important;
  }
}
</style>
