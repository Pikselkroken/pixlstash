<template>
  <!-- Vast.ai's one dialog (#4581): connect once with a key, then the terms
       PixlStash rents on. Opened from the Models sidebar's slot and from the
       Train dialog's quote. Mounted once, beside the sidebar. -->
  <AppDialog
    :open="store.vastDialogOpen"
    title="Vast.ai"
    :subtitle="connected ? connectedLine : 'Rent a GPU by the hour'"
    size="md"
    @close="close"
    @accept="connected ? save() : connect()"
  >
    <template v-if="!connected">
      <p class="vsd-lead">
        PixlStash rents one GPU for each run and stops it when the run ends.
        Vast.ai bills its own account, which you pay into before you start.
      </p>
      <ol class="vsd-steps">
        <li>
          New to Vast.ai?
          <a
            class="vsd-link"
            :href="vast?.referral_url"
            target="_blank"
            rel="noopener noreferrer"
            data-testid="vast-referral"
            >Sign up through PixlStash's link
            <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
          >
          and add credit.
          <span class="vsd-muted"
            >PixlStash gets a commission if you sign up through its link. You
            pay the same price.</span
          >
        </li>
        <li>
          Make an API key on the
          <a
            class="vsd-link"
            :href="vast?.keys_url"
            target="_blank"
            rel="noopener noreferrer"
            >Keys page
            <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
          >. A restricted key that can only rent and manage instances is enough.
        </li>
        <li>Paste it here. It stays on this PixlStash server and is never shown again.</li>
      </ol>
      <AppInput
        v-model="apiKey"
        type="password"
        label="API key"
        mono
        autofocus
        :error="error"
        data-testid="vast-key"
      />
    </template>

    <template v-else>
      <p v-if="vast?.balance_error" class="vsd-bad" role="alert">
        {{ vast.balance_error }}
      </p>

      <div class="vsd-field">
        <FieldLabel>Where the machine may be</FieldLabel>
        <Segmented
          v-model="where"
          full
          :options="WHERE_OPTIONS"
          aria-label="Where the machine may be"
        />
        <CountryMultiSelect
          v-if="where === 'countries'"
          v-model="chosenCodes"
          data-testid="vast-countries"
        />
        <span class="vsd-hint">{{ whereHint }}</span>
      </div>

      <div class="vsd-field">
        <FieldLabel>Machine preference</FieldLabel>
        <Segmented
          v-model="preference"
          full
          :options="PREFERENCE_OPTIONS"
          aria-label="Machine preference"
        />
        <span class="vsd-hint">{{ PREFERENCE_HINTS[preference] }}</span>
      </div>

      <div class="vsd-field">
        <AppInput
          v-model="limitText"
          type="number"
          label="Spending limit per run, in US dollars"
          min="0.01"
          max="1000"
          data-testid="vast-limit"
        />
        <span class="vsd-hint"
          >PixlStash never picks a machine whose estimate for the run (GPU time
          and data transfer) is over this, and never raises it for you. Storage
          while results wait is shown apart.</span
        >
      </div>

      <div class="vsd-field">
        <FieldLabel>Shut down without PixlStash after</FieldLabel>
        <Segmented
          v-model="idleTimeout"
          full
          :options="TIMEOUT_OPTIONS"
          aria-label="Shut down without PixlStash after"
          data-testid="vast-timeout"
        />
        <span class="vsd-hint">{{ timeoutHint }}</span>
      </div>

      <p v-if="error" class="vsd-bad" role="alert">{{ error }}</p>
    </template>

    <template #footer>
      <AppButton
        v-if="connected"
        variant="ghost"
        data-testid="vast-disconnect"
        :disabled="busy"
        @click="disconnect"
        >Disconnect</AppButton
      >
      <span class="vsd-sp"></span>
      <AppButton variant="ghost" @click="close">Cancel</AppButton>
      <AppButton
        v-if="!connected"
        variant="primary"
        :disabled="busy || !apiKey.trim()"
        data-testid="vast-connect"
        @click="connect"
        >Connect</AppButton
      >
      <AppButton
        v-else
        variant="primary"
        :disabled="busy || Boolean(termsProblem)"
        data-testid="vast-save"
        @click="save"
        >Save</AppButton
      >
    </template>
  </AppDialog>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import { VIcon } from "vuetify/components";

import { errorMessage } from "../../utils/apiError";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { usd, useTrainingComputerStore } from "../../stores/useTrainingComputerStore";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";
import FieldLabel from "../widgets/FieldLabel.vue";
import CountryMultiSelect from "../widgets/CountryMultiSelect.vue";
import Segmented from "../widgets/Segmented.vue";
import { EU_CODES } from "../../utils/countries.js";

const EU = EU_CODES;

const WHERE_OPTIONS = [
  { id: "eu", label: "The EU" },
  { id: "countries", label: "Countries I choose" },
  { id: "anywhere", label: "Anywhere" },
];

const PREFERENCE_OPTIONS = [
  { id: "cheapest", label: "Cheapest" },
  { id: "balanced", label: "Balanced" },
  { id: "fastest", label: "Fastest" },
];

const PREFERENCE_HINTS = {
  cheapest: "The lowest estimated cost for the whole run.",
  balanced:
    "The cheapest, unless a machine at most 10% dearer finishes at least 15% sooner.",
  fastest: "The quickest finish that stays within your limit.",
};

// Minutes, as the server stores them; "never" is null there.
const TIMEOUT_OPTIONS = [
  { id: "30", label: "30 min" },
  { id: "120", label: "2 h" },
  { id: "240", label: "4 h" },
  { id: "480", label: "8 h" },
  { id: "never", label: "Never" },
];

const store = useTrainingComputerStore();
const vast = computed(() => store.vast);
const connected = computed(() => Boolean(vast.value?.connected));

const apiKey = ref("");
// null until the owner picks: nothing is rented before they do.
const where = ref(null);
const chosenCodes = ref([]);
const preference = ref("balanced");
const limitText = ref("5");
const idleTimeout = ref("120");
const error = ref("");
const busy = ref(false);

const connectedLine = computed(() => {
  const credit = usd(vast.value?.balance_usd);
  return credit ? `Connected · ${credit} credit` : "Connected";
});


/** Why the terms cannot be saved, or "". */
const termsProblem = computed(() => {
  if (!where.value) return "Choose where the machine may be.";
  if (where.value === "countries") {
    if (!chosenCodes.value.length) return "Choose at least one country.";
  }
  const limit = Number(limitText.value);
  if (!(limit > 0 && limit <= 1000)) {
    return "The limit must be more than $0 and at most $1000.";
  }
  return "";
});

const timeoutHint = computed(() =>
  idleTimeout.value === "never"
    ? "If this computer sleeps or switches off mid-run, the machine keeps running, and billing, until PixlStash starts again."
    : "If this computer stops talking to the machine for this long (it sleeps, or the run hangs), the machine destroys itself. A run that ends normally is destroyed at once.",
);

const whereHint = computed(() => {
  if (where.value === "anywhere") {
    return "Any country with a verified datacenter. Your pictures go there for the run.";
  }
  if (where.value === "eu") return "Verified datacenters in the 27 EU countries.";
  if (!where.value) return "Nothing is rented until you choose.";
  return chosenCodes.value.length
    ? `${chosenCodes.value.length} ${chosenCodes.value.length === 1 ? "country" : "countries"} chosen.`
    : "Choose at least one country.";
});

/** The dialog opens on what is saved. */
watch(
  () => store.vastDialogOpen,
  (isOpen) => {
    if (!isOpen) return;
    apiKey.value = "";
    error.value = "";
    const saved = vast.value ?? {};
    const countries = saved.countries;
    if (countries === null) where.value = "anywhere";
    else if (!countries?.length) where.value = null;
    else if (
      countries.length === EU.length &&
      EU.every((c) => countries.includes(c))
    ) {
      where.value = "eu";
    } else where.value = "countries";
    chosenCodes.value = where.value === "countries" ? [...countries] : [];
    preference.value = saved.preference ?? "balanced";
    limitText.value = String(saved.limit_usd ?? 5);
    idleTimeout.value =
      saved.idle_timeout_minutes === null
        ? "never"
        : String(saved.idle_timeout_minutes ?? 120);
  },
  { immediate: true },
);

function close() {
  store.vastDialogOpen = false;
}

async function connect() {
  const key = apiKey.value.trim();
  if (!key || busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    await store.connect(key);
    apiKey.value = "";
  } catch (err) {
    error.value = errorMessage(err, "Vast.ai could not be connected.");
  } finally {
    busy.value = false;
  }
}

async function save() {
  if (busy.value || termsProblem.value) return;
  busy.value = true;
  error.value = "";
  const countries =
    where.value === "anywhere"
      ? null
      : where.value === "eu"
        ? EU
        : chosenCodes.value;
  try {
    await store.saveTerms({
      countries,
      preference: preference.value,
      limit_usd: Number(limitText.value),
      idle_timeout_minutes:
        idleTimeout.value === "never" ? null : Number(idleTimeout.value),
    });
    close();
  } catch (err) {
    error.value = errorMessage(err, "The Vast.ai settings could not be saved.");
  } finally {
    busy.value = false;
  }
}

async function disconnect() {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    await store.disconnect();
    useNoticeStore().push({
      level: "info",
      text: "Vast.ai is disconnected. Its key is deleted from this server.",
    });
  } catch (err) {
    error.value = errorMessage(err, "Vast.ai could not be disconnected.");
  } finally {
    busy.value = false;
  }
}
</script>

<style scoped>
.vsd-lead {
  margin: 0 0 var(--space-4);
  font-size: var(--text-sm);
}

.vsd-steps {
  margin: 0 0 var(--space-5);
  padding-left: var(--space-5);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  font-size: var(--text-sm);
}

.vsd-muted {
  display: block;
  font-size: var(--text-2xs);
  opacity: var(--opacity-text-secondary);
}

.vsd-link {
  color: inherit;
  text-decoration: underline;
}

.vsd-field {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin-bottom: var(--space-5);
}

.vsd-hint {
  font-size: var(--text-xs);
  opacity: var(--opacity-text-secondary);
}

.vsd-bad {
  margin: 0 0 var(--space-4);
  font-size: var(--text-sm);
  color: rgb(var(--v-theme-surface-error));
}

.vsd-sp {
  flex: 1;
}
</style>
