<template>
  <div class="pl">
    <SettingsSection
      title="Plugin catalogue"
      desc="Reviewed captioning plugins and image filters from PixlStash-plugins."
      first
    >
      <template #action>
        <span v-if="checkedLabel" class="pl-checked">{{ checkedLabel }}</span>
        <AppButton
          variant="ghost"
          size="sm"
          icon-only
          icon-left="refresh"
          tooltip="Check again"
          :loading="loading"
          data-testid="plugins-refresh"
          @click="loadCatalogue"
        />
      </template>

      <div v-if="loadError" class="settings-error" role="alert">
        {{ loadError }}
      </div>

      <template v-if="catalogue">
        <div class="pl-tools">
          <Segmented
            v-model="filter"
            :options="filterOptions"
            aria-label="Show plugins"
          />
          <AppInput
            v-model="query"
            class="pl-search"
            icon="magnify"
            placeholder="Search plugins"
            aria-label="Search plugins"
          />
        </div>

        <div class="pl-list" role="list" aria-label="Published plugins">
          <div
            v-for="entry in shown"
            :key="`${entry.kind}/${entry.name}`"
            class="pl-row"
            role="listitem"
            :data-testid="`plugin-row-${entry.name}`"
          >
            <div class="pl-row__main">
              <v-icon size="16" class="pl-row__icon" aria-hidden="true">{{
                kindIcon(entry.kind)
              }}</v-icon>
              <div class="pl-row__text">
                <div class="pl-row__title">
                  <span class="pl-row__name">{{ entry.display_name }}</span>
                  <span v-if="byline(entry)" class="pl-row__by">{{
                    byline(entry)
                  }}</span>
                </div>
                <div v-if="entry.summary" class="pl-row__summary">
                  {{ entry.summary }}
                </div>
                <div v-if="entry.problem" class="settings-error">
                  {{ entry.problem }}
                </div>
              </div>
              <div class="pl-row__end">
                <span
                  v-if="isInstalled(entry)"
                  class="pl-installed"
                  :data-testid="`plugin-installed-${entry.name}`"
                >
                  <v-icon size="16" aria-hidden="true">mdi-check</v-icon>
                  Installed
                </span>
                <span
                  v-else-if="isRunning(entry)"
                  class="pl-progress"
                  role="status"
                >
                  {{ stepLabel }}
                  <v-progress-linear
                    indeterminate
                    color="accent"
                    height="4"
                    rounded="pill"
                  />
                </span>
                <AppButton
                  v-else-if="catalogue.can_install && !entry.problem"
                  variant="primary"
                  size="sm"
                  :disabled="running || restarting"
                  :data-testid="`plugin-install-${entry.name}`"
                  @click="install(entry.name)"
                  >Install</AppButton
                >
              </div>
            </div>

            <!-- pip's answer. Nothing is written until the owner picks. -->
            <div
              v-if="confirming(entry)"
              class="pl-confirm"
              role="group"
              :aria-label="confirmTitle"
              :data-testid="`plugin-confirm-${entry.name}`"
            >
              <v-icon size="16" class="pl-confirm__glyph" aria-hidden="true"
                >mdi-alert-outline</v-icon
              >
              <div class="pl-confirm__body">
                <p class="pl-confirm__title">{{ confirmTitle }}</p>
                <p class="pl-confirm__text">
                  {{ confirmText }}
                </p>
                <table class="pl-changes">
                  <tbody>
                    <tr
                      v-for="change in job.changes"
                      :key="change.key"
                      :class="{ 'pl-changes__notable': change.moves || change.url }"
                    >
                      <td class="num">{{ change.name }}</td>
                      <td class="num">
                        {{ change.installed ? `${change.installed} →` : "new" }}
                      </td>
                      <td class="num">{{ change.version }}</td>
                      <td class="pl-changes__source">{{ change.url }}</td>
                    </tr>
                  </tbody>
                </table>
                <p v-if="job.options.length" class="pl-confirm__text num">
                  pip options: {{ job.options.join(" ") }}
                </p>
                <div class="pl-confirm__actions">
                  <AppButton
                    variant="ghost"
                    size="sm"
                    data-testid="plugin-confirm-cancel"
                    @click="dismissed = true"
                    >Cancel</AppButton
                  >
                  <AppButton
                    variant="secondary"
                    size="sm"
                    :disabled="restarting"
                    data-testid="plugin-confirm-skip"
                    @click="install(entry.name, { skipPackages: true })"
                    >Skip packages</AppButton
                  >
                  <AppButton
                    variant="primary"
                    size="sm"
                    :disabled="restarting"
                    data-testid="plugin-confirm-all"
                    @click="install(entry.name, { accept: changeKeys })"
                    >Install all</AppButton
                  >
                </div>
              </div>
            </div>

            <div
              v-else-if="finished(entry, 'failed')"
              class="settings-error pl-row__note"
              role="alert"
            >
              {{ job.message }}
            </div>
            <div
              v-else-if="finished(entry, 'done') && job.message"
              class="pl-note pl-row__note"
            >
              {{ job.message }}
            </div>
          </div>
          <p v-if="!shown.length" class="pl-note pl-empty">
            No plugin matches.
          </p>
        </div>

        <!-- One bar for every plugin waiting on a restart. -->
        <div
          v-if="pending.length"
          class="pl-restart"
          role="status"
          data-testid="plugins-restart-bar"
        >
          <span
            ><b>{{ pendingNames }}</b>
            {{ pending.length === 1 ? "loads" : "load" }} after a restart.</span
          >
          <!-- A restart stops the server, and with it a running install. -->
          <AppButton
            v-if="desktop?.useAccelerator"
            variant="primary"
            size="sm"
            :loading="restarting"
            :disabled="running"
            data-testid="plugins-restart"
            @click="restartNow"
            >Restart now</AppButton
          >
          <span v-else>Restart PixlStash to load {{ pending.length === 1 ? "it" : "them" }}.</span>
        </div>

        <p v-if="!catalogue.can_install" class="pl-note">
          Installing plugins is only available on the machine running
          PixlStash, or over your local network or Tailscale. To allow it from
          anywhere, set <code>allow_remote_host_ops</code> in server settings.
        </p>
        <p class="pl-note">
          Plugins run with PixlStash's access. Custom plugins:
          <code>pixlstash-cli plugins install</code>
        </p>
      </template>
    </SettingsSection>
  </div>
</template>

<script setup>
/**
 * Settings > Plugins (#3297): the published plugin catalogue, one-click
 * install per row, and a shared bar for plugins that load after a restart.
 *
 * Only a catalogue name is sent to the server. An install runs there in the
 * background, so the pane polls its status about once a second while it runs.
 * A plugin that needs packages stops at `needs_confirmation`, and the row
 * lists every package before any is installed.
 */
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { VIcon, VProgressLinear } from "vuetify/components";

import AppButton from "../widgets/AppButton.vue";
import AppInput from "../widgets/AppInput.vue";
import Segmented from "../widgets/Segmented.vue";
import SettingsSection from "./SettingsSection.vue";
import {
  getPluginCatalogue,
  getPluginInstall,
  installPlugin,
} from "../../api/plugins";
import { errorDetail } from "../../utils/apiError";

const props = defineProps({
  open: { type: Boolean, default: false },
});

const POLL_MS = 1000;
const STEP_LABELS = {
  fetching: "Downloading…",
  resolving: "Checking packages…",
  installing_plugin: "Installing…",
  installing_packages: "Installing packages… This can take a long time.",
};

const desktop = typeof window !== "undefined" ? window.pixlstashDesktop : null;

const catalogue = ref(null);
const loading = ref(false);
const loadError = ref("");
const checkedAt = ref(null);
const now = ref(Date.now());
const filter = ref("all");
const query = ref("");
const job = ref({ status: "idle", changes: [], options: [] });
const pending = ref([]);
// Names installed in this session; the catalogue is not downloaded again.
const installedHere = ref(new Set());
// Cancel on the confirmation panel hides it; the next install clears this.
const dismissed = ref(false);
const restarting = ref(false);
let pollTimer = null;
let clockTimer = null;

const running = computed(() => job.value.status === "running");

const counts = computed(() => {
  const plugins = catalogue.value?.plugins ?? [];
  return {
    all: plugins.length,
    captioning: plugins.filter((p) => p.kind === "captioning").length,
    image: plugins.filter((p) => p.kind === "image").length,
    installed: plugins.filter(isInstalled).length,
  };
});

const filterOptions = computed(() => [
  { id: "all", label: `All ${counts.value.all}` },
  { id: "captioning", label: `Captioning ${counts.value.captioning}` },
  { id: "image", label: `Filters ${counts.value.image}` },
  { id: "installed", label: `Installed ${counts.value.installed}` },
]);

const shown = computed(() => {
  const needle = query.value.trim().toLowerCase();
  return (catalogue.value?.plugins ?? []).filter((entry) => {
    if (filter.value === "installed" && !isInstalled(entry)) return false;
    if (filter.value === "captioning" && entry.kind !== "captioning") {
      return false;
    }
    if (filter.value === "image" && entry.kind !== "image") return false;
    if (!needle) return true;
    return [entry.display_name, entry.name, entry.summary, entry.author]
      .join(" ")
      .toLowerCase()
      .includes(needle);
  });
});

const checkedLabel = computed(() => {
  if (!checkedAt.value) return "";
  const minutes = Math.floor((now.value - checkedAt.value) / 60000);
  return minutes < 1 ? "Checked just now" : `Checked ${minutes} min ago`;
});

const stepLabel = computed(() => STEP_LABELS[job.value.step] || "Installing…");

const changeKeys = computed(() => job.value.changes.map((c) => c.key));
const moving = computed(() =>
  job.value.changes.filter((c) => c.moves).map((c) => c.name),
);

const confirmTitle = computed(() => {
  if (moving.value.length) {
    return `Replaces ${listNames(moving.value)}, which PixlStash already has installed`;
  }
  const outside = job.value.changes.filter((c) => c.url).map((c) => c.name);
  if (outside.length) {
    return `Installs ${listNames(outside)} from outside PyPI`;
  }
  return `Installs ${listNames(job.value.changes.map((c) => c.name))}`;
});

const confirmText = computed(() =>
  moving.value.length
    ? "Replacing a package PixlStash uses can stop it starting."
    : "Packages run with PixlStash's access, like the plugin.",
);

const pendingNames = computed(() => listNames(pending.value));

function listNames(names) {
  if (names.length < 2) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

function kindIcon(kind) {
  return kind === "captioning" ? "mdi-tag-text-outline" : "mdi-auto-fix";
}

function byline(entry) {
  return [entry.author, entry.license].filter(Boolean).join(" · ");
}

function isInstalled(entry) {
  return entry.installed || installedHere.value.has(entry.name);
}

function isRunning(entry) {
  return running.value && job.value.name === entry.name;
}

function confirming(entry) {
  return (
    !dismissed.value &&
    job.value.status === "needs_confirmation" &&
    job.value.name === entry.name
  );
}

function finished(entry, status) {
  return job.value.status === status && job.value.name === entry.name;
}

async function loadCatalogue() {
  loading.value = true;
  loadError.value = "";
  try {
    catalogue.value = await getPluginCatalogue();
    installedHere.value = new Set();
    checkedAt.value = Date.now();
    now.value = checkedAt.value;
    if (catalogue.value.can_install) await refreshJob();
  } catch (err) {
    console.warn("Could not read the plugin catalogue.", err);
    loadError.value =
      errorDetail(err) || "Could not read the plugin catalogue.";
  } finally {
    loading.value = false;
  }
}

function applyJob(next) {
  job.value = { changes: [], options: [], ...next };
  pending.value = next.pending_restart ?? [];
  if (next.plugin_installed && next.name) {
    installedHere.value = new Set([...installedHere.value, next.name]);
  }
  clearTimeout(pollTimer);
  pollTimer = null;
  if (next.status === "running" && props.open) {
    pollTimer = setTimeout(refreshJob, POLL_MS);
  }
}

async function refreshJob() {
  try {
    applyJob(await getPluginInstall());
  } catch (err) {
    console.warn("Could not read how the plugin install is going.", err);
    loadError.value =
      errorDetail(err) || "Could not read how the plugin install is going.";
    // The install goes on in the server. Ask again, or the pane stays on
    // "running" and keeps every Install button disabled until it is reopened.
    clearTimeout(pollTimer);
    pollTimer =
      job.value.status === "running" && props.open
        ? setTimeout(refreshJob, POLL_MS)
        : null;
  }
}

async function install(name, options = {}) {
  dismissed.value = false;
  loadError.value = "";
  try {
    applyJob(await installPlugin(name, options));
  } catch (err) {
    console.warn(`Could not start installing the plugin ${name}.`, err);
    loadError.value = errorDetail(err) || `Could not install ${name}.`;
  }
}

/** Desktop restarts the local server on the runtime it already uses. */
async function restartNow() {
  restarting.value = true;
  try {
    const state = await desktop.listAccelerators();
    const active = state?.bundled?.active
      ? null
      : (state?.items?.find((item) => item.active)?.accel ?? null);
    await desktop.useAccelerator(active);
  } catch (err) {
    console.warn("Could not restart PixlStash after a plugin install.", err);
    loadError.value = errorDetail(err) || "Could not restart PixlStash.";
  } finally {
    restarting.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    clearInterval(clockTimer);
    clockTimer = null;
    if (!open) {
      clearTimeout(pollTimer);
      pollTimer = null;
      return;
    }
    now.value = Date.now();
    clockTimer = setInterval(() => (now.value = Date.now()), 30000);
    if (!catalogue.value) loadCatalogue();
    else if (catalogue.value.can_install) refreshJob();
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  clearTimeout(pollTimer);
  clearInterval(clockTimer);
});
</script>

<style scoped>
.pl-checked {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.pl-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3);
  margin-bottom: var(--space-3);
}

.pl-search {
  flex: 1 1 180px;
  min-width: 0;
}

/* One bordered card for the list, rows split by dividers, scrolling in its
   own box so the notes below stay in view. */
.pl-list {
  max-height: 420px;
  overflow-y: auto;
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
}

.pl-row {
  padding: var(--space-3) var(--space-4);
  border-top: 1px solid rgb(var(--v-theme-divider));
}

.pl-row:first-child {
  border-top: none;
}

.pl-row__main {
  display: grid;
  grid-template-columns: var(--gutter-glyph) minmax(0, 1fr) auto;
  gap: var(--space-3);
  align-items: start;
}

.pl-row__icon {
  margin-top: var(--space-1);
  color: rgba(var(--v-theme-on-surface), 0.65);
}

.pl-row__title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-2);
  font-size: var(--text-base);
  line-height: var(--leading-snug);
}

.pl-row__name {
  font-weight: var(--weight-semibold);
}

.pl-row__by,
.pl-row__summary {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  line-height: var(--leading-snug);
}

.pl-row__end {
  display: flex;
  align-items: center;
  min-height: var(--control-h-sm);
}

.pl-row__note {
  margin: var(--space-2) 0 0 calc(var(--gutter-glyph) + var(--space-3));
}

.pl-installed {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-surface-success));
}

.pl-progress {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  width: 140px;
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.7);
}

/* The app's notice shape (ComfyuiExposureNotice.vue): the glyph and the rail
   carry the warning hue, the sentences stay text. */
.pl-confirm {
  display: grid;
  grid-template-columns: var(--gutter-glyph) minmax(0, 1fr);
  gap: var(--space-3);
  margin-top: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border: 1px solid rgb(var(--v-theme-border));
  border-left: var(--rail-w) solid rgb(var(--v-theme-surface-warning));
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-on-surface), 0.04);
}

.pl-confirm__glyph {
  margin-top: var(--space-1);
  color: rgb(var(--v-theme-surface-warning));
}

.pl-confirm__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.pl-confirm__title,
.pl-confirm__text {
  margin: 0;
  font-size: var(--text-sm);
  line-height: var(--leading-body);
}

.pl-confirm__title {
  font-weight: var(--weight-semibold);
}

.pl-confirm__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
}

.pl-changes {
  border-collapse: collapse;
  font-size: var(--text-xs);
}

.pl-changes td {
  padding: var(--space-1) var(--space-4) var(--space-1) 0;
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.pl-changes__notable td {
  color: rgb(var(--v-theme-on-surface));
  font-weight: var(--weight-semibold);
}

.pl-changes__source {
  overflow-wrap: anywhere;
}

.pl-restart {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  margin-top: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  background: var(--group-surface);
  font-size: var(--text-sm);
}

.pl-note {
  margin: var(--space-3) 0 0;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: rgba(var(--v-theme-on-surface), 0.7);
  max-width: 70ch;
}

.pl-empty {
  margin: 0;
  padding: var(--space-3) var(--space-4);
}

.pl-note code {
  font-family: var(--font-mono);
}

.settings-error {
  color: rgb(var(--v-theme-surface-error));
  font-size: var(--text-xs);
  white-space: pre-wrap;
}
</style>
