<script setup>
// Dev and rc builds only: take the open library down to the last release, so
// that release opens it again. The server closes the library and keeps it
// closed, so the "done" dialog stays up: nothing behind it works any more.
import { ref } from "vue";
import { downgradeActiveLibrary } from "../api/libraries";
import { useConfirm } from "../composables/useConfirm";
import { useNoticeStore } from "../stores/useNoticeStore";
import { errorMessage } from "../utils/apiError";
import AppBarButton from "./widgets/AppBarButton.vue";
import AppDialog from "./widgets/AppDialog.vue";

const props = defineProps({
  // The release to go back to, from `GET /version`'s `downgrade_to`.
  version: { type: String, required: true },
});

const { confirm } = useConfirm();
const noticeStore = useNoticeStore();
const busy = ref(false);
const done = ref(false);
// The file name of the copy taken before the downgrade.
const backupName = ref("");

async function downgrade() {
  const ok = await confirm({
    title: `Downgrade your library to v${props.version}?`,
    message:
      `PixlStash v${props.version} will be able to open this library again. ` +
      `Anything made with features newer than v${props.version} is removed ` +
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
  <!-- Icon only at every width: at 1281px, just above the fold, the bar has no
       room for a label (titlebar-narrow.spec.js). The tooltip is its name. -->
  <AppBarButton
    icon="history"
    :icon-size="18"
    :tooltip="`Downgrade your library to v${version}`"
    :loading="busy"
    data-testid="titlebar-downgrade"
    @click="downgrade"
  />
  <!-- No way out on purpose: the library is closed until PixlStash restarts. -->
  <AppDialog
    :open="done"
    persistent
    size="sm"
    :title="`Ready for v${version}`"
    data-testid="titlebar-downgrade-done"
  >
    <p class="titlebar-downgrade-done">
      Your library is ready. Now quit PixlStash, and then start PixlStash
      v{{ version }}.
    </p>
    <p v-if="backupName" class="titlebar-downgrade-backup">
      The library from before is saved beside it as {{ backupName }}.
    </p>
  </AppDialog>
</template>

<style scoped>
.titlebar-downgrade-done {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-body);
}

.titlebar-downgrade-backup {
  margin: var(--space-3) 0 0;
  font-size: var(--text-sm);
  line-height: var(--leading-body);
  overflow-wrap: anywhere;
}
</style>
