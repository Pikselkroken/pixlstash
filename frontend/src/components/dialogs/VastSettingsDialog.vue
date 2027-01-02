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
      <!-- The connect step asks first: a new user cannot reach the key
           field without passing the sign-up card and its logo. Each card's
           own button is the answer, so the cards are not a radio group. -->
      <template v-if="!door">
        <div class="vsd-doors">
          <section class="vsd-door" aria-labelledby="vsd-door-new">
            <VastAiLogo class="vsd-logo" />
            <h3 id="vsd-door-new" class="vsd-door-title">I am new to Vast.ai</h3>
            <span class="vsd-hint"
              >Make an account and add credit. Then come back for the key.</span
            >
            <AppButton
              variant="primary"
              :href="vast?.referral_url"
              target="_blank"
              rel="noopener noreferrer"
              data-testid="vast-referral"
              @click="door = 'new'"
              >Create a Vast.ai account
              <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></AppButton
            >
          </section>
          <section class="vsd-door" aria-labelledby="vsd-door-key">
            <v-icon class="vsd-door-icon" aria-hidden="true">mdi-key</v-icon>
            <h3 id="vsd-door-key" class="vsd-door-title">I have an account</h3>
            <span class="vsd-hint">Paste an API key from your Vast.ai Keys page.</span>
            <AppButton data-testid="vast-have-account" @click="door = 'key'"
              >Use my API key</AppButton
            >
          </section>
        </div>
        <span class="vsd-muted"
          >PixlStash gets a commission if you sign up through its link. You pay
          the same price.</span
        >
      </template>

      <template v-else>
        <p v-if="door === 'new'" class="vsd-lead" data-testid="vast-signup-opened">
          The sign-up page opened in your browser. When you have added credit,
          make a key on the
          <a
            class="vsd-link"
            :href="vast?.keys_url"
            target="_blank"
            rel="noopener noreferrer"
            >Keys page
            <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
          >
          and paste it here.
        </p>
        <template v-else>
          <p class="vsd-lead">
            New to Vast.ai?
            <a
              class="vsd-link"
              :href="vast?.referral_url"
              target="_blank"
              rel="noopener noreferrer"
              data-testid="vast-referral"
              @click="door = 'new'"
              >Create an account
              <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
            >
            <span class="vsd-muted"
              >PixlStash gets a commission if you sign up through its link. You
              pay the same price.</span
            >
          </p>
          <ol class="vsd-steps">
            <li>
              Make an API key on the
              <a
                class="vsd-link"
                :href="vast?.keys_url"
                target="_blank"
                rel="noopener noreferrer"
                >Keys page
                <v-icon size="x-small" aria-hidden="true">mdi-open-in-new</v-icon></a
              >. A restricted key that can only rent and manage instances is
              enough.
            </li>
            <li>
              Paste it here. It stays on this PixlStash server and is never shown
              again.
            </li>
          </ol>
        </template>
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
        <FieldLabel>Limit each run by</FieldLabel>
        <Segmented
          v-model="limitKind"
          full
          :options="LIMIT_KIND_OPTIONS"
          aria-label="Limit each run by"
          data-testid="vast-limit-kind"
        />
        <AppInput
          v-if="limitKind === 'cost'"
          v-model="limitText"
          type="number"
          label="Spending limit per run, in US dollars"
          min="0.01"
          max="1000"
          data-testid="vast-limit"
        />
        <Segmented
          v-else
          v-model="maxHours"
          full
          :options="HOURS_OPTIONS"
          aria-label="Longest a run may take"
          data-testid="vast-max-hours"
        />
        <span class="vsd-hint">{{
          limitKind === "cost"
            ? "PixlStash only picks a machine whose estimate (GPU time and data transfer) is within this, and the machine stops itself once it has used the GPU time the limit pays for. Storage while results wait is shown apart."
            : "PixlStash only picks a machine estimated to finish in this time, and the machine stops itself when it is up, keeping what it saved. The quote shows the most that can cost."
        }}</span>
      </div>

      <div class="vsd-field">
        <!-- Saved the moment it is flipped: a switch reads as done. -->
        <v-switch
          :model-value="sendHfToken"
          :disabled="hfSaving"
          label="Let rented machines use my HuggingFace token"
          color="primary"
          density="compact"
          hide-details
          data-testid="vast-send-hf-token"
          @update:model-value="setSendHfToken"
        />
        <span class="vsd-hint"
          >Only for a model whose licence you accepted. The machine is someone
          else's computer for the run, so use a read-only token. It keeps the
          token until PixlStash destroys it, up to 7 days if it stopped to keep
          your results; you can revoke the token on HuggingFace any time.</span
        >
      </div>

      <div class="vsd-field">
        <FieldLabel>Stop the machine when PixlStash is away for</FieldLabel>
        <Segmented
          v-model="idleTimeout"
          full
          :options="TIMEOUT_OPTIONS"
          aria-label="Stop the machine when PixlStash is away for"
          data-testid="vast-timeout"
        />
        <span class="vsd-hint">{{ timeoutHint }}</span>
      </div>

      <p v-if="error" class="vsd-bad" role="alert">{{ error }}</p>
      <p v-else-if="termsProblem" class="vsd-hint" data-testid="vast-terms-problem">
        {{ termsProblem }}
      </p>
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
        v-if="!connected && door"
        variant="primary"
        :disabled="busy || !apiKey.trim()"
        data-testid="vast-connect"
        @click="connect"
        >Connect</AppButton
      >
      <AppButton
        v-else-if="connected"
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
import { VIcon, VSwitch } from "vuetify/components";

import { errorMessage } from "../../utils/apiError";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { usd, useTrainingComputerStore } from "../../stores/useTrainingComputerStore";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";
import FieldLabel from "../widgets/FieldLabel.vue";
import CountryMultiSelect from "../widgets/CountryMultiSelect.vue";
import Segmented from "../widgets/Segmented.vue";
import VastAiLogo from "../widgets/VastAiLogo.vue";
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

const LIMIT_KIND_OPTIONS = [
  { id: "cost", label: "Cost" },
  { id: "time", label: "Time" },
];

const HOURS_OPTIONS = [1, 2, 4, 8, 12, 24].map((h) => ({ id: String(h), label: `${h} h` }));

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

// The connect step's answer: null asks, "new" after the sign-up link,
// "key" for an existing account.
const door = ref(null);
const apiKey = ref("");
// null until the owner picks: nothing is rented before they do.
const where = ref(null);
const chosenCodes = ref([]);
const preference = ref("balanced");
const limitText = ref("5");
const idleTimeout = ref("120");
const limitKind = ref("cost");
const sendHfToken = ref(false);
const hfSaving = ref(false);
const maxHours = ref("8");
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
  if (limitKind.value === "cost" && !(limit > 0 && limit <= 1000)) {
    return "The limit must be more than $0 and at most $1000.";
  }
  return "";
});

const timeoutHint = computed(() =>
  idleTimeout.value === "never"
    ? "Training goes on without this computer. A finished run's machine keeps running, and billing, until PixlStash comes back to collect it; the run's limit still stops it."
    : "Training goes on without this computer. Once the run has ended, the machine waits this long for PixlStash, then stops and keeps the results on its disk, costing only storage until PixlStash collects them.",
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
  // Again when a key is connected with the dialog open: the new connection's
  // terms, never the last one's.
  () => [store.vastDialogOpen, connected.value],
  ([isOpen], previous) => {
    if (!isOpen) return;
    if (previous && previous[0] && previous[1] === connected.value) return;
    apiKey.value = "";
    error.value = "";
    door.value = null;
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
    limitKind.value = saved.limit_kind ?? "cost";
    sendHfToken.value = Boolean(saved.send_hf_token);
    maxHours.value = String(saved.max_run_hours ?? 8);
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
      limit_kind: limitKind.value,
      max_run_hours: Number(maxHours.value),
      ...(limitKind.value === "cost" ? { limit_usd: Number(limitText.value) } : {}),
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

async function setSendHfToken(value) {
  const next = Boolean(value);
  sendHfToken.value = next;
  hfSaving.value = true;
  error.value = "";
  try {
    await store.saveTerms({ send_hf_token: next });
  } catch (err) {
    sendHfToken.value = !next;
    error.value = errorMessage(err, "That setting could not be saved.");
  } finally {
    hfSaving.value = false;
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

.vsd-doors {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-4);
  margin-bottom: var(--space-4);
}

.vsd-door {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-5);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
}

.vsd-door .app-btn {
  align-self: flex-start;
  margin-top: auto;
}

.vsd-logo {
  height: var(--space-6);
  width: auto;
  align-self: flex-start;
}

/* The key card's icon stands where the logo stands, at the logo's height. */
.vsd-door .vsd-door-icon {
  width: var(--space-6);
  height: var(--space-6);
  font-size: var(--space-6);
  opacity: var(--opacity-text-secondary);
}

.vsd-door-title {
  margin: 0;
  font-size: var(--text-md);
  font-weight: var(--weight-semibold);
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
