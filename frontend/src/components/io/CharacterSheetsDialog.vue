<template>
  <AppDialog
    :open="open"
    :title="title"
    :subtitle="subtitle"
    fullscreen
    :pad-body="false"
    :persistent="held"
    @close="close"
  >
    <template #header-right>
      <AppSelect
        v-if="step"
        v-model="step.workflowId"
        label="Sheet workflow"
        hide-label
        compact
        :placeholder="step.workflowsPending ? 'Checking workflows…' : 'No sheet workflow'"
        :disabled="!step.workflowOptions.length"
        :options="step.workflowOptions"
      />
      <!-- Opens the operation's page in Workflows, where the owner chooses
           what the select lists. -->
      <AppBarButton
        v-if="step"
        icon="playlist-edit"
        :tooltip="step.chooseLabel"
        data-testid="csd-choose-workflows"
        @click="chooseWorkflows"
      />
    </template>

    <!-- The new-person wizard's first step: the New person dialog's fields. -->
    <div v-if="open && onPersonStep" class="csd-person">
      <div class="csd-person__frame" data-testid="csd-person">
        <CharacterFields
          ref="fields"
          v-model="draft"
          :projects="projects"
          @enter="next"
        />
      </div>
    </div>
    <CharacterSheetStep
      v-else-if="open && (person || item)"
      ref="step"
      :kind="kind"
      :character="person"
      :picture-count="person?.image_count ?? 0"
      :saved="savedFor()"
      :location-draft="locationDraft"
      @cut="onCut"
      @done="onItemDone"
      @faces="openFaces"
    />

    <template #footer>
      <span
        class="csd-lead"
        :class="{ 'csd-lead--warn': step?.footer?.warn }"
        :title="step?.footer?.lead"
        :role="step?.footer?.warn ? 'status' : undefined"
        data-testid="csd-lead"
        ><v-icon v-if="step?.footer?.warn" size="16">mdi-alert-outline</v-icon>
        {{ step?.footer?.lead }}</span
      >
      <p v-if="step?.error || personError" class="csd-bad" role="alert">
        {{ step?.error || personError }}
      </p>
      <!-- Esc and the X keep the draw for later; this drops it. -->
      <AppButton
        :disabled="held"
        tooltip="Stop the sheets still drawing and forget this draw"
        data-testid="csd-cancel"
        @click="cancel"
      >
        Cancel
      </AppButton>
      <!-- Back to the person, while nothing has been drawn that it would lose. -->
      <AppButton
        v-if="canGoBack"
        data-testid="csd-back-person"
        @click="backToPerson"
      >
        Back
      </AppButton>
      <AppButton
        v-if="step?.footer?.back"
        :disabled="!!step?.working"
        @click="step.footer.back.run()"
      >
        {{ step.footer.back.label }}
      </AppButton>
      <AppButton
        v-if="step?.footer?.secondary"
        :disabled="!step.footer.secondary.enabled"
        @click="step.footer.secondary.run()"
      >
        {{ step.footer.secondary.label }}
      </AppButton>
      <AppButton
        v-if="onPersonStep"
        variant="primary"
        :loading="personSaving"
        :disabled="!draft.name.trim()"
        data-testid="csd-next"
        @click="next"
      >
        Next
      </AppButton>
      <AppButton
        v-else
        variant="primary"
        :loading="!!step?.working"
        :disabled="!step?.footer?.primary?.enabled"
        data-testid="csd-primary"
        @click="step.footer.primary.run()"
      >
        {{ step?.footer?.primary?.label || "Draw sheets" }}
      </AppButton>
    </template>
  </AppDialog>
  <FaceClustersDialog
    v-if="!item"
    :open="facesOpen"
    :character="person"
    :return-focus-to="facesOpener"
    @close="onFacesClosed"
  />
</template>

<script setup>
/**
 * The person's context menu "Generate character sheets…": the Sheets step of
 * a training set's build screen (CharacterSheetStep) on its own, so sheets
 * are drawn, picked and cut into pictures on the person without making a set.
 * The step owns the work; this dialog only hosts it and its footer, as
 * views/TrainingSetBuild.vue does.
 *
 * Closing mid-draw keeps the step's `snapshot` per person, so reopening the
 * dialog finds the sheets and the runs still going. Cancel instead stops the
 * runs and forgets the draw.
 *
 * With a `kind` other than `character` it draws an outfit (worn by
 * `character`), a location or a prop instead: the same step, four angles a
 * sheet (utils/sheetKinds.js), and `done` carries the set the panels went in.
 *
 * With `newPerson` it is the Studio's "Generate new person" wizard: first the
 * New person dialog's fields (CharacterFields), and Next makes the person
 * and goes on to their sheets; Back returns to the fields, and Next again
 * saves what changed on the same person. Cancel deletes the person it made,
 * as does closing on the fields (there is no draw to come back to); closing
 * on the sheets keeps them, with the draw. `people-changed` says either.
 */
import { computed, nextTick, ref, watch } from "vue";
import { VIcon } from "vuetify/components";

import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppSelect from "../widgets/AppSelect.vue";
import { ITEM_KINDS } from "../../utils/sheetKinds";
import { nameFromDescription } from "../../utils/itemNames";
import CharacterSheetStep from "./CharacterSheetStep.vue";
import { useSheetDrawsStore } from "../../stores/useSheetDrawsStore";
import FaceClustersDialog from "./FaceClustersDialog.vue";
import CharacterFields from "../editors/CharacterFields.vue";
import { createCharacter, deleteCharacter, patchCharacter } from "../../api/characters";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { listProjects } from "../../api/projects";
import { errorMessage } from "../../utils/apiError";
import { useRouter } from "vue-router";
import { useWorkflowOperationsStore } from "../../stores/useWorkflowOperationsStore";

const props = defineProps({
  open: { type: Boolean, default: false },
  /** `character`, `outfit`, `location` or `prop`. */
  kind: { type: String, default: "character" },
  /** `{ id, name, image_count? }` of the person: whose sheets, or whose
   * outfit; none for a location or a prop. */
  character: { type: Object, default: null },
  locationDraft: { type: Object, default: null },
  returnFocusTo: { type: Object, default: null },
  /** Make the person first (the new-person wizard); `character` is unused. */
  newPerson: { type: Boolean, default: false },
  /** The project a new person starts in, if any. */
  projectId: { type: Number, default: null },
});

const emit = defineEmits(["close", "done", "people-changed"]);
// The draws closed mid-way, by person or item, kept for the next open and
// for the Studio's placeholders.
const sheetDraws = useSheetDrawsStore();
const noticeStore = useNoticeStore();

const step = ref(null);
const facesOpen = ref(false);
const facesOpener = ref(null);
const item = computed(() => ITEM_KINDS[props.kind] || null);

// ── The new-person wizard ────────────────────────────────────────────────
const wizard = computed(() => props.newPerson && !item.value);
const stage = ref("person"); // person | sheet
const made = ref(null); // { id, name, image_count } once Next has made them
const draft = ref(blankDraft());
const projects = ref([]);
const fields = ref(null);
const personSaving = ref(false);
const personError = ref("");
const onPersonStep = computed(() => wizard.value && stage.value === "person");
/** Whose sheets: the person handed in, or the one the wizard made. */
const person = computed(() => (wizard.value ? made.value : props.character));
const canGoBack = computed(
  () =>
    wizard.value &&
    stage.value === "sheet" &&
    step.value?.phase === "describe" &&
    !step.value?.footer?.back &&
    !step.value?.working,
);

function blankDraft() {
  return {
    name: "",
    description: "",
    extra_metadata: "",
    project_ids: props.projectId != null ? [props.projectId] : [],
  };
}

watch(
  () => props.open && wizard.value,
  async (fresh) => {
    if (!fresh) return;
    stage.value = "person";
    made.value = null;
    draft.value = blankDraft();
    personError.value = "";
    focusName();
    try {
      projects.value = await listProjects();
    } catch (e) {
      console.warn("Couldn't read the projects for a new person", e);
      projects.value = [];
    }
  },
  { immediate: true },
);

async function focusName() {
  await nextTick();
  fields.value?.focus();
}

/** Make the person, or save the fields again after Back, then their sheets. */
async function next() {
  const fieldsNow = { ...draft.value, name: draft.value.name.trim() };
  if (!fieldsNow.name || personSaving.value) return;
  personSaving.value = true;
  personError.value = "";
  try {
    const body = made.value
      ? await patchCharacter(made.value.id, fieldsNow)
      : await createCharacter(fieldsNow);
    const saved = body?.character;
    if (!saved?.id) throw new Error("The server did not return the person.");
    draft.value.name = fieldsNow.name;
    made.value = { id: saved.id, name: saved.name, image_count: made.value?.image_count ?? 0 };
    emit("people-changed");
    stage.value = "sheet";
  } catch (e) {
    console.error("Couldn't save the new person", { name: fieldsNow.name, id: made.value?.id }, e);
    personError.value = `Couldn't save ${fieldsNow.name}. ${errorMessage(e, "Please try again.")}`;
  } finally {
    personSaving.value = false;
  }
}

function backToPerson() {
  // The step unmounts: what was typed as the sheet's description comes back
  // as the person's own, which Next saves and the step reads again.
  const typed = step.value?.snapshot?.form?.description;
  if (typeof typed === "string") draft.value.description = typed;
  stage.value = "person";
  focusName();
}

const name = computed(() => person.value?.name || "");
const title = computed(() => {
  if (onPersonStep.value) return "New person";
  if (!item.value) return `Character sheets for ${name.value}`;
  return name.value ? `${item.value.title} for ${name.value}` : item.value.title;
});
const subtitle = computed(() => {
  if (onPersonStep.value) return "Step 1 of 2. Next, draw their character sheets.";
  if (item.value) return `a new ${item.value.noun}`;
  return step.value?.loraName ? `with ${step.value.loraName}` : "";
});
/** Where a closed draw is kept: per person for their sheets and outfits, one
 * each for a location and a prop. */
const savedKey = computed(() =>
  item.value ? `${props.kind}:${person.value?.id ?? ""}` : person.value?.id,
);
// Mid-cut the sheets are still on show: closing then would offer them again.
// A zoom or the faces dialog over this one takes Escape and the close itself.
// AppDialog's X ignores `persistent`, so close() checks this too.
const held = computed(
  () =>
    !!step.value?.working ||
    !!step.value?.zooming ||
    facesOpen.value ||
    personSaving.value,
);

/** The draw kept for this person, if it is theirs: a deleted person's id can
 * come back on a new one, so the name has to match too. */
function savedFor() {
  const entry = sheetDraws.get(savedKey.value);
  return entry?.name === name.value ? entry.snapshot : null;
}

const router = useRouter();
const operations = useWorkflowOperationsStore();

/** Close the dialog, its draw kept as Close keeps it, and open the page that
 * chooses which workflows the select lists. */
function chooseWorkflows() {
  if (held.value) {
    noticeStore.info("Wait for the sheets to finish, then choose workflows.");
    return;
  }
  const operation = step.value.sheetOperation;
  close();
  void operations.openPage(router, operation);
}

function close() {
  if (held.value) return;
  if (onPersonStep.value) {
    discardMade();
    leave();
    return;
  }
  const snapshot = step.value?.snapshot;
  if ((person.value || item.value) && snapshot) {
    // Kept where the Studio reads it, for a placeholder while it draws.
    sheetDraws.keep(savedKey.value, {
      name: name.value,
      kind: props.kind,
      character: person.value ? { id: person.value.id, name: name.value } : null,
      label: item.value
        ? snapshot.form?.name?.trim() ||
          nameFromDescription(snapshot.form?.description) ||
          item.value.newName
        : `${name.value}'s sheets`,
      snapshot,
    });
  }
  leave();
}

/** Stop what is still drawing and forget the draw: reopening starts fresh.
 * The sheets already drawn stay in the Scrapheap. */
function cancel() {
  if (held.value) return;
  step.value?.stopAll?.();
  sheetDraws.forget(savedKey.value);
  discardMade();
  leave();
}

/** The wizard is abandoned: the person it made goes too. Not awaited, so a
 * busy server does not hold the dialog open; a failure says so. */
function discardMade() {
  const doomed = made.value;
  if (!wizard.value || !doomed) return;
  made.value = null;
  deleteCharacter(doomed.id)
    .then(() => emit("people-changed"))
    .catch((e) => {
      console.error("Couldn't delete the person the wizard made", doomed, e);
      noticeStore.error(
        `Couldn't delete ${doomed.name}. ${errorMessage(e, "Please try again.")} Delete them from their card if they are not wanted.`,
        { key: "csd-discard-person" },
      );
      emit("people-changed");
    });
}

function leave() {
  emit("close");
  const row = props.returnFocusTo;
  nextTick(() => {
    if (row?.isConnected) row.focus();
  });
}

/** The sheets are cut into pictures on the person: the draw is finished.
 * The build screen then waits for their faces for its picker; nothing here
 * reads them, so the dialog closes at once. */
function onCut(ids) {
  sheetDraws.forget(savedKey.value);
  // An item's step goes on to make its set and says so with `done`.
  if (item.value) return;
  emit("done", { character: person.value, pictureIds: ids });
  leave();
}

/** An item's panels are in their set (or, if that failed, only in the
 * library, and the step says so before it is closed). */
function onItemDone(ids, set) {
  // A character's step says done once its faces are read; the dialog left
  // on its cut.
  if (!item.value) return;
  emit("done", { kind: props.kind, character: person.value, pictureIds: ids, set });
  if (set) leave();
}

function openFaces(event) {
  facesOpener.value = event?.currentTarget ?? null;
  facesOpen.value = true;
}

/** The reference may have moved: the step redraws its reference faces. */
function onFacesClosed() {
  facesOpen.value = false;
  step.value?.reloadReferences?.();
}
</script>


<style scoped>
/* The person's fields in a framed panel, centred on the sheet screen. */
.csd-person {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-6) var(--space-5);
}

.csd-person__frame {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
  width: 100%;
  max-width: var(--dialog-w-sm);
  padding: var(--space-5);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-lg);
  background: rgb(var(--v-theme-surface));
}

.csd-lead {
  display: block;
  min-width: 0;
  flex: 1 1 auto;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.csd-lead--warn {
  color: rgb(var(--v-theme-on-surface));
}

.csd-lead--warn .v-icon {
  color: rgb(var(--v-theme-surface-warning));
  vertical-align: -3px;
}

.csd-bad {
  margin: 0;
  font-size: var(--text-xs);
  color: rgb(var(--v-theme-surface-error));
}
</style>
