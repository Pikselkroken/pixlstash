<template>
  <AppDialog
    :open="open"
    :title="stepTitle ? `Finish: ${stepTitle}` : 'Finish'"
    :subtitle="pictureIds.length === 1 ? 'One take' : `${pictureIds.length} takes`"
    size="sm"
    @close="emit('close')"
  >
    <AppSelect
      v-model="stepName"
      label="Step"
      :options="stepOptions"
      data-testid="studio-finish-step"
    />
    <p v-if="loadError && !isSkinStep" class="studio-finish__note" role="alert">{{ loadError }}</p>
    <SkinDetailFinishStep
      v-else-if="isSkinStep"
      :picture-ids="pictureIds"
      @change="skinPeople = $event"
    />
    <PluginParametersUI
      v-else-if="step"
      v-model="parameters"
      :plugin="step"
      data-testid="studio-finish-parameters"
    />
    <p v-else class="studio-finish__note">…</p>
    <p class="studio-finish__note">
      Each finished take is filed beside the one it came from; the original stays.
    </p>
    <template #footer>
      <AppButton variant="ghost" @click="emit('close')">Cancel</AppButton>
      <AppButton
        variant="primary"
        icon-left="auto-fix"
        :loading="running"
        :disabled="!canRun || !pictureIds.length"
        data-testid="studio-finish-run"
        @click="finish"
        >Finish</AppButton
      >
    </template>
  </AppDialog>
</template>

<script setup>
/**
 * The Studio's finishing step on the selected takes (a take's menu, Finish…):
 * a picture plugin run on each take, its output filed as a take beside the one
 * it came from. The step and its settings are the plugin's own, so it reads
 * and runs exactly as it does from Filters on any picture.
 */
import { computed, ref, watch } from "vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppSelect from "../widgets/AppSelect.vue";
import PluginParametersUI from "../widgets/PluginParametersUI.vue";
import SkinDetailFinishStep from "../skinDetail/SkinDetailFinishStep.vue";
import { listPicturePlugins, runPicturePlugin } from "../../api/pictures";
import { fileFinishedTakes } from "../../api/studio";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { errorMessage } from "../../utils/apiError";

/**
 * The picture plugins a take is finished with, first step first. `skin_detail`
 * is the Skin detail step (its people come from the step, not a plugin list).
 */
const FINISHING_STEPS = ["saturation_match", "skin_detail"];
const SKIN_STEP = "skin_detail";

const props = defineProps({
  open: { type: Boolean, default: false },
  sceneId: { type: Number, required: true },
  pictureIds: { type: Array, default: () => [] },
});

const emit = defineEmits(["close", "finished"]);
const noticeStore = useNoticeStore();

const plugins = ref(null);
const loadError = ref("");
const parameters = ref({});
const running = ref(false);
const stepName = ref(FINISHING_STEPS[0]);
// The Skin detail step's `people` parameter, as the step reports it.
const skinPeople = ref(null);

const step = computed(
  () => plugins.value?.find((p) => p.name === stepName.value) ?? null,
);
const isSkinStep = computed(() => stepName.value === SKIN_STEP);
const stepTitle = computed(() =>
  isSkinStep.value ? "Skin detail" : (step.value?.display_name ?? ""),
);
const stepOptions = computed(() => [
  { label: step.value?.display_name || "Saturation match", value: FINISHING_STEPS[0] },
  { label: "Skin detail", value: SKIN_STEP },
]);
const canRun = computed(() =>
  isSkinStep.value ? !!skinPeople.value : !!step.value,
);

watch(
  () => props.open,
  async (open) => {
    if (!open || plugins.value) return;
    try {
      plugins.value = (await listPicturePlugins())?.plugins ?? [];
      loadError.value = step.value
        ? ""
        : "The saturation match filter isn't installed here.";
      // Only the saturation step needs the plugin list; Skin detail runs anyway.
      if (!step.value) stepName.value = SKIN_STEP;
    } catch (e) {
      loadError.value = `Couldn't read the filters. ${errorMessage(e, "Please try again.")}`;
    }
  },
  { immediate: true },
);

async function finish() {
  const ids = [...props.pictureIds];
  running.value = true;
  try {
    const answer = await runPicturePlugin(isSkinStep.value ? SKIN_STEP : step.value.name, {
      picture_ids: ids,
      parameters: isSkinStep.value ? { people: JSON.stringify(skinPeople.value ?? {}) } : parameters.value,
      stack: true,
    });
    // A take the filter failed on comes back as itself too, which says nothing
    // about its colour: it is reported, and the others are filed.
    const errors = answer?.errors ?? [];
    const failed = new Set(errors.map((e) => e?.index));
    const outputs = (answer?.output_picture_ids ?? []).map((pictureId, i) => ({
      picture_id: failed.has(i) ? null : pictureId,
      from_picture_id: ids[i],
    }));
    if (errors.length) {
      const why = errors[0]?.details?.error || errors[0]?.message || "";
      console.warn("The finishing step failed on some takes", props.sceneId, ids, errors);
      noticeStore.error(
        `Couldn't finish ${failed.size === 1 ? "one take" : `${failed.size} takes`}. ${why}`.trim(),
        { key: "studio-finish-failed" },
      );
    }
    // What a step that worked left out: said once, and the take is still finished.
    for (const notice of answer?.notices ?? []) {
      const text = String(notice?.message || "").trim();
      if (text) noticeStore.info(text, { key: `studio-finish-notice:${text}` });
    }
    // A take the step leaves as it was comes back as itself: nothing to file.
    const takes = outputs.filter((t) => t.picture_id != null && t.picture_id !== t.from_picture_id);
    if (!takes.length) {
      if (!errors.length) {
        const one = ids.length === 1;
        // Skin detail already on a take is left out, not drawn twice (asked for in the Edit tab).
        const text = isSkinStep.value
          ? one
            ? "Nothing new to draw: this take already has that skin detail, or no face could be drawn. It stays as it is."
            : "Nothing new to draw: these takes already have that skin detail, or no face could be drawn. They stay as they are."
          : one
            ? "Nobody in this take is more colourful than the room: it stays as it is."
            : "Nobody in these takes is more colourful than the room: they stay as they are.";
        noticeStore.info(text, { key: "studio-finish" });
      }
      emit("close");
      return;
    }
    const scene = await fileFinishedTakes(props.sceneId, takes);
    emit("finished", { scene, pictureIds: takes.map((t) => t.picture_id) });
  } catch (e) {
    console.warn("Couldn't finish the takes", props.sceneId, ids, e);
    noticeStore.error(`Couldn't finish the takes. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-finish",
    });
  } finally {
    running.value = false;
  }
}
</script>

<style scoped>
.studio-finish__note {
  margin: var(--space-3) 0 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  opacity: var(--opacity-text-secondary);
}
</style>
