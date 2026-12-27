<script setup>
// Settings › Libraries: take the open library down to 2.0.4, so that release
// opens it again. Every build after 2.0.4 offers it (`GET /version`'s
// `downgrade_to`). The server closes the library and keeps it closed, so the
// "done" dialog stays up: nothing behind it works any more.
import { onMounted, ref } from "vue";
import {
  downgradeActiveLibrary,
  fetchDowngradeTarget,
} from "../../api/libraries";
import { useConfirm } from "../../composables/useConfirm";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { errorMessage } from "../../utils/apiError";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import SettingsSection from "./SettingsSection.vue";

const { confirm } = useConfirm();
const noticeStore = useNoticeStore();
// The release to go back to; "" hides the section.
const version = ref("");
const busy = ref(false);
const done = ref(false);
// The file name of the copy taken before the downgrade.
const backupName = ref("");

onMounted(async () => {
  try {
    version.value = await fetchDowngradeTarget();
  } catch (err) {
    // No section is the safe answer: the downgrade is never offered blind.
    console.warn("Could not read the downgrade target from /version", err);
  }
});

async function downgrade() {
  const ok = await confirm({
    title: `Downgrade your library to v${version.value}?`,
    message:
      `PixlStash v${version.value} will be able to open this library again. ` +
      `Anything made with features newer than v${version.value} is removed ` +
      "from it. A copy of the library as it is now is kept beside it.",
    confirmLabel: "Downgrade",
  });
  if (!ok) return;
  busy.value = true;
  try {
    const result = await downgradeActiveLibrary();
    backupName.value = String(result?.backup ?? "").split(/[\\/]/).pop();
    done.value = true;
  } catch (err) {
    noticeStore.error(errorMessage(err, "The downgrade failed."));
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <SettingsSection
    v-if="version"
    :title="`Go back to v${version}`"
    :desc="`PixlStash v${version} cannot open a library that a newer version has opened. Downgrading the open library lets v${version} open it again.`"
  >
    <AppButton
      size="sm"
      variant="danger"
      icon-left="history"
      :loading="busy"
      data-testid="settings-downgrade"
      @click="downgrade"
    >
      Downgrade to v{{ version }}
    </AppButton>
  </SettingsSection>
  <!-- No way out on purpose: the library is closed until PixlStash restarts. -->
  <AppDialog
    :open="done"
    persistent
    size="sm"
    :title="`Ready for v${version}`"
    data-testid="settings-downgrade-done"
  >
    <p class="downgrade-done">
      Your library is ready. Now quit PixlStash, and then start PixlStash
      v{{ version }}.
    </p>
    <p v-if="backupName" class="downgrade-backup">
      The library from before is saved beside it as {{ backupName }}.
    </p>
  </AppDialog>
</template>

<style scoped>
.downgrade-done {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-body);
}

.downgrade-backup {
  margin: var(--space-3) 0 0;
  font-size: var(--text-sm);
  line-height: var(--leading-body);
  overflow-wrap: anywhere;
}
</style>
