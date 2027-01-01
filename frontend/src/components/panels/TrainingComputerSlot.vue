<template>
  <!-- The Models sidebar's top slot (#4581): which computer trains, as the
       Media sidebar's slot names the project. One standing choice, changed in
       two clicks; the Train dialog quotes for it. Vast.ai is one row, never a
       marketplace: PixlStash picks the machine on the terms in its settings. -->
  <v-menu v-model="open" location="bottom start" :offset="4">
    <template #activator="{ props: menuProps }">
      <button
        v-bind="menuProps"
        type="button"
        class="tcs-slot"
        :aria-label="`Training runs on ${currentName}. Choose another computer`"
        aria-haspopup="menu"
        data-testid="models-computer-slot"
      >
        <span class="tcs-tile" aria-hidden="true"
          ><v-icon size="12">{{ currentIcon }}</v-icon></span
        >
        <span class="tcs-name"
          ><span class="tcs-prefix">Run on </span>{{ currentName }}</span
        >
        <v-icon size="16" class="tcs-chev" aria-hidden="true"
          >mdi-unfold-more-horizontal</v-icon
        >
      </button>
    </template>
    <div
      class="ctx-menu tcs-menu"
      role="menu"
      aria-label="Run training on"
      tabindex="-1"
      data-testid="models-computer-menu"
      @keydown="onMenuKeydown"
    >
      <span class="section-label ctx-label" role="none">Run training on</span>
      <button
        type="button"
        class="ctx-item tcs-row"
        role="menuitemradio"
        :aria-checked="store.current === 'this' ? 'true' : 'false'"
        data-testid="models-computer-this"
        @click="pick('this')"
      >
        <v-icon
          v-if="store.current === 'this'"
          class="ctx-icon"
          aria-hidden="true"
          >mdi-check</v-icon
        >
        <span v-else class="ctx-icon" aria-hidden="true"></span>
        <v-icon class="ctx-icon" aria-hidden="true">mdi-monitor</v-icon>
        <span class="tcs-stack">
          <span class="ctx-label-text">This computer</span>
          <span class="tcs-sub">{{ thisLine }}</span>
        </span>
      </button>
      <button
        type="button"
        class="ctx-item tcs-row"
        role="menuitemradio"
        :aria-checked="store.current === 'vastai' ? 'true' : 'false'"
        data-testid="models-computer-vast"
        @click="pickVast"
      >
        <v-icon
          v-if="store.current === 'vastai'"
          class="ctx-icon"
          aria-hidden="true"
          >mdi-check</v-icon
        >
        <span v-else class="ctx-icon" aria-hidden="true"></span>
        <v-icon class="ctx-icon" aria-hidden="true">mdi-cloud-outline</v-icon>
        <span class="tcs-stack">
          <span class="ctx-label-text">Vast.ai</span>
          <span class="tcs-sub" data-testid="models-computer-vast-line">{{
            vastLine
          }}</span>
        </span>
        <span v-if="!connected" class="ctx-meta">Connect…</span>
      </button>
      <p v-if="!connected" class="tcs-note">
        PixlStash gets a commission if you sign up through its link. You pay
        the same price.
      </p>
      <div class="ctx-sep" role="separator"></div>
      <!-- Workflows keep their own ComfyUI connection until ComfyUI can run
           on a rented machine; said here so the slot does not claim them. -->
      <p class="tcs-note tcs-note--row">
        <v-icon size="16" aria-hidden="true">mdi-sitemap-outline</v-icon>
        Workflows run on the ComfyUI chosen in Settings › ComfyUI.
      </p>
      <div class="ctx-sep" role="separator"></div>
      <button
        type="button"
        class="ctx-item"
        role="menuitem"
        data-testid="models-computer-vast-settings"
        @click="openVastSettings"
      >
        <v-icon class="ctx-icon" aria-hidden="true">mdi-cog-outline</v-icon>
        <span class="ctx-label-text">Vast.ai settings…</span>
        <span class="ctx-meta">Places, limit, key</span>
      </button>
    </div>
  </v-menu>
</template>

<script setup>
import { computed, onMounted, ref } from "vue";
import { VIcon, VMenu } from "vuetify/components";

import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import { errorMessage } from "../../utils/apiError";
import { useNoticeStore } from "../../stores/useNoticeStore";
import {
  gb,
  usd,
  useTrainingComputerStore,
} from "../../stores/useTrainingComputerStore";

const store = useTrainingComputerStore();
const open = ref(false);

onMounted(() => store.ensureLoaded());

const connected = computed(() => Boolean(store.vast?.connected));

const currentName = computed(() =>
  store.current === "vastai" ? "Vast.ai" : "This computer",
);
const currentIcon = computed(() =>
  store.current === "vastai" ? "mdi-cloud-outline" : "mdi-monitor",
);

/** "RTX 3060 · 12 GB", or what is known of it. */
const thisLine = computed(() => {
  const here = store.listing?.this;
  const parts = [here?.gpu_name, gb(here?.vram_mb)].filter(Boolean);
  return parts.length ? parts.join(" · ") : "No GPU PixlStash can measure";
});

/** "$18.40 credit · limit $5.00 a run", or how to start. */
const vastLine = computed(() => {
  const vast = store.vast;
  if (!vast?.connected) return "Rent a GPU by the hour";
  const credit = usd(vast.balance_usd);
  const limit = usd(vast.limit_usd);
  return [
    credit ? `${credit} credit` : null,
    limit ? `limit ${limit} a run` : null,
  ]
    .filter(Boolean)
    .join(" · ");
});

async function pick(computer) {
  open.value = false;
  if (computer === store.current) return;
  try {
    await store.choose(computer);
  } catch (err) {
    useNoticeStore().push({
      level: "error",
      text: errorMessage(err, "The computer could not be changed."),
    });
  }
}

/** Not connected yet: the row opens the connect step instead of choosing. */
function pickVast() {
  if (!connected.value) {
    openVastSettings();
    return;
  }
  pick("vastai");
}

function openVastSettings() {
  open.value = false;
  store.vastDialogOpen = true;
}
</script>

<style scoped>
/* The header slot, the height the Media sidebar's scope slot takes, so a
   workspace switch moves neither edge. */
.tcs-slot {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  height: var(--sidebar-slot-h);
  box-sizing: border-box;
  padding: 0 var(--space-4);
  border: 0;
  border-bottom: 1px solid rgb(var(--v-theme-divider));
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background var(--dur-1) var(--ease-standard);
}

.tcs-slot:hover,
.tcs-slot[aria-expanded="true"] {
  background: var(--hover-wash);
}

.tcs-slot:focus-visible {
  box-shadow: var(--focus-ring-inset);
  outline: none;
}

/* The neutral 20px tile the Media and Workflows slots wear. */
.tcs-tile {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-sidebar-text), 0.12);
}

.tcs-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-base);
  font-weight: var(--weight-semibold);
  line-height: 1.2;
}

.tcs-prefix {
  font-weight: var(--weight-regular);
  opacity: var(--opacity-text-secondary);
}

.tcs-chev {
  flex-shrink: 0;
  opacity: var(--opacity-text-secondary);
}

.tcs-menu {
  width: 300px;
}

/* A computer's row says what it is on a second line. */
.tcs-row {
  min-height: calc(var(--control-h-bar) + var(--space-4));
}

.tcs-stack {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  line-height: var(--leading-tight);
}

.tcs-sub {
  font-size: var(--text-2xs);
  font-weight: var(--weight-regular);
  overflow: hidden;
  text-overflow: ellipsis;
  opacity: var(--opacity-text-secondary);
}

/* Muted 11px words: the commission disclosure, and where workflows run. */
.tcs-note {
  margin: 0;
  padding: var(--space-1) var(--space-4) var(--space-2)
    calc(var(--space-4) + 2 * var(--gutter-glyph) + 2 * var(--space-3));
  font-size: var(--text-2xs);
  line-height: var(--leading-tight);
  white-space: normal;
  opacity: var(--opacity-text-secondary);
}

.tcs-note--row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-2) var(--space-4);
}
</style>
