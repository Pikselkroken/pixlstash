<template>
  <!-- Where "Fit to this GPU" was, while training runs on Vast.ai (#4581): the
       one machine PixlStash would rent, its time, the whole run's cost and the
       limit. A default left on Vast.ai spends money, so this is the guard and
       it stands out more than the fields around it. -->
  <div class="rq" data-testid="tld-rented-quote">
    <FieldLabel>On Vast.ai</FieldLabel>

    <div v-if="!connected" class="rq-card rq-card--plain">
      <span>Connect Vast.ai to see what this run would cost.</span>
      <AppButton size="sm" variant="secondary" @click="openSettings"
        >Connect…</AppButton
      >
    </div>

    <div v-else-if="noPlaces" class="rq-card rq-card--plain">
      <span>Choose where the machine may be before PixlStash can quote.</span>
      <AppButton size="sm" variant="secondary" @click="openSettings"
        >Vast.ai settings…</AppButton
      >
    </div>

    <div v-else-if="loading && !quote" class="rq-card rq-card--plain" role="status">
      Asking Vast.ai for a machine…
    </div>

    <div v-else-if="error || quote?.reason" class="rq-card rq-card--plain" role="alert">
      <span data-testid="tld-rented-reason">{{ error || quote.reason }}</span>
      <AppButton size="sm" variant="secondary" :loading="loading" @click="refresh"
        >Retry</AppButton
      >
    </div>

    <template v-else-if="pick">
      <div class="rq-card" data-testid="tld-rented-pick">
        <v-icon size="20" class="rq-icon" aria-hidden="true">mdi-cloud-outline</v-icon>
        <div class="rq-head">
          <span class="rq-big"
            ><img
              v-if="pick.country && flagUrl(pick.country)"
              :src="flagUrl(pick.country)"
              alt=""
              class="rq-flag"
            />{{ machineName }}</span
          >
          <span class="rq-sub"
            >Vast.ai · verified datacenter<template v-if="reliabilityPct">
              · reliability {{ reliabilityPct }}</template
            ></span
          >
        </div>
        <AppButton size="sm" variant="ghost" @click="openSettings">Change</AppButton>
        <dl class="rq-kv">
          <div>
            <dt>Time</dt>
            <dd>~{{ formatDuration(pick.seconds) }}</dd>
          </div>
          <div>
            <dt>Cost</dt>
            <dd data-testid="tld-rented-cost">~{{ usd(pick.cost_usd) }}</dd>
          </div>
          <div>
            <dt>Limit</dt>
            <dd data-testid="tld-rented-limit">{{ limitLine }}</dd>
          </div>
        </dl>
      </div>
      <p class="rq-note">
        If PixlStash is closed when the run ends, the results wait on the stopped
        machine for up to {{ pick.retrieval_days }} days. Storage costs about
        {{ usd(pick.storage_usd_per_day) }} a day until PixlStash collects them.
        <template v-if="pick.basis === 'rough'">
          This recipe has not been measured on any card yet, so the time and
          cost are rough.</template
        >
      </p>
      <details class="rq-details">
        <summary>Machine details</summary>
        <ul>
          <li>{{ pick.gpu_name }} · {{ gb(pick.vram_mb) }} · {{ usd(pick.dph_total) }} an hour</li>
          <li v-if="pick.place">{{ pick.place }}</li>
          <li>{{ pick.profile_label }}</li>
          <li>
            Start {{ formatDuration(pick.parts.start) }} · model download
            {{ formatDuration(pick.parts.download) }} · training
            {{ formatDuration(pick.parts.train) }} · collecting
            {{ formatDuration(pick.parts.collect) }}
          </li>
          <li>Chosen as {{ quote.preference }} from {{ quote.offers_found }} offers.</li>
        </ul>
      </details>
    </template>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { VIcon } from "vuetify/components";

import { quoteVast } from "../../api/trainingComputers";
import { errorMessage } from "../../utils/apiError";
import { countryName, flagUrl } from "../../utils/countries.js";
import { formatDuration } from "../../utils/trainingPlan.js";
import {
  gb,
  usd,
  useTrainingComputerStore,
} from "../../stores/useTrainingComputerStore";
import AppButton from "../widgets/AppButton.vue";
import FieldLabel from "../widgets/FieldLabel.vue";

const props = defineProps({
  // The run to price: {preset, subject, effort, picture_count, pins}; null
  // until the dialog knows enough to ask.
  run: { type: Object, default: null },
});

const computer = useTrainingComputerStore();
const quote = ref(null);
const loading = ref(false);
const error = ref("");
let seq = 0;
let timer = null;

const connected = computed(() => Boolean(computer.vast?.connected));
const noPlaces = computed(() => {
  const countries = computer.vast?.countries;
  return Array.isArray(countries) && countries.length === 0;
});
const pick = computed(() => quote.value?.recommendation ?? null);

/**
 * The run's limit and what it fixes on this machine, at its price an hour:
 * "$5.00 · stops after ~10 h", or "8 h · at most ~$4.80".
 */
const limitLine = computed(() => {
  const q = quote.value;
  const price = pick.value?.dph_total;
  if (!q) return "";
  if (q.limit_kind === "time") {
    const hours = q.max_run_hours;
    const most = price > 0 ? ` · at most ~${usd(hours * price)}` : "";
    return `${hours} h${most}`;
  }
  const stops =
    price > 0 ? ` · stops after ~${formatDuration((q.limit_usd / price) * 3600)}` : "";
  return `${usd(q.limit_usd)}${stops}`;
});

/** "99.6%", or "" when the offer carries no reliability. */
const reliabilityPct = computed(() => {
  const r = pick.value?.reliability;
  return Number.isFinite(r) ? `${(r * 100).toFixed(1)}%` : "";
});

/** "RTX 4090 in Germany". */
const machineName = computed(() => {
  const p = pick.value;
  if (!p) return "";
  const where = p.country ? countryName(p.country) : "";
  return where ? `${p.gpu_name} in ${where}` : p.gpu_name;
});

async function refresh() {
  clearTimeout(timer);
  if (!props.run || !connected.value || noPlaces.value) {
    // An answer still on its way is for a run no longer asked about.
    seq += 1;
    quote.value = null;
    error.value = "";
    loading.value = false;
    return;
  }
  const mine = ++seq;
  loading.value = true;
  error.value = "";
  // The last answer was for other terms; say it is asking rather than show it.
  quote.value = null;
  try {
    const answer = await quoteVast(props.run);
    if (mine === seq) quote.value = answer;
  } catch (err) {
    if (mine !== seq) return;
    quote.value = null;
    error.value = errorMessage(err, "Vast.ai could not be asked for a quote.");
  } finally {
    if (mine === seq) loading.value = false;
  }
}

// Start waits for a machine within the terms (the Train dialog reads it).
watch(
  () => quote.value?.recommendation,
  (picked) => {
    computer.quotePicked = Boolean(picked);
  },
  { immediate: true },
);

// Each change of the run or the terms asks again, once typing settles: every
// ask is a search on Vast.ai.
// The terms that change the answer, not the credit, which changes on its own.
const terms = computed(() => {
  const vast = computer.vast ?? {};
  return JSON.stringify([
    vast.countries,
    vast.preference,
    vast.limit_kind,
    vast.limit_usd,
    vast.max_run_hours,
  ]);
});

watch(
  () => [JSON.stringify(props.run), connected.value, terms.value],
  () => {
    clearTimeout(timer);
    timer = setTimeout(refresh, 600);
  },
  { immediate: true },
);

onBeforeUnmount(() => clearTimeout(timer));

function openSettings() {
  computer.vastDialogOpen = true;
}
</script>

<style scoped>
.rq {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

/* The quote: a card in the accent's frame, the one thing in the dialog that
   names money. */
.rq-card {
  display: grid;
  grid-template-columns: auto 1fr auto;
  align-items: center;
  gap: var(--space-3) var(--space-4);
  padding: var(--space-4);
  border: 1px solid rgb(var(--v-theme-accent));
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
}

.rq-card--plain {
  display: flex;
  justify-content: space-between;
  border-color: rgb(var(--v-theme-border));
}

.rq-icon {
  align-self: start;
}

.rq-head {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.rq-big {
  font-size: var(--text-md);
  font-weight: var(--weight-semibold);
}

.rq-flag {
  width: 20px;
  height: 15px;
  margin-right: var(--space-3);
  vertical-align: -2px;
  box-shadow: 0 0 0 1px rgba(var(--v-theme-on-surface), 0.2);
  object-fit: cover;
}

.rq-sub,
.rq-note,
.rq-details {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.rq-kv {
  grid-column: 2 / 4;
  display: flex;
  gap: var(--space-6);
  margin: 0;
}

.rq-kv dt {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.rq-kv dd {
  margin: 0;
  font-size: var(--text-base);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
}

.rq-note {
  margin: 0;
}

.rq-details summary {
  cursor: pointer;
}

.rq-details ul {
  margin: var(--space-2) 0 0;
  padding-left: var(--space-5);
}
</style>
