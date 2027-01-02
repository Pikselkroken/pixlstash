<template>
  <div
    class="sidebar-section sidebar-section--description"
    :class="{ 'sidebar-section--collapsed': descriptionCollapsed }"
  >
    <SectionHeader
      :collapsed="descriptionCollapsed"
      label="Description"
      :count="headerCount"
      on-dark
      @update:collapsed="setDescriptionCollapsed"
    >
      <template v-if="showTabs" #label>
        <!-- Description and Text share this header as label tabs, one panel on
             screen at a time. The Text tab only exists once the reader found
             words (or is reading them): a picture without text keeps the plain
             Description header, with no empty state. -->
        <div
          class="section-tabs"
          role="tablist"
          aria-label="Description or text in picture"
        >
          <button
            :id="descTabId"
            ref="descTabRef"
            class="section-tab"
            type="button"
            role="tab"
            :aria-selected="!isTextTab"
            :aria-controls="descPanelId"
            :tabindex="isTextTab ? -1 : 0"
            @click.stop="pickTab(DESCRIPTION_TAB)"
            @keydown="onTabKeydown"
          >
            Description
          </button>
          <button
            :id="textTabId"
            ref="textTabRef"
            class="section-tab"
            type="button"
            role="tab"
            :aria-selected="isTextTab"
            :aria-controls="textPanelId"
            :tabindex="isTextTab ? 0 : -1"
            :disabled="textState !== 'read'"
            @click.stop="pickTab(TEXT_TAB)"
            @keydown="onTabKeydown"
          >
            Text
            <template v-if="textState === 'pending' || textReadBusy">
              <v-icon size="12" class="mdi-spin" aria-hidden="true"
                >mdi-loading</v-icon
              >
              <span class="visually-hidden">, reading</span>
            </template>
          </button>
        </div>
      </template>
      <template v-if="isTextTab" #actions>
        <button
          class="section-meta-btn"
          type="button"
          aria-label="Copy text"
          @click.stop="copyPictureText(fullText, 'text')"
        >
          <Tooltip text="Copy text" activator="parent" :describe="false" />
          <v-icon size="16">
            {{ textCopyState === "text" ? "mdi-check-bold" : "mdi-content-copy" }}
          </v-icon>
        </button>
        <!-- aria-disabled, not disabled, while busy: a disabled button drops
             the keyboard focus that just pressed it to <body>. -->
        <button
          v-if="props.image && !readOnly"
          class="section-meta-btn"
          type="button"
          aria-label="Read the text again"
          :aria-disabled="textReadBusy ? 'true' : undefined"
          @click.stop="!textReadBusy && emit('read-text-again')"
        >
          <Tooltip
            text="Read the text again"
            activator="parent"
            :describe="false"
          />
          <v-icon size="16" :class="{ 'mdi-spin': textReadBusy }">
            {{ textReadBusy ? "mdi-loading" : "mdi-refresh" }}
          </v-icon>
        </button>
      </template>
      <template v-else #actions>
        <button
          class="section-meta-btn"
          type="button"
          aria-label="Copy description"
          :disabled="!canCopyDescription"
          @click.stop="copyDescription"
        >
          <Tooltip
            text="Copy description"
            activator="parent"
            :describe="false"
          />
          <v-icon size="16">
            {{
              descriptionCopyState === "copied"
                ? "mdi-check-bold"
                : "mdi-content-copy"
            }}
          </v-icon>
        </button>
        <span v-if="props.image && !readOnly" class="section-split">
          <button
            class="section-meta-btn"
            type="button"
            aria-label="Regenerate description - deletes the current description and requeues it for captioning"
            :disabled="!canRegenerate"
            @click.stop="refreshDescription()"
          >
            <Tooltip
              text="Regenerate description - deletes the current description and requeues it for captioning"
              activator="parent"
              :describe="false"
            />
            <v-icon size="16" :class="{ 'mdi-spin': isDescriptionRefreshing }">
              {{ isDescriptionRefreshing ? "mdi-loading" : "mdi-auto-fix" }}
            </v-icon>
          </button>
          <v-menu
            v-model="descPluginMenuOpen"
            :close-on-content-click="true"
            location="bottom end"
          >
            <template #activator="{ props: menuProps }">
              <button
                class="section-meta-btn section-meta-btn--chevron"
                type="button"
                aria-label="Regenerate description with a specific model..."
                :disabled="!canRegenerate"
                v-bind="menuProps"
                @click.stop="fetchDescPlugins"
              >
                <Tooltip
                  text="Regenerate description with a specific model..."
                  activator="parent"
                  :describe="false"
                />
                <v-icon size="14">mdi-menu-down</v-icon>
              </button>
            </template>
            <div
              class="ctx-menu ctx-menu--on-dark"
              role="menu"
              tabindex="-1"
              style="min-width: 160px"
              @keydown="onMenuKeydown"
            >
              <button
                v-if="descPluginsLoading"
                type="button"
                class="ctx-item"
                role="menuitem"
                disabled
              >
                Loading...
              </button>
              <template v-else>
                <button
                  v-for="plugin in descPlugins"
                  :key="plugin.name"
                  type="button"
                  class="ctx-item"
                  role="menuitem"
                  @click="refreshDescription(plugin.name)"
                >
                  {{ plugin.display_name || plugin.name }}
                </button>
                <button
                  v-if="!descPlugins.length"
                  type="button"
                  class="ctx-item"
                  role="menuitem"
                  disabled
                >
                  No description models available
                </button>
              </template>
            </div>
          </v-menu>
        </span>
      </template>
    </SectionHeader>
    <template v-if="!descriptionCollapsed && isTextTab">
      <!-- Read-only: the text is what the reader saw, with a box behind every
           word, so a misread is fixed by reading again, not by typing. -->
      <div
        :id="textPanelId"
        ref="textFieldRef"
        class="picture-text"
        role="tabpanel"
        :aria-labelledby="textTabId"
        :aria-busy="textReadBusy ? 'true' : undefined"
      >
        <!-- Reading again: the old words are about to be replaced, so they
             leave rather than dim (there is no busy fade, design-tokens.css). -->
        <div v-if="textReadBusy" class="picture-text-reading">
          <v-icon size="16" class="mdi-spin" aria-hidden="true"
            >mdi-loading</v-icon
          >
          Reading the text again…
        </div>
        <div
          v-for="(line, lineIdx) in textReadBusy ? [] : wordLines"
          :key="lineIdx"
          class="picture-text-line"
        >
          <button
            v-for="word in line"
            :key="word.index"
            type="button"
            class="picture-text-word"
            :class="{
              'picture-text-word--match': word.matched,
              'picture-text-word--selected': selectedSet.has(word.index),
            }"
            :aria-pressed="selectedSet.has(word.index)"
            :tabindex="word.index === tabStopWord ? 0 : -1"
            :data-word="word.index"
            @click.stop="onWordClick(word.index, $event)"
            @keydown="onWordKeydown($event, word, lineIdx)"
          >
            {{ word.text }}
          </button>
        </div>
      </div>
      <div class="picture-text-selection" aria-live="polite">
        <template v-if="!textReadBusy && props.selectedWords.length">
          <span class="picture-text-selection-words">{{ selectedText }}</span>
          <button
            class="picture-text-mini"
            type="button"
            @click.stop="copyPictureText(selectedText, 'selection')"
          >
            {{ textCopyState === "selection" ? "Copied" : "Copy" }}
          </button>
          <button
            class="picture-text-mini"
            type="button"
            @click.stop="emit('clear-word-selection')"
          >
            Clear
          </button>
        </template>
        <span v-else-if="!textReadBusy"
          >Click a word to find it in the picture. Shift-click to add
          words.</span
        >
      </div>
    </template>
    <template v-else-if="!descriptionCollapsed">
      <div v-if="locked && lockNote" class="lightbox-lock-note">
        <Tooltip :text="lockNote" activator="parent" />
        <v-icon size="12">mdi-lock-outline</v-icon>
        <span>Locked - read-only. Unlock the set to edit.</span>
      </div>
      <div
        :id="showTabs ? descPanelId : undefined"
        class="description-body"
        :role="showTabs ? 'tabpanel' : undefined"
        :aria-labelledby="showTabs ? descTabId : undefined"
      >
        <!-- Always in the page, so a screen reader hears the failure when its
             text arrives: a live region added with its text says nothing. -->
        <div role="status" aria-live="polite" class="description-read-status">
          <template v-if="showReadError">
            <!-- The box would be empty over a description the server still
                 holds: no field to type over it. -->
            <p v-if="retryingRead" class="description-read-note">
              Reading the description again…
            </p>
            <p v-else class="description-read-error">
              Couldn't read this picture's description.
            </p>
            <!-- Stays while it reads, as Read again does, so the focus on it
                 is kept: aria-disabled, not disabled. -->
            <button
              ref="retryButtonRef"
              type="button"
              class="description-retry"
              :aria-disabled="retryingRead ? 'true' : undefined"
              @click="retryRead"
            >
              Try again
            </button>
          </template>
        </div>
        <div
          v-if="!showReadError"
          class="description-editor"
          :class="{ 'description-editor--sentinel': isSentinelDescription }"
          :aria-busy="image && descriptionState === 'loading' ? 'true' : undefined"
          @focusout="onEditorFocusOut"
        >
          <div class="description-field">
            <textarea
              ref="descriptionEditorRef"
              v-model="descriptionDraft"
              :readonly="!isEditingDescription || readOnly"
              :placeholder="
                image && descriptionState === 'loading'
                  ? 'Reading the description…'
                  : undefined
              "
              @focus="onFieldFocus"
              @click="!readOnly && startEditDescription()"
              @keydown.enter.prevent="
                !isImeKey($event) && isEditingDescription && !$event.shiftKey && saveDescription()
              "
              @keydown="handleDescriptionEditorKey"
              @input="onDraftInputWhileComposing"
              @blur="onFieldBlur"
              @scroll="syncMarkScroll"
            ></textarea>
            <!-- Pointing at the head's title marks its words here: a copy of
                 the text laid over the field, transparent but for the mark's
                 wash, since a textarea cannot paint part of its own text. -->
            <div
              v-if="markRange"
              ref="markLayerRef"
              class="description-mark"
              aria-hidden="true"
            >{{ descriptionDraft.slice(0, markRange[0])
            }}<mark>{{ descriptionDraft.slice(markRange[0], markRange[1]) }}</mark
            >{{ descriptionDraft.slice(markRange[1]) }}</div>
          </div>
          <div
            v-if="descriptionConflict"
            class="description-conflict"
            role="alert"
          >
            <div class="description-conflict-text">
              <v-icon size="12" class="description-conflict-icon"
                >mdi-alert-outline</v-icon
              >
              <span :id="conflictTextId"
                >This description changed after you started editing.</span
              >
            </div>
            <div class="description-conflict-actions">
              <button
                class="picture-text-mini"
                type="button"
                :disabled="isSavingDescription"
                @mousedown.prevent
                @click.stop="saveMineAnyway"
              >
                Save mine anyway
              </button>
              <button
                class="picture-text-mini"
                type="button"
                :disabled="isSavingDescription"
                @mousedown.prevent
                @click.stop="keepCurrentDescription"
              >
                Keep the current one
              </button>
            </div>
          </div>
          <div class="description-actions">
            <template v-if="isEditingDescription">
              <!-- Held back, not disabled, while the conflict shows: it keeps
                   its focus, so the edit stays open, and says why. -->
              <button
                class="lightbox-icon-btn"
                type="button"
                aria-label="Save description"
                :disabled="isSavingDescription"
                :aria-disabled="descriptionConflict ? 'true' : undefined"
                :aria-describedby="descriptionConflict ? conflictTextId : undefined"
                @mousedown.prevent
                @click.stop="saveDescription"
              >
                <Tooltip
                  text="Save description"
                  activator="parent"
                  :describe="false"
                />
                <v-icon size="24" :class="{ 'mdi-spin': isSavingDescription }">
                  {{ isSavingDescription ? "mdi-loading" : "mdi-content-save" }}
                </v-icon>
              </button>
              <button
                class="lightbox-icon-btn"
                type="button"
                aria-label="Cancel editing"
                :disabled="isSavingDescription"
                @mousedown.prevent
                @click.stop="cancelEditDescription"
              >
                <Tooltip
                  text="Cancel editing"
                  activator="parent"
                  :describe="false"
                />
                <v-icon size="24">mdi-close</v-icon>
              </button>
            </template>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, nextTick, onUnmounted, useId, watch } from "vue";
import { API_BASE_URL, isReadOnly } from "../../utils/apiClient";
import {
  patchPicture,
  resetPictureDescription,
} from "../../api/pictures";
import { listTaggers } from "../../api/taggers";
import { copyText } from "../../utils/clipboard";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { errorDetail } from "../../utils/apiError";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import Tooltip from "../widgets/Tooltip.vue";
import SectionHeader from "../widgets/SectionHeader.vue";
import { useSectionCollapse } from "../../composables/useSectionCollapse";
import {
  isDescriptionSentinel,
  formatDescriptionSentinel,
  findInDescription,
} from "../../utils/descriptions";
import {
  DESCRIPTION_TAB,
  TEXT_TAB,
  flattenWords,
  joinPictureText,
} from "../../composables/usePictureText";
import { isImeKey } from "../../utils/keyboard";

// Failures report through the notice surface instead of a blocking native
// alert() (docs/design/notice-surface.md §1).
const noticeStore = useNoticeStore();

const props = defineProps({
  image: { type: Object, default: null },
  backendUrl: { type: String, default: () => API_BASE_URL },
  // True when the picture is frozen by a locked set: render read-only.
  locked: { type: Boolean, default: false },
  // Lock-reason tooltip copy (single source from useLockedSetsStore).
  lockNote: { type: String, default: "" },
  // The text found in the picture (usePictureText): "none" | "pending" | "read".
  textState: { type: String, default: "none" },
  textLines: { type: Array, default: () => [] },
  // The tab on screen, already resolved: "text" only while there is text.
  activeTab: { type: String, default: DESCRIPTION_TAB },
  selectedWords: { type: Array, default: () => [] },
  textReadBusy: { type: Boolean, default: false },
  // Words to mark in the description, ignoring case: the head's title while
  // it is pointed at.
  highlight: { type: String, default: "" },
  // The last read of the picture's description failed. Until a read lands the
  // description is unknown, not empty: see `descriptionState`.
  readFailed: { type: Boolean, default: false },
});

// Compose the app-wide read-only (token capability) with the data-state lock.
// The lock takes tooltip precedence, but for gating either one makes the panel
// read-only.
const readOnly = computed(() => isReadOnly.value || props.locked);

const emit = defineEmits([
  "update-description",
  // Read the picture's description again: the one shown may be out of date.
  "reread-description",
  "editing-finished",
  "pick-tab",
  "select-word",
  "clear-word-selection",
  "read-text-again",
  // Try again on a description that could not be read.
  "retry-read",
]);

const descTabId = useId();
const textTabId = useId();
const descPanelId = useId();
const conflictTextId = useId();
const textPanelId = useId();
const descTabRef = ref(null);
const textTabRef = ref(null);
const textFieldRef = ref(null);

const words = computed(() => flattenWords(props.textLines));
const hasWords = computed(
  () => props.textState === "read" && words.value.length > 0,
);
// No tab for a picture without text: today's Description header, exactly.
const showTabs = computed(
  () => props.textState === "pending" || hasWords.value,
);
const isTextTab = computed(
  () => hasWords.value && props.activeTab === TEXT_TAB,
);
const wordLines = computed(() => {
  const lines = [];
  for (const word of words.value) (lines[word.line] ||= []).push(word);
  return lines.filter(Boolean);
});
const fullText = computed(() => joinPictureText(props.textLines));
const selectedSet = computed(() => new Set(props.selectedWords));
const selectedText = computed(() =>
  words.value
    .filter((w) => selectedSet.value.has(w.index))
    .map((w) => w.text)
    .join(" "),
);
/**
 * A copy button's state: `mark` for two seconds after a copy that worked, then
 * `idle` again. A failed copy says so in a notice instead.
 */
function copyMark(idle) {
  const state = ref(idle);
  let timer = null;
  const reset = () => {
    clearTimeout(timer);
    timer = null;
    state.value = idle;
  };
  async function copy(value, mark, failText, key) {
    if (!value) return;
    if (!(await copyText(value))) {
      noticeStore.error(failText, { key });
      return;
    }
    clearTimeout(timer);
    state.value = mark;
    timer = window.setTimeout(reset, 2000);
  }
  onUnmounted(reset);
  return { state, reset, copy };
}

// Which text copy button last succeeded ("text" | "selection").
const textCopy = copyMark("");
const textCopyState = textCopy.state;
// Roving focus: the word list is one tab stop, and arrows move inside it.
const focusWord = ref(0);
const tabStopWord = computed(() =>
  focusWord.value < words.value.length ? focusWord.value : 0,
);
watch(
  () => props.textLines,
  () => {
    focusWord.value = props.selectedWords[0] ?? 0;
  },
);

function onWordClick(index, event) {
  focusWord.value = index;
  emit("select-word", index, event.shiftKey);
}

/**
 * Arrow keys move between words: Left/Right to the previous/next word, Up/Down
 * to the same position on the previous/next line. Stopped here, or the
 * overlay's own arrow keys would switch pictures.
 */
function onWordKeydown(event, word, lineIdx) {
  const lines = wordLines.value;
  let target;
  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    const step = event.key === "ArrowLeft" ? -1 : 1;
    target = words.value[word.index + step] ?? word;
  } else if (event.key === "ArrowUp" || event.key === "ArrowDown") {
    const line = lines[lineIdx + (event.key === "ArrowUp" ? -1 : 1)];
    const pos = lines[lineIdx].indexOf(word);
    target = line ? line[Math.min(pos, line.length - 1)] : word;
  } else {
    return;
  }
  event.preventDefault();
  event.stopPropagation();
  focusWord.value = target.index;
  textFieldRef.value
    ?.querySelector?.(`[data-word="${target.index}"]`)
    ?.focus?.();
}

function pickTab(tab) {
  if (tab === TEXT_TAB && !hasWords.value) return;
  if (tab === TEXT_TAB) cancelEditDescription();
  descriptionCollapsed.value = false;
  emit("pick-tab", tab);
}

/** Arrow keys move between the two tabs; a disabled Text tab is skipped. */
function onTabKeydown(event) {
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  event.preventDefault();
  event.stopPropagation();
  const next = isTextTab.value ? DESCRIPTION_TAB : TEXT_TAB;
  if (next === TEXT_TAB && !hasWords.value) return;
  pickTab(next);
  nextTick(() =>
    (next === TEXT_TAB ? textTabRef : descTabRef).value?.focus?.(),
  );
}

function copyPictureText(value, which) {
  return textCopy.copy(
    value,
    which,
    "Couldn't copy the text to the clipboard.",
    "picture-text-copy",
  );
}

/** Scroll a word's button into view (a box on the picture was clicked). */
function revealWord(index) {
  nextTick(() => {
    textFieldRef.value
      ?.querySelector?.(`[data-word="${index}"]`)
      ?.scrollIntoView?.({ block: "nearest" });
  });
}

const descriptionCollapsed = useSectionCollapse("description");

/** Collapsing drops an edit in progress, as it always has. */
function setDescriptionCollapsed(value) {
  descriptionCollapsed.value = value;
  if (value) cancelEditDescription();
}

// What the panel knows about the description, which the field, Save,
// Regenerate and the read message all follow. A picture opened from the grid
// has no `description` until its read lands (the grid rows do not carry it),
// so a missing one is unknown, never empty: "loading" until the read lands,
// "failed" if it did not. A known empty description is `null`.
const descriptionState = computed(() => {
  if (props.image?.description !== undefined) return "loaded";
  return props.readFailed ? "failed" : "loading";
});

const isEditingDescription = ref(false);
const isSavingDescription = ref(false);
// The description the edit started from. The save sends it, and the server
// refuses the save when the description has changed since (a captioner
// finished, another tab saved), rather than writing over the newer text.
const editBaseDescription = ref(null);
// That refusal, holding the description now stored, until the person picks
// their text or the current one.
const descriptionConflict = ref(null);
// Which edit is open: every start and cancel moves it on, so a save or reset
// answered after the person left the edit (another picture) cannot act on
// the edit open now.
let editSerial = 0;
const descriptionDraft = ref(
  formatDescriptionSentinel(props.image?.description) || "",
);
const isSentinelDescription = computed(() =>
  isDescriptionSentinel(props.image?.description),
);
// The header's quiet count: the length of what is on screen.
const headerCount = computed(() => {
  if (isTextTab.value) return fullText.value.length;
  if (descriptionState.value !== "loaded") return null;
  return isSentinelDescription.value ? null : descriptionDraft.value.length;
});
const descriptionEditorRef = ref(null);
const descriptionCopy = copyMark("idle");
const descriptionCopyState = descriptionCopy.state;
const isDescriptionRefreshing = ref(false);
// Regenerating deletes the description, which must be one the person can see.
const canRegenerate = computed(
  () => descriptionState.value === "loaded" && !isDescriptionRefreshing.value,
);
const descPluginMenuOpen = ref(false);
const descPlugins = ref([]);
const descPluginsLoading = ref(false);

watch(
  () => props.image?.description,
  (desc) => {
    if (!isEditingDescription.value) {
      descriptionDraft.value = formatDescriptionSentinel(desc) || "";
    }
  },
);

// A description that stops being known under an edit leaves nothing to save
// the edit over.
watch(descriptionState, (state) => {
  if (state !== "loaded" && isEditingDescription.value) cancelEditDescription();
});

// Try again on a failed read: the message and the button stay until the read
// it asked for lands, failed or read.
const retryingRead = ref(false);
const retryButtonRef = ref(null);
const showReadError = computed(
  () => descriptionState.value === "failed" || retryingRead.value,
);

function retryRead() {
  if (retryingRead.value) return;
  retryingRead.value = true;
  emit("retry-read");
}

// Runs before the DOM updates, while Try again is still in the page. Once the
// description is read the button goes, so a focus on it goes back to the
// parent, as at the end of an edit.
watch(descriptionState, (state) => {
  if (state === "loading" || !retryingRead.value) return;
  retryingRead.value = false;
  const hadFocus =
    retryButtonRef.value != null &&
    document.activeElement === retryButtonRef.value;
  if (state === "loaded" && hadFocus) emit("editing-finished");
});

// An edit belongs to the picture it began on. Stepping to another picture
// (the wheel, the filmstrip) ends it, as the lightbox drops its other
// per-picture state, so Save or Enter cannot write it onto the next one.
// A refetch of the same picture keeps it.
watch(
  () => props.image?.id,
  (id, previousId) => {
    if (isEditingDescription.value && String(id) !== String(previousId)) {
      cancelEditDescription();
    }
  },
);

const canCopyDescription = computed(() => {
  if (isSentinelDescription.value) return false;
  const source = isEditingDescription.value
    ? descriptionDraft.value
    : props.image?.description;
  return !!(source && source.length);
});

function startEditDescription() {
  if (
    !props.image ||
    isSentinelDescription.value ||
    descriptionState.value !== "loaded"
  )
    return;
  // An edit already open keeps its draft when focus or a click comes back.
  if (isEditingDescription.value) return;
  descriptionDraft.value = props.image?.description || "";
  editBaseDescription.value = props.image?.description ?? null;
  descriptionConflict.value = null;
  editSerial += 1;
  isEditingDescription.value = true;
  nextTick(() => {
    if (descriptionEditorRef.value) {
      descriptionEditorRef.value.focus();
    }
  });
}

// With the caret in the field the browser's own selection is the mark.
const fieldFocused = ref(false);
const markLayerRef = ref(null);
const markRange = computed(() =>
  fieldFocused.value || isSentinelDescription.value
    ? null
    : findInDescription(descriptionDraft.value, props.highlight),
);

function syncMarkScroll() {
  if (markLayerRef.value && descriptionEditorRef.value) {
    markLayerRef.value.scrollTop = descriptionEditorRef.value.scrollTop;
  }
}
watch(markLayerRef, syncMarkScroll);

function onFieldFocus() {
  fieldFocused.value = true;
  if (!readOnly.value) startEditDescription();
}

function onFieldBlur() {
  fieldFocused.value = false;
}

// Leaving the editor cancels the edit. Focus that moves from the field to
// its own Save or Cancel button stays inside, so the click still lands.
// A save in flight disables Save, and the browser then moves focus off it;
// that is not the person leaving, and a failed save must keep the text.
function onEditorFocusOut(event) {
  if (isSavingDescription.value) return;
  if (event.currentTarget.contains(event.relatedTarget)) return;
  cancelEditDescription();
}

/**
 * Put the caret in the field with `text` selected (the head's title was
 * clicked). A read-only field still takes the focus and the selection.
 */
function selectText(text) {
  if (
    !props.image ||
    isSentinelDescription.value ||
    descriptionState.value !== "loaded"
  )
    return;
  descriptionCollapsed.value = false;
  if (isTextTab.value) pickTab(DESCRIPTION_TAB);
  nextTick(() => {
    const field = descriptionEditorRef.value;
    if (!field) return;
    // Focusing starts the edit where the field can be edited.
    field.focus();
    const range = findInDescription(descriptionDraft.value, text);
    if (range) field.setSelectionRange(range[0], range[1]);
  });
}

function cancelEditDescription() {
  editSerial += 1;
  isEditingDescription.value = false;
  isSavingDescription.value = false;
  descriptionConflict.value = null;
  descriptionDraft.value =
    formatDescriptionSentinel(props.image?.description) || "";
  // Editing is over, so the keyboard must leave the field: a textarea that
  // keeps DOM focus after Escape still reads as a typing target, and the
  // lightbox's Ctrl+Z (and every other shortcut) stays dead until a click.
  descriptionEditorRef.value?.blur?.();
  emit("editing-finished");
}

function saveDescription() {
  // The base was just refused: sending it again is refused again. The
  // person picks one of the conflict's two choices instead.
  if (descriptionConflict.value) return;
  return submitDescription({
    checkBase: true,
    stored: editBaseDescription.value,
  });
}

// The conflict's first choice: the person's text, over the newer one. The
// refusal named what is stored now, so an empty draft clears it.
function saveMineAnyway() {
  return submitDescription({
    checkBase: false,
    stored: descriptionConflict.value?.description ?? null,
  });
}

// The conflict's second choice: drop the edit and show the stored text. The
// host reads it again rather than taking the refusal's copy: another save
// may have landed while the choices were open, and the refusal's text would
// then put an older description back on screen.
function keepCurrentDescription() {
  if (!props.image || !descriptionConflict.value) return;
  const { pictureId } = descriptionConflict.value;
  cancelEditDescription();
  emit("reread-description", pictureId);
}

async function submitDescription({ checkBase, stored }) {
  if (
    !props.image ||
    isSavingDescription.value ||
    descriptionState.value !== "loaded"
  )
    return;
  isSavingDescription.value = true;
  const capturedImageId = props.image.id;
  const capturedEdit = editSerial;
  const isSameEdit = () =>
    capturedEdit === editSerial &&
    String(props.image?.id) === String(capturedImageId);
  const newDescription = descriptionDraft.value.trim();
  // A clear is "", which the captioner leaves alone: NULL is the refresh's
  // "caption it again". An empty save over no description keeps its NULL.
  const payload = {
    description: newDescription || (stored === null ? null : ""),
  };
  if (checkBase) payload.base_description = editBaseDescription.value;
  try {
    await patchPicture(capturedImageId, payload);
    emit("update-description", capturedImageId, newDescription);
    // The person left this edit while it saved: the edit open now is not
    // the one that was saved.
    if (!isSameEdit()) return;
    descriptionConflict.value = null;
    isEditingDescription.value = false;
    // Same contract as cancel: a save ends the edit, so the keyboard goes
    // back to the lightbox (the parent refocuses its canvas on this signal).
    descriptionEditorRef.value?.blur?.();
    emit("editing-finished");
  } catch (err) {
    const detail = err?.response?.data?.detail;
    if (
      err?.response?.status === 409 &&
      detail?.code === "description_changed"
    ) {
      if (!isSameEdit()) {
        // The edit is gone, so there is nothing to choose from: say the
        // text was not saved.
        noticeStore.error(`Couldn't save the description. ${detail.message}`, {
          key: "description-save",
        });
        return;
      }
      // The edit stays open, with its text, for the person to choose.
      descriptionConflict.value = {
        pictureId: capturedImageId,
        description: detail.description ?? null,
      };
      return;
    }
    console.error("Failed to update description", err);
    noticeStore.error(
      `Couldn't save the description. ${errorDetail(err) || err?.message || "Please try again."}`,
      { key: "description-save" },
    );
  } finally {
    // A cancel already cleared it, and a save of the next edit may be busy.
    if (isSameEdit()) isSavingDescription.value = false;
  }
}

const resetCopyState = descriptionCopy.reset;

function copyDescription() {
  return descriptionCopy.copy(
    isEditingDescription.value
      ? descriptionDraft.value
      : props.image?.description,
    "copied",
    "Couldn't copy the description to the clipboard.",
    "description-copy",
  );
}

async function fetchDescPlugins() {
  if (descPluginsLoading.value || descPlugins.value.length) return;
  descPluginsLoading.value = true;
  try {
    const body = await listTaggers();
    descPlugins.value = (body?.plugins ?? []).filter(
      (p) => p.supports_descriptions,
    );
  } catch {
    descPlugins.value = [];
  } finally {
    descPluginsLoading.value = false;
  }
}

async function refreshDescription(model = null) {
  if (!props.image?.id || !props.backendUrl || !canRegenerate.value) return;
  isDescriptionRefreshing.value = true;
  const capturedImageId = props.image.id;
  try {
    if (model) {
      await resetPictureDescription(
        capturedImageId,
        { model },
      );
    } else {
      await patchPicture(
        capturedImageId,
        { description: null },
      );
    }
    emit("update-description", capturedImageId, null);
    // An edit of the picture being reset is over; one of another picture
    // the person moved to meanwhile is not.
    if (String(props.image?.id) === String(capturedImageId)) {
      cancelEditDescription();
    }
  } catch (err) {
    console.error("Failed to reset description", err);
    // The server's 409 asks for the request to be sent again "with your
    // text", which fits a save; a reset has no text to send.
    const reason =
      err?.response?.status === 409
        ? "Its description file was changed outside PixlStash and has been read in. Reset again to replace it."
        : errorDetail(err) || err?.message || "Please try again.";
    noticeStore.error(`Couldn't reset the description. ${reason}`, {
      key: "description-reset",
    });
  } finally {
    isDescriptionRefreshing.value = false;
  }
}

function handleDescriptionEditorKey(event) {
  if (event.key === "Escape" && !isImeKey(event)) {
    event.preventDefault();
    cancelEditDescription();
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
    event.preventDefault();
    saveDescription();
  }
}

/**
 * v-model takes the field's text only when an input method commits it, but
 * the field already shows the characters being composed ("にほんご" before it
 * is converted). Take them as they come, so the count and the title's mark
 * follow what is on screen. The commit's own input lands through v-model.
 */
function onDraftInputWhileComposing(event) {
  if (event.isComposing) descriptionDraft.value = event.target.value;
}

defineExpose({
  isEditingDescription,
  cancelEditDescription,
  startEditDescription,
  resetCopyState,
  revealWord,
  selectText,
});
</script>

<style scoped>
/* As tall as its text, not the room left: blank space under a short caption
   is space Properties could have had. The column around it scrolls. */
.sidebar-section--description {
  display: flex;
  flex-direction: column;
}

.sidebar-section--description.sidebar-section--collapsed {
  overflow: hidden;
}

.section-meta-btn {
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
  padding: var(--space-1);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.section-meta-btn:hover:not(:disabled) {
  color: rgb(var(--v-theme-on-dark-surface));
}

.section-meta-btn:disabled {
  cursor: default;
  opacity: 0.5;
}

.section-split {
  display: inline-flex;
}

.section-meta-btn--chevron {
  padding-inline: 0;
  margin-left: calc(-1 * var(--space-1));
}

.lightbox-lock-note {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  margin-bottom: var(--space-2);
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), 0.6);
}

.description-body {
  display: flex;
  flex-direction: column;
}

.description-read-status {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-2);
}

.description-read-note {
  margin: 0;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}

.description-read-error {
  margin: 0;
  font-size: var(--text-2xs);
  color: rgb(var(--v-theme-dark-surface-error));
}

/* An inline link on the dark rail, as the Edit tab's links are. */
.description-retry {
  padding: 0;
  font-family: inherit;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
  text-decoration: underline;
  text-underline-offset: 2px;
}

.description-retry:hover:not([aria-disabled="true"]) {
  color: rgb(var(--v-theme-on-dark-surface));
}

/* Busy, not disabled: it does not dim (design-tokens.css, state opacity). */
.description-retry[aria-disabled="true"] {
  cursor: progress;
}

.description-editor {
  display: flex;
  flex-direction: column;
}

.description-editor textarea {
  field-sizing: content;
  width: 100%;
  min-height: 56px;
  border-radius: var(--radius-md);
  /* Reading text: one step above the tag chips and captions around it. */
  font-size: var(--text-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.2);
  background: rgba(var(--v-theme-shadow), 0.35);
  color: rgb(var(--v-theme-on-dark-surface));
  padding: 6px;
  resize: vertical;
  /* Same bar as the sidebar's other scroll regions (the two tag lists and the
     faces grid). Left on the browser default this is the loudest thing in the
     panel: a full-width light track with stepper arrows on a dark surface. */
  scrollbar-width: thin;
  scrollbar-color: rgba(var(--v-theme-on-dark-surface), 0.4) transparent;
}

.description-field {
  position: relative;
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

/* The field's box and type exactly, so the mark lands on its words; its own
   scrollbar is kept (to wrap at the same width) but never painted. */
.description-mark {
  position: absolute;
  inset: 0;
  overflow: auto;
  border: 1px solid transparent;
  padding: 6px;
  font-size: var(--text-xs);
  letter-spacing: normal;
  white-space: pre-wrap;
  overflow-wrap: break-word;
  color: transparent;
  pointer-events: none;
  scrollbar-width: thin;
  scrollbar-color: transparent transparent;
}

.description-mark mark {
  color: transparent;
  background: var(--active-wash);
  border-radius: var(--radius-sm);
}

/* "Reading the description…" while the read is out: the field's own text
   colour, faded as secondary text. */
.description-editor textarea::placeholder {
  color: inherit;
  opacity: var(--opacity-text-secondary);
}

.description-editor textarea:hover {
  scrollbar-color: rgba(var(--v-theme-on-dark-surface), 0.55) transparent;
}

.description-conflict {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin-top: var(--space-2);
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-dark-surface), var(--opacity-text-secondary));
}

.description-conflict-text {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.description-conflict-icon {
  color: rgb(var(--v-theme-dark-surface-warning));
}

.description-conflict-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.description-actions {
  margin-top: 6px;
  display: flex;
  gap: var(--space-3);
}

.lightbox-icon-btn {
  color: rgb(var(--v-theme-on-dark-surface));
  height: var(--control-h-bar);
  padding: 6px 14px;
  min-width: var(--control-h-bar);
  border-radius: var(--radius-sm);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 1em;
}

.lightbox-icon-btn:not([aria-disabled="true"]):hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}

.lightbox-icon-btn[aria-disabled="true"] {
  opacity: var(--opacity-disabled);
  cursor: not-allowed;
}

/* ── Description / Text tabs ─────────────────────────────────────────────
   Label tabs in the section label's own type (inherited from `.section-label`
   on the header): the selected one takes full ink and the olive bar. */
.section-tabs {
  display: flex;
  align-self: stretch;
  gap: var(--space-5);
}

.section-tab {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  font: inherit;
  letter-spacing: inherit;
  text-transform: inherit;
  color: inherit;
  border-bottom: 2px solid transparent;
  padding-top: var(--space-1);
}

.section-tab:hover:not(:disabled) {
  color: rgb(var(--v-theme-on-dark-surface));
}

.section-tab[aria-selected="true"] {
  color: rgb(var(--v-theme-on-dark-surface));
  border-bottom-color: rgb(var(--v-theme-dark-surface-primary));
}

/* Pending is not "not allowed": the spinner carries the state, so the label
   stays legible rather than taking the disabled fade (visual-language §11). */
.section-tab:disabled {
  cursor: default;
}

/* ── Text panel ── */
.picture-text {
  min-height: 56px;
  overflow: auto;
  border-radius: var(--radius-md);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.2);
  background: rgba(var(--v-theme-shadow), 0.35);
  color: rgb(var(--v-theme-on-dark-surface));
  padding: var(--space-2);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  scrollbar-width: thin;
  scrollbar-color: rgba(var(--v-theme-on-dark-surface), 0.4) transparent;
}

.picture-text:hover {
  scrollbar-color: rgba(var(--v-theme-on-dark-surface), 0.55) transparent;
}

.picture-text-line {
  display: flex;
  flex-wrap: wrap;
  column-gap: 0.6ch;
  padding: var(--space-1) 0;
}

.picture-text-word {
  font: inherit;
  color: inherit;
  border-radius: var(--radius-sm);
  padding: var(--space-1) var(--space-2);
  box-shadow: inset 0 0 0 1px transparent;
}

.picture-text-word:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}

/* Matched by the search: underlined. Selected: the olive wash and ring. The
   two never share a mark, so a matched word can also be selected. */
.picture-text-word--match {
  text-decoration: underline dotted;
  text-underline-offset: 3px;
  text-decoration-thickness: 1.5px;
}

/* The dark theme's --active-wash, spelled out: this surface is dark in both
   themes, and the light theme's token is built on the deep olive. */
.picture-text-word--selected {
  background: rgba(var(--v-theme-dark-surface-primary), 0.2);
  box-shadow: inset 0 0 0 1px rgb(var(--v-theme-dark-surface-primary));
}

.picture-text-selection {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: 28px;
  margin-top: var(--space-2);
  font-size: var(--text-xs);
  color: rgba(
    var(--v-theme-on-dark-surface),
    var(--opacity-text-secondary)
  );
}

.picture-text-selection-words {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
  font-weight: var(--weight-semibold);
  color: rgb(var(--v-theme-on-dark-surface));
}

.picture-text-mini {
  display: inline-flex;
  align-items: center;
  flex: none;
  height: var(--control-h-sm);
  padding: 0 var(--space-3);
  border-radius: var(--radius-sm);
  border: 1px solid rgba(var(--v-theme-on-dark-surface), 0.2);
  color: rgb(var(--v-theme-on-dark-surface));
}

.picture-text-reading {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-1) var(--space-2);
  font-family: var(--font-ui);
  color: rgba(
    var(--v-theme-on-dark-surface),
    var(--opacity-text-secondary)
  );
}

.section-meta-btn[aria-disabled="true"] {
  cursor: progress;
}

.picture-text-mini:hover {
  background: rgba(var(--v-theme-on-dark-surface), 0.16);
}

.description-editor--sentinel textarea {
  font-style: italic;
  opacity: var(--opacity-text-secondary);
  cursor: default;
}
</style>
