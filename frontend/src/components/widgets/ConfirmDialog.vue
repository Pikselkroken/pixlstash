<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { VCheckbox, VIcon } from "vuetify/components";

import {
  activeConfirm,
  registerConfirmHost,
  resolveConfirm,
  unregisterConfirmHost,
} from "../../composables/useConfirm";
import AppButton from "./AppButton.vue";
import AppDialog from "./AppDialog.vue";
import LossBlock from "./LossBlock.vue";
import OptionRows from "./OptionRows.vue";

const primaryButton = ref(null);
const dontShowAgain = ref(false);
const choice = ref(null);
// What the answer would do: the picked choice, or the request itself.
const answer = computed(() => {
  const options = activeConfirm.value?.options;
  return options?.choices.find((c) => c.id === choice.value) ?? options;
});
let returnFocusTarget = null;

watch(
  () => activeConfirm.value?.id,
  async (id) => {
    if (!id) return;
    dontShowAgain.value = false;
    choice.value = activeConfirm.value.options.choice;
    returnFocusTarget =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    await nextTick();
    primaryButton.value?.focus?.();
  },
);

async function settle(result) {
  if (!activeConfirm.value) return;
  const target = returnFocusTarget;
  returnFocusTarget = null;
  resolveConfirm(result, dontShowAgain.value, choice.value);
  await nextTick();
  target?.focus?.();
}

onMounted(registerConfirmHost);
onBeforeUnmount(unregisterConfirmHost);
</script>

<template>
  <AppDialog
    :open="Boolean(activeConfirm)"
    :title="activeConfirm?.options.title ?? ''"
    @close="settle(false)"
    @accept="settle(true)"
  >
    <LossBlock
      v-if="activeConfirm?.options.loss"
      v-bind="activeConfirm.options.loss"
    />
    <OptionRows
      v-if="activeConfirm?.options.choices.length"
      v-model="choice"
      :options="activeConfirm.options.choices"
      :aria-label="activeConfirm.options.title"
    />
    <div class="confirm-dialog__messages">
      <p class="confirm-dialog__message" aria-live="polite">
        {{ answer?.message }}
      </p>
      <!-- Unseen, so the longest message sets the height and picking another
           choice does not move the buttons. -->
      <p
        v-for="option in activeConfirm?.options.choices"
        :key="option.id"
        class="confirm-dialog__message confirm-dialog__message--unseen"
        aria-hidden="true"
      >
        {{ option.message }}
      </p>
    </div>
    <p v-if="activeConfirm?.options.warning" class="confirm-dialog__warning">
      <v-icon size="18" aria-hidden="true">mdi-link-variant-off</v-icon>
      <span>{{ activeConfirm.options.warning }}</span>
    </p>

    <template #footer>
      <v-checkbox
        v-if="activeConfirm?.options.onDontShowAgain"
        v-model="dontShowAgain"
        :label="activeConfirm.options.dontShowAgainLabel"
        density="compact"
        hide-details
        class="confirm-dialog__dont-show"
      />
      <AppButton
        variant="secondary"
        key-hint="esc"
        @click="settle(false)"
      >
        {{ activeConfirm?.options.cancelLabel ?? "Cancel" }}
      </AppButton>
      <AppButton
        ref="primaryButton"
        :variant="answer?.danger ? 'danger' : 'primary'"
        key-hint="enter"
        @click="settle(true)"
      >
        {{ activeConfirm?.options.confirmLabel ?? "Confirm" }}
      </AppButton>
    </template>
  </AppDialog>
</template>

<style scoped>
.confirm-dialog__messages {
  display: grid;
}

.confirm-dialog__message {
  grid-area: 1 / 1;
  margin: 0;
  max-width: 70ch;
  font-size: var(--text-base);
  line-height: var(--leading-body);
}

.confirm-dialog__message--unseen {
  visibility: hidden;
}

.confirm-dialog__warning {
  display: flex;
  align-items: flex-start;
  gap: var(--space-3);
  margin: 0;
  padding: var(--space-3) var(--space-4);
  border: 1px solid rgb(var(--v-theme-surface-warning));
  border-radius: var(--radius-md);
  color: rgb(var(--v-theme-on-surface));
  background: rgba(var(--v-theme-warning), 0.1);
  font-size: var(--text-sm);
  line-height: var(--leading-body);
}

/* Same footer shape as SnapshotsWithDeletedDialog: checkbox left, actions right. */
.confirm-dialog__dont-show {
  margin-right: auto;
}

.confirm-dialog__dont-show :deep(.v-label) {
  font-size: var(--text-sm);
}
</style>
