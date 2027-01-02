<script setup>
import { nextTick, ref, watch } from "vue";
import {
  createProject,
  updateProject,
  deleteProject as deleteProjectRequest,
} from "../../api/projects";
import { useConfirm } from "../../composables/useConfirm";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import AppDialog from "../widgets/AppDialog.vue";
import AppButton from "../widgets/AppButton.vue";
import AppInput from "../widgets/AppInput.vue";
import AppTextarea from "../widgets/AppTextarea.vue";
import { errorDetail } from "../../utils/apiError";

import { API_BASE_URL } from "../../utils/apiClient";
const props = defineProps({
  open: { type: Boolean, default: false },
  project: { type: Object, default: null },
  backendUrl: { type: String, default: () => API_BASE_URL },
});

const emit = defineEmits(["close", "saved", "deleted"]);

// First adoption of the Phase 2 scaffolds. `useConfirm().confirm()` falls back
// to the native window.confirm until the design pass mounts a ConfirmDialog
// host, so behaviour is identical today; a delete failure now also raises a
// central notice (a no-op on screen until the notice host lands).
const { confirm } = useConfirm();
const noticeStore = useNoticeStore();
const entityLists = useEntityListsStore();

const name = ref("");
const description = ref("");
const saving = ref(false);
const deleting = ref(false);
const error = ref(null);
const nameInputRef = ref(null);

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      name.value = props.project?.name ?? "";
      description.value = props.project?.description ?? "";
      error.value = null;
    }
  },
  { immediate: true },
);

// Focus and select the name field when the dialog opens, as the person
// editor does, so a keyboard user can type the name straight away.
watch(
  () => props.open,
  async (isOpen) => {
    if (isOpen) {
      await nextTick();
      nameInputRef.value?.focus?.();
      nameInputRef.value?.select?.();
    }
  },
);

async function save() {
  if (!name.value.trim()) {
    error.value = "Name is required.";
    return;
  }
  saving.value = true;
  error.value = null;
  try {
    if (props.project?.id) {
      const saved = await updateProject(
        props.project.id,
        {
          name: name.value.trim(),
          description: description.value.trim() || null,
        },
      );
      // Not the whole row: this answer carries no picture count.
      entityLists.noteSaved("projects", saved.id, {
        name: saved.name,
        description: saved.description,
      });
      emit("saved", null);
    } else {
      const created = await createProject(
        {
          name: name.value.trim(),
          description: description.value.trim() || null,
        },
      );
      emit("saved", created?.id ?? null);
    }
  } catch (e) {
    error.value = errorDetail(e) || e.message || "Save failed.";
  } finally {
    saving.value = false;
  }
}

async function deleteProject() {
  if (!props.project?.id) return;
  const confirmed = await confirm({
    title: "Delete this project?",
    message: `“${props.project.name}” goes, with its attachments. Its people, sets and pictures stay in the library.`,
    loss: { count: 1, label: "project" },
    confirmLabel: "Delete",
    danger: true,
  });
  if (!confirmed) return;
  deleting.value = true;
  error.value = null;
  try {
    await deleteProjectRequest(props.project.id);
    emit("deleted", props.project.id);
  } catch (e) {
    error.value = errorDetail(e) || e.message || "Delete failed.";
    noticeStore.error(error.value);
  } finally {
    deleting.value = false;
  }
}
</script>

<template>
  <AppDialog
    :open="open"
    :title="project ? 'Edit project' : 'New project'"
    @close="emit('close')"
  >
    <div class="project-editor-body">
      <AppInput
        ref="nameInputRef"
        v-model="name"
        label="Name *"
        icon="briefcase-outline"
        :disabled="saving"
        @enter="save"
      />
      <AppTextarea
        v-model="description"
        label="Description"
        placeholder="Optional description…"
        :rows="3"
        :disabled="saving"
      />
      <div v-if="error" class="project-editor-error">{{ error }}</div>
    </div>
    <template #footer>
      <AppButton
        v-if="project?.id"
        variant="danger"
        icon-left="delete-outline"
        :disabled="saving || deleting"
        @click="deleteProject"
      >
        Delete
      </AppButton>
      <span class="project-editor-spacer" />
      <AppButton
        variant="secondary"
        :disabled="saving || deleting"
        @click="emit('close')"
      >
        Cancel
      </AppButton>
      <AppButton
        variant="primary"
        icon-left="check"
        :disabled="saving || deleting"
        @click="save"
      >
        Save
      </AppButton>
    </template>
  </AppDialog>
</template>

<style scoped>
.project-editor-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
}

.project-editor-error {
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-surface-error));
}

.project-editor-spacer {
  flex: 1;
}
</style>
