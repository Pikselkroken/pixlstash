<template>
  <!-- Tagging a selection, from the grid's rail or a review card: the tag
       field T puts the caret in, its completions, the selection's tags and
       the tags the tagger rejected for it. Several pictures' chips are tinted
       by how many of them carry the tag (ink); one picture's by how sure the
       tagger was (teal); anomaly tags wear the error hue at the front. -->
  <div ref="rootRef" class="rail-tags" :class="{ 'rail-tags--pane': pane }">
    <div class="rail-tags__top">
    <slot name="lead" />
    <div
      v-if="!readOnly"
      class="rail-tags__compose"
      :class="{ 'rail-tags__compose--keys': tagKeys }"
    >
      <!-- The list lies over what follows, so it never moves the tags: a
           press on one closes it, and a list in the flow pulled the tag up
           from under the pointer before the click. -->
      <div class="rail-tags__combo">
        <div
          class="rail-tags__field"
          :class="{ 'rail-tags__field--focus': focused }"
          @mousedown.self.prevent="focus()"
        >
          <v-icon size="16" aria-hidden="true">mdi-tag-plus-outline</v-icon>
          <input
            ref="inputRef"
            v-model="draft"
            class="rail-tags__input"
            :placeholder="many ? `Add a tag to all ${n}` : 'Add a tag'"
            :aria-label="many ? `Add a tag to all ${n}` : 'Add a tag'"
            aria-keyshortcuts="T"
            autocomplete="off"
            spellcheck="false"
            role="combobox"
            aria-autocomplete="list"
            :aria-controls="listId"
            :aria-expanded="suggestionsOpen ? 'true' : 'false'"
            :aria-activedescendant="activeId"
            @focus="onFocus"
            @blur="focused = false"
            @keydown="onKey"
          />
          <template v-if="focused && draft.trim()">
            <span v-if="many" class="rail-tags__to">to all {{ n }}</span>
            <KeyCap k="Enter" class="fm-kbd" aria-hidden="true" />
          </template>
          <kbd v-else-if="!focused" class="fm-kbd" aria-hidden="true">T</kbd>
        </div>
        <div
          v-if="suggestionsOpen"
          :id="listId"
          class="rail-tags__sugg"
          role="listbox"
          :aria-label="query ? 'Tag suggestions' : 'Recent tags'"
        >
          <!-- mousedown only keeps the field focused; the click picks. -->
          <span
            v-for="(item, i) in suggestions"
            :id="`${listId}-${i}`"
            :key="item.tag"
            class="rail-chip rail-chip--sugg"
            :class="{ 'rail-chip--on': i === suggestionIndex }"
            role="option"
            :aria-selected="i === suggestionIndex ? 'true' : 'false'"
            @mousedown.prevent
            @click="pick(item)"
          >
            <span
              ><mark>{{ item.tag.slice(0, query.length) }}</mark
              >{{ item.tag.slice(query.length) }}</span
            >
            <span class="rail-chip__n">{{ item.note }}</span>
            <!-- The completion Tab will take, marked on the chip itself. -->
            <kbd v-if="query && i === tabTarget" class="fm-kbd" aria-hidden="true"
              >Tab</kbd
            >
          </span>
        </div>
      </div>
      <p v-if="tagError" class="rail-tags__note rail-tags__note--error" role="alert">
        {{ tagError }}
      </p>
      <p v-else-if="retagNote" class="rail-tags__note" role="status">
        {{ retagNote }}
      </p>
      <TagKeyRows
        v-if="tagKeys && n === 1"
        ref="keyRowsRef"
        v-bind="keyRows"
        :typing="focused"
        @toggle="onKeyToggle"
      />
    </div>
    <TagKeyRows v-else-if="tagKeys && n === 1 && !isReadOnly" locked v-bind="keyRows" />
    </div>

    <component :is="pane ? FoldList : 'div'" v-bind="pane ? { hold } : {}">

    <!-- A rejected chip dropped here is accepted; a tag dropped on Rejected
         below is removed and rejected: the ✓ and × as one drag. The folded
         head takes the drop too. -->
    <FoldSection
      name="tags"
      label="Tags"
      :count="applied.length || null"
      :rank="5"
      :class="{ 'rail-tags__section--drop': dropOn === 'applied' }"
      @dragover="onDragOver('applied', $event)"
      @dragleave="onDragLeave('applied', $event)"
      @drop.prevent="onDrop('applied')"
    >
      <template #summary>
        <v-icon
          v-if="applied[0]?.anomaly"
          class="rail-tags__summary-warn"
          size="13"
          aria-hidden="true"
          >mdi-alert-outline</v-icon
        >{{ tagsSummary }}
      </template>
      <template #actions>
      <template v-if="selbarOn === 'applied'">
    <div
      class="rail-tags__selbar"
      role="toolbar"
      aria-label="Selected tags"
    >
      <span class="rail-tags__selcount" role="status"
        >{{ selectedLabels.length }} selected</span
      >
      <button
        class="rail-ib"
        type="button"
        aria-label="Copy selected tags"
        @click="copySelection"
      >
        <Tooltip text="Copy (Ctrl+C)" activator="parent" :describe="false" />
        <v-icon size="16">mdi-content-copy</v-icon>
      </button>
      <button
        class="rail-ib"
        type="button"
        aria-label="Clear selection"
        @click="clearSelection"
      >
        <Tooltip text="Clear selection (Esc)" activator="parent" :describe="false" />
        <v-icon size="16">mdi-selection-off</v-icon>
      </button>
    </div>
      </template>
      <template v-else>
      <button
        v-if="hasGroups"
        class="rail-ib"
        :class="{ 'rail-ib--on': showGroups }"
        type="button"
        aria-label="Show by group"
        :aria-pressed="showGroups ? 'true' : 'false'"
        @click="tagGroups.setRailView(showGroups ? 'list' : 'groups')"
      >
        <Tooltip text="Show by group" activator="parent" :describe="false" />
        <v-icon size="16">mdi-format-list-group</v-icon>
      </button>
      <button
        v-if="!many && applied.length"
        class="rail-ib"
        type="button"
        aria-label="Copy all tags"
        @click="tagClipboard.copyTags(applied.map((t) => t.name))"
      >
        <Tooltip text="Copy all tags" activator="parent" :describe="false" />
        <v-icon size="16">mdi-content-copy</v-icon>
      </button>
      <button
        v-if="!readOnly && clipboardCount"
        class="rail-ib"
        type="button"
        :aria-label="pasteLabel"
        @click="pasteClipboard"
      >
        <Tooltip :text="pasteTooltip" activator="parent" :describe="false" />
        <v-icon size="16">mdi-clipboard-outline</v-icon>
      </button>
      <span v-if="!readOnly" class="rail-split">
        <button
          class="rail-ib"
          type="button"
          :aria-label="retagLabel"
          :disabled="retagging"
          @click="retag()"
        >
          <Tooltip :text="retagLabel" activator="parent" :describe="false" />
          <v-icon size="16">mdi-auto-fix</v-icon>
        </button>
        <v-menu
          v-model="taggerMenuOpen"
          :close-on-content-click="true"
          location="bottom end"
        >
          <template #activator="{ props: menuProps }">
            <button
              class="rail-ib rail-ib--chevron"
              type="button"
              aria-label="Generate tags with a specific tagger"
              :disabled="retagging"
              v-bind="menuProps"
              @click="fetchTaggers"
            >
              <Tooltip
                text="Generate tags with a specific tagger…"
                activator="parent"
                :describe="false"
              />
              <v-icon size="14">mdi-menu-down</v-icon>
            </button>
          </template>
          <div
            class="ctx-menu"
            role="menu"
            tabindex="-1"
            style="min-width: 180px"
            @keydown="onMenuKeydown"
          >
            <button
              v-if="taggersLoading"
              type="button"
              class="ctx-item"
              role="menuitem"
              disabled
            >
              Loading…
            </button>
            <template v-else>
              <button
                v-for="plugin in taggers"
                :key="plugin.name"
                type="button"
                class="ctx-item"
                role="menuitem"
                @click="retag(plugin.name)"
              >
                {{ plugin.display_name || plugin.name }}
              </button>
              <button
                v-if="!taggers.length"
                type="button"
                class="ctx-item"
                role="menuitem"
                disabled
              >
                No taggers available
              </button>
            </template>
          </div>
        </v-menu>
      </span>
      </template>
      </template>
    <div class="rail-tags__body rail-tags__applied">
      <p v-if="locked && lockNote" class="rail-tags__note">
        <Tooltip :text="lockNote" activator="parent" />
        <v-icon size="12">mdi-lock-outline</v-icon>
        Locked - read-only. Unlock the set to edit.
      </p>
      <p v-if="tagDataLoading" class="rail-tags__note">Reading tags…</p>
      <p v-else-if="tagReadFailed" class="rail-tags__note rail-tags__note--error">
        Couldn't read {{ many ? "these pictures'" : "this picture's" }} tags.
      </p>
      <p v-else-if="!applied.length" class="rail-tags__note">No tags yet.</p>
      <div v-else :class="{ 'rail-tags__groups': showGroups }">
        <!-- Flat: one block with no heading. By group: one block per heading,
             folded ones keep theirs and drop their chips. -->
        <div
          v-for="block in shownBlocks"
          :key="block.key"
          class="rail-tags__group"
          :class="{ 'rail-tags__group--drop': block.heading && dropOn === groupDropKey(block) }"
          :data-group="block.heading ? block.key : undefined"
          @dragover="onGroupDragOver(block, $event)"
          @dragleave="onGroupDragLeave(block, $event)"
          @drop="onGroupDrop(block, $event)"
        >
          <div v-if="block.heading" class="rail-tags__group-head">
            <button
              class="rail-tags__group-toggle"
              type="button"
              :aria-expanded="tagGroups.isCollapsed(block.id) ? 'false' : 'true'"
              :aria-controls="tagGroups.isCollapsed(block.id) ? undefined : `${tagsPanelId}-${block.key}`"
              @click="tagGroups.toggleCollapsed(block.id)"
            >
              <Tooltip :text="block.name" activator="parent" :describe="false" />
              <span class="rail-tags__group-name">{{ block.name }}</span>
              <span v-if="tagGroups.isCollapsed(block.id)" class="rail-sec__count">{{
                block.all.length.toLocaleString()
              }}</span>
            </button>
            <span
              v-if="tagGroups.isCollapsed(block.id) && block.all.some((t) => t.anomaly)"
              class="rail-chip__warn-wrap"
            >
              <Tooltip text="Holds an anomaly tag" activator="parent" :describe="false" />
              <v-icon class="rail-chip__warn" size="13" aria-hidden="true"
                >mdi-alert-outline</v-icon
              >
            </span>
            <button
              class="rail-ib rail-tags__group-copy"
              type="button"
              :aria-label="copyGroupLabel(block)"
              @click="tagClipboard.copyTags(block.all.map((t) => t.name))"
            >
              <Tooltip :text="copyGroupLabel(block)" activator="parent" :describe="false" />
              <v-icon size="16">mdi-content-copy</v-icon>
            </button>
          </div>
          <div
            v-if="!(block.heading && tagGroups.isCollapsed(block.id))"
            :id="block.heading ? `${tagsPanelId}-${block.key}` : undefined"
            class="rail-tags__chips"
          >
            <span
              v-for="t in block.chips"
              :key="t.name"
              class="rail-chip"
              :class="{
                'rail-chip--conf': !many && !t.anomaly,
                'rail-chip--anomaly': t.anomaly,
                'rail-chip--neutral': chipNeutral(t),
                'rail-chip--selected': isSelected(t.name),
                'rail-chip--remove-hot': removeHot && isSelected(t.name),
                'rail-chip--source': isDragSource('applied', t.name),
              }"
              :style="chipStyle(t)"
              :data-tag="t.name"
              :draggable="readOnly ? undefined : 'true'"
              @dragstart="onDragStart('applied', t.name, $event)"
              @dragend="onDragEnd"
              @contextmenu="onAppliedContextMenu(t, $event)"
              @mouseenter="hoverTag(t.name)"
              @mouseleave="hoverTag(null)"
            >
              <Tooltip :text="chipTip(t)" activator="parent" />
              <v-icon v-if="t.anomaly" class="rail-chip__warn" size="13"
                >mdi-alert-outline</v-icon
              >
              <!-- The object detector found it: pointing at it draws its box. -->
              <v-icon
                v-if="isBoxed(t.name)"
                class="rail-chip__box"
                size="12"
                aria-hidden="true"
                >mdi-vector-square</v-icon
              >
              <!-- A click selects the chip, except on a part-tinted one, where
                   it adds the tag to the rest; a modifier selects there too.
                   The Menu key and Shift+F10 open the chip's menu. -->
              <button
                class="rail-chip__label"
                type="button"
                :aria-label="
                  addsToRest(t)
                    ? `Add ${t.label} to the other ${totalWithTagData - t.count}`
                    : undefined
                "
                :aria-pressed="addsToRest(t) ? undefined : String(isSelected(t.name))"
                :disabled="addsToRest(t) && tagActionLoading.includes(t.name)"
                @click="onChipLabelClick(t, $event)"
                @keydown="onAppliedChipKey(t, $event)"
              >
                {{ t.label }}
              </button>
              <span v-if="many" class="visually-hidden"
                >, on {{ t.count }} of {{ totalWithTagData }}</span
              >
              <button
                v-if="!readOnly"
                class="rail-chip__x"
                type="button"
                :aria-label="removeLabel(t)"
                :disabled="tagActionLoading.includes(t.name)"
                @click="onRemoveClick(t, $event)"
                @mouseenter="removeHot = isSelected(t.name)"
                @mouseleave="removeHot = false"
              >
                <v-icon size="12">mdi-close</v-icon>
              </button>
            </span>
          </div>
        </div>
      </div>
      <button
        v-if="hiddenSingles && !showSingles"
        class="rail-tags__more"
        type="button"
        @click="showSingles = true"
      >
        + {{ hiddenSingles }} more on one picture
      </button>
      <p v-if="tagDataCapped" class="rail-tags__note">
        Counts cover all {{ n.toLocaleString() }} selected.
      </p>
    </div>
    </FoldSection>

    <FoldSection
      v-if="showRejected"
      name="rejected"
      label="Rejected"
      :count="rejected.length || null"
      :rank="3"
      :class="{ 'rail-tags__section--drop': dropOn === 'rejected' }"
      @dragover="onDragOver('rejected', $event)"
      @dragleave="onDragLeave('rejected', $event)"
      @drop.prevent="onDrop('rejected')"
    >
      <template #summary>{{ rejectedSummary }}</template>
      <template #actions>
        <template v-if="selbarOn === 'rejected'">
    <div
      class="rail-tags__selbar"
      role="toolbar"
      aria-label="Selected tags"
    >
      <span class="rail-tags__selcount" role="status"
        >{{ selectedLabels.length }} selected</span
      >
      <button
        class="rail-ib"
        type="button"
        aria-label="Copy selected tags"
        @click="copySelection"
      >
        <Tooltip text="Copy (Ctrl+C)" activator="parent" :describe="false" />
        <v-icon size="16">mdi-content-copy</v-icon>
      </button>
      <button
        class="rail-ib"
        type="button"
        aria-label="Clear selection"
        @click="clearSelection"
      >
        <Tooltip text="Clear selection (Esc)" activator="parent" :describe="false" />
        <v-icon size="16">mdi-selection-off</v-icon>
      </button>
    </div>
      </template>
        <button
          v-else-if="rejected.length"
          class="rail-ib"
          type="button"
          aria-label="Copy all rejected tags"
          @click="tagClipboard.copyTags(rejected.map((p) => p.tag))"
        >
          <Tooltip text="Copy all rejected tags" activator="parent" :describe="false" />
          <v-icon size="16">mdi-content-copy</v-icon>
        </button>
      </template>
      <div class="rail-tags__body rail-tags__rejected">
        <p
          v-if="predictionReadFailed"
          class="rail-tags__note rail-tags__note--error"
        >
          Some pictures' rejected tags couldn't be read.
        </p>
        <p v-if="tagDataCapped" class="rail-tags__note">
          Rejected tags of the first {{ MAX_TAG_FETCH }}.
        </p>
        <div v-if="shownRejected.length" class="rail-tags__chips">
          <span
            v-for="p in shownRejected"
            :key="p.tag"
            class="rail-chip rail-chip--quiet"
            :class="{
              'rail-chip--anomaly-quiet': p.anomaly,
              'rail-chip--selected': isSelected(p.tag),
            }"
            :data-tag="p.tag"
            :draggable="readOnly ? undefined : 'true'"
            @dragstart="onDragStart('rejected', p.tag, $event)"
            @dragend="onDragEnd"
            @contextmenu="onChipContextMenu(p.tag, $event)"
          >
            <Tooltip :text="rejectedTip(p)" activator="parent" />
            <v-icon v-if="p.anomaly" class="rail-chip__warn" size="13"
              >mdi-alert-outline</v-icon
            >
            <button
              class="rail-chip__label"
              type="button"
              :aria-pressed="String(isSelected(p.tag))"
              @click="toggleSelected(p.tag)"
            >
              {{ p.tag }}
            </button>
            <span class="rail-chip__n">{{ p.note }}</span>
            <button
              v-if="!readOnly"
              class="rail-chip__x"
              type="button"
              :aria-label="
                many ? `Accept ${p.tag} on ${p.count}` : `Accept ${p.tag}`
              "
              :disabled="predActionLoading.includes(p.tag)"
              @click="onAcceptClick(p, $event)"
            >
              <v-icon size="12">mdi-check</v-icon>
            </button>
          </span>
        </div>
        <button
          v-if="faintRejected"
          class="rail-tags__more"
          type="button"
          :aria-expanded="showFaint ? 'true' : 'false'"
          @click="showFaint = !showFaint"
        >
          {{
            showFaint
              ? `Hide those under ${FAINT_PCT}%`
              : `+ ${faintRejected} under ${FAINT_PCT}%`
          }}
        </button>
      </div>
    </FoldSection>
    <slot name="sections" />
    </component>

    <!-- The chip menu: right-click, the Menu key or Shift+F10 on a chip. The
         keyboard and no-drag path to Move to group, and the only way to make
         the first group. Read-only leaves Copy and Select all in group. -->
    <v-menu
      v-model="contextOpen"
      :target="contextAt"
      location="bottom end"
      origin="top start"
      :offset="2"
      :close-on-content-click="false"
      @after-enter="focusMenu"
    >
      <div
        ref="menuRef"
        class="ctx-menu rail-tags__menu"
        role="menu"
        aria-label="Tag"
        tabindex="-1"
        @keydown="onMenuKey"
      >
        <button type="button" class="ctx-item" role="menuitem" @click="menuCopy">
          <span class="ctx-icon" aria-hidden="true"></span>
          <span class="ctx-label-text">Copy</span>
          <span class="ctx-shortcut">Ctrl C</span>
        </button>
        <button
          type="button"
          class="ctx-item"
          role="menuitem"
          @click="menuSelectGroup"
        >
          <span class="ctx-icon" aria-hidden="true"></span>
          <span class="ctx-label-text">Select all in group</span>
        </button>
        <template v-if="!readOnly">
          <div class="ctx-sep" role="separator"></div>
          <div class="ctx-submenu-wrap" @mouseenter="openSub">
            <button
              ref="moveRowRef"
              type="button"
              class="ctx-item"
              role="menuitem"
              aria-haspopup="menu"
              :aria-expanded="subOpen ? 'true' : 'false'"
              @click="openSub"
              @keydown="onMoveRowKey"
            >
              <span class="ctx-icon" aria-hidden="true"></span>
              <span class="ctx-label-text">Move to group</span>
              <v-icon class="ctx-arrow" aria-hidden="true">mdi-chevron-right</v-icon>
            </button>
            <div
              v-if="subOpen"
              v-submenu-fit
              class="ctx-submenu"
              role="menu"
              aria-label="Move to group"
              tabindex="-1"
              @keydown.stop="onSubKey"
            >
              <button
                v-for="group in tagGroups.groups"
                :key="group.id"
                type="button"
                class="ctx-item"
                role="menuitemradio"
                :aria-checked="currentGroup === group.id ? 'true' : 'false'"
                @click="menuMove(group.id)"
              >
                <span class="ctx-icon" aria-hidden="true"></span>
                <span class="ctx-label-text">{{ group.name }}</span>
                <v-icon v-if="currentGroup === group.id" class="ctx-check" aria-hidden="true"
                  >mdi-check</v-icon
                >
              </button>
              <button
                type="button"
                class="ctx-item"
                role="menuitemradio"
                :aria-checked="currentGroup === null ? 'true' : 'false'"
                @click="menuMove(null)"
              >
                <span class="ctx-icon" aria-hidden="true"></span>
                <span class="ctx-label-text">Ungrouped</span>
                <v-icon v-if="currentGroup === null" class="ctx-check" aria-hidden="true"
                  >mdi-check</v-icon
                >
              </button>
              <div class="ctx-sep" role="separator"></div>
              <button
                v-if="!naming"
                ref="newRowRef"
                type="button"
                class="ctx-item"
                role="menuitem"
                @click="startNaming"
              >
                <span class="ctx-icon" aria-hidden="true"></span>
                <span class="ctx-label-text">New group…</span>
              </button>
              <form v-else class="rail-tags__naming" @submit.prevent="commitNaming">
                <input
                  ref="nameInputRef"
                  v-model="newGroupName"
                  class="rail-tags__naming-input"
                  type="text"
                  aria-label="New group name"
                  placeholder="Group name"
                  autocomplete="off"
                  spellcheck="false"
                  @keydown.esc.stop.prevent="!isImeKey($event) && cancelNaming()"
                />
              </form>
            </div>
          </div>
          <div class="ctx-sep" role="separator"></div>
          <button
            type="button"
            class="ctx-item ctx-item--danger"
            role="menuitem"
            @click="menuRemove"
          >
            <span class="ctx-icon" aria-hidden="true"></span>
            <span class="ctx-label-text">{{ removeText }}</span>
          </button>
        </template>
      </div>
    </v-menu>

    <!-- The drop label, on the tooltip surface beside the heading under the
         pointer. Teleported, so it takes the page's inks in either pane. -->
    <Teleport to="body">
      <div
        v-if="dropTip"
        class="rail-tags__droptip"
        role="status"
        :style="{ left: `${dropTip.x}px`, top: `${dropTip.y}px` }"
      >
        {{ dropTip.text }}
      </div>
    </Teleport>
  </div>
</template>

<script>
const listSerial = { n: 0 };
</script>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { isReadOnly, newOperationBatchId } from "../../utils/apiClient";
import { listTaggers } from "../../api/taggers";
import { resetPicturesTags } from "../../api/pictures";
import { confirmRetag } from "../../composables/confirmRetag";
import {
  MAX_TAG_FETCH,
  useSelectionTags,
} from "../../composables/useSelectionTags";
import {
  splitTagText,
  useTagClipboardStore,
} from "../../stores/useTagClipboardStore";
import { useFilterListsStore } from "../../stores/useFilterListsStore";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useTagGroupsStore } from "../../stores/useTagGroupsStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import { useWsStore } from "../../stores/useWsStore";
import { openSection } from "../../composables/useFoldSections";
import { useContextMenuAt } from "../../composables/useContextMenuAt";
import { useConfirm } from "../../composables/useConfirm";
import { errorDetail } from "../../utils/apiError";
import { hasNativeCopyContext, isTypingTarget } from "../../utils/dom.js";
import { formatSentinelTag, isSentinelTag } from "../../utils/tags.js";
import { chipText, colourKey, NEUTRAL_KEYS } from "../../utils/tagColour.js";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import { bareLetter } from "../../utils/shortcutKeys.js";
import { withRecent } from "../../utils/recentValues";
import { vSubmenuFit } from "../../utils/submenuFit";
import { useTagShortcuts } from "../../composables/useTagShortcuts";
import KeyCap from "../widgets/KeyCap.vue";
import FoldList from "../widgets/FoldList.vue";
import FoldSection from "../widgets/FoldSection.vue";
import TagKeyRows from "./TagKeyRows.vue";
import Tooltip from "../widgets/Tooltip.vue";
import { isImeKey } from "../../utils/keyboard";

const props = defineProps({
  /** The pictures being tagged, in selection order. */
  ids: { type: Array, required: true },
  /** One picture frozen by a locked set: shown, never edited. */
  locked: { type: Boolean, default: false },
  lockNote: { type: String, default: "" },
  /** The grid's rail: T (`useSidebarStore.requestTagField`) focuses this field. */
  takesTagKey: { type: Boolean, default: false },
  /** Put the caret in the field on mount (a review card's Tag manually). */
  autofocus: { type: Boolean, default: false },
  /**
   * Lower-cased labels the object detector found (the lightbox): those chips
   * carry a box glyph, and pointing at one emits `hover-tag`.
   */
  boxedTags: { type: Set, default: () => new Set() },
  /** The lightbox: the rows for the tags of its Q and R (`TagKeyRows`). */
  tagKeys: { type: Boolean, default: false },
  /**
   * The whole of a picture pane: `lead` stands over the field, `sections`
   * follow Tags and Rejected, and all of them fold (`FoldList`). Without it
   * (a review card) the two are plain headings.
   */
  pane: { type: Boolean, default: false },
  /** The next picture is being read: the sections keep their height. */
  hold: { type: Boolean, default: false },
});

/**
 * `tags-applied` after a change, for the grid to refresh what shows tags;
 * `leave` when Esc leaves the field with nothing left to dismiss;
 * `hover-tag` with the boxed tag pointed at, or null.
 */
const emit = defineEmits(["tags-applied", "leave", "hover-tag"]);

// Clicking to select changes the selection once per click; several pictures'
// reads wait for it to settle rather than going out for every step of it.
const SETTLE_MS = 250;
const SUGGESTIONS = 6;
// The tags last added from the field, newest first, one list per library.
const RECENT_TAGS_KEY = "pixlstash:recentTags:";
// Rejections fainter than this are folded behind a link; anomalies never are.
const FAINT_PCT = 25;

const sidebarStore = useSidebarStore();
const userPrefsStore = useUserPrefsStore();
const wsStore = useWsStore();
const tagClipboard = useTagClipboardStore();
const tagGroups = useTagGroupsStore();
const tagsPanelId = `rail-tags-panel-${(listSerial.n += 1)}`;
const hasGroups = computed(() => tagGroups.hasGroups);
const showGroups = computed(
  () => hasGroups.value && tagGroups.railView === "groups",
);

const readOnly = computed(() => isReadOnly.value || props.locked);
const pictureIds = computed(() =>
  props.ids.map(Number).filter((id) => Number.isFinite(id) && id > 0),
);
const n = computed(() => pictureIds.value.length);
const many = computed(() => n.value > 1);

const {
  fetchedPredictionData,
  predictionReadFailed,
  confidenceByTag,
  tagDataLoading,
  predictionLoading,
  tagReadFailed,
  tagDataCapped,
  tagActionLoading,
  predActionLoading,
  tagError,
  predictionAcceptanceThreshold,
  labelThresholds,
  totalWithTagData,
  tagsOnAll,
  tagsOnSome,
  aggregatedPredictions,
  fetchSelectedImageTags,
  fetchSelectedImagePredictions,
  refreshSelectionTags,
  removeTagFromAll,
  addTagToRemaining,
  addTagsToAll,
  confirmPredictionOnAll,
} = useSelectionTags(() => props.ids, {
  onApplied: (payload) => emit("tags-applied", payload),
});

// ── Reads ────────────────────────────────────────────────────────────────────
// What every mount completes against and marks as anomalies, shared with the
// search field.
const filterLists = useFilterListsStore();
const library = computed(() => filterLists.lists.tags);
const anomalies = computed(
  () => new Set(filterLists.lists.anomalies.map(fold).filter(Boolean)),
);

async function fetchAnomalies() {
  try {
    await filterLists.load("anomalies");
  } catch (e) {
    console.warn("Couldn't read the anomaly tags; none are marked", e);
  }
}

async function fetchLibrary({ force = false } = {}) {
  try {
    await filterLists.load("tags", { force });
  } catch (e) {
    console.warn("Couldn't read the tag list; completions stay as they were", e);
  }
}

// ── The chips ────────────────────────────────────────────────────────────────
const fold = (name) => String(name || "").trim().toLowerCase();
const isAnomaly = (name) => anomalies.value.has(fold(name));
const isBoxed = (name) => props.boxedTags.has(fold(name));

// The reader's hidden tags, while their filter is on. A tag added here stays
// in sight until the selection changes, or it would vanish as it is typed.
const keptInSight = ref(new Set());
const hiddenTagKeys = computed(() =>
  userPrefsStore.applyTagFilter
    ? new Set((userPrefsStore.hiddenTags || []).map(fold).filter(Boolean))
    : new Set(),
);
const isHidden = (name) =>
  hiddenTagKeys.value.has(fold(name)) && !keptInSight.value.has(fold(name));

function keepInSight(names) {
  const next = new Set(keptInSight.value);
  for (const name of names) next.add(fold(name));
  keptInSight.value = next;
}

/**
 * Every applied tag with its strength: coverage for several (the share of
 * them that carry it), the tagger's confidence for one (1 for a tag added by
 * hand). Anomalies first, then the strongest.
 */
const applied = computed(() => {
  const total = totalWithTagData.value || 1;
  return [...tagsOnAll.value, ...tagsOnSome.value]
    .filter((t) => !isHidden(t.name))
    .map((t) => {
      const confidence = confidenceByTag.value.get(t.name.trim().toLowerCase());
      return {
        ...t,
        label: formatSentinelTag(t.name),
        anomaly: isAnomaly(t.name),
        confidence,
        tint: many.value ? t.count / total : (confidence ?? 1),
      };
    })
    .sort(
      (a, b) =>
        b.anomaly - a.anomaly ||
        b.tint - a.tint ||
        a.name.localeCompare(b.name),
    );
});

// Colour-named tags fill with their colour (tagColour.js). The text ink depends
// on the surface behind the chip, which the host decides: the rail's own, or the
// lightbox's dark pane. So read the nearest opaque background once a mount and
// again when the theme changes; a chip never reads its own ground.
const ground = ref(null);
const darkTheme = ref(false);

function opaqueBehind(el) {
  for (let node = el; node; node = node.parentElement) {
    const m = getComputedStyle(node).backgroundColor.match(/^rgba?\(([^)]+)\)$/);
    if (!m) continue;
    const [r, g, b, a = 1] = m[1].split(",").map(Number);
    if (a >= 1) return [r, g, b];
  }
  return null;
}

function readGround() {
  darkTheme.value = document.documentElement.classList.contains(
    "v-theme--pixlStashDark",
  );
  ground.value = opaqueBehind(rootRef.value);
}

onMounted(readGround);
watch(
  () => userPrefsStore.themeMode,
  () => nextTick(readGround),
);

/**
 * The chip's inline custom properties. An applied tag that names a colour
 * takes its `--tag-*` fill and the ink its alpha needs over this ground; every
 * other chip, anomalies included, carries only its tint, as before.
 */
function chipStyle(t) {
  const style = { "--tint": t.tint };
  const key = t.anomaly ? null : colourKey(t.name);
  if (!key) return style;
  const { ink } = chipText(key, t.tint, !many.value, ground.value, darkTheme.value);
  style["--ink"] = `var(--tag-${key})`;
  style["--chip-ink"] = ink.join(", ");
  return style;
}

/** Black and white chips draw an on-surface edge; see `.rail-chip--neutral`. */
const chipNeutral = (t) =>
  !t.anomaly && NEUTRAL_KEYS.has(colourKey(t.name));

// On three or more, the long tail of tags on just one picture folds behind a
// link; anomalies never fold.
const showSingles = ref(false);
const folds = (t) =>
  totalWithTagData.value > 2 && t.count === 1 && !t.anomaly;
const hiddenSingles = computed(
  () => applied.value.filter(folds).length,
);
const shownApplied = computed(() =>
  showSingles.value ? applied.value : applied.value.filter((t) => !folds(t)),
);

/** The group a tag is filed under, its id (null: Ungrouped). */
const groupIdOf = (name) => tagGroups.groupFor(name)?.id ?? null;

/**
 * The applied tags under one heading per group, in rail order and Ungrouped
 * last. `all` is every applied tag in the group (copied, counted); `chips` the
 * shown ones. Only headings with a shown chip are listed.
 */
const groupBlocks = computed(() => {
  const shown = new Set(shownApplied.value.map((t) => t.name));
  const byKey = new Map();
  for (const t of applied.value) {
    const group = tagGroups.groupFor(t.name);
    const key = group ? String(group.id) : "none";
    if (!byKey.has(key)) {
      byKey.set(key, {
        key,
        id: group ? group.id : null,
        heading: true,
        name: group ? group.name : "Ungrouped",
        all: [],
        chips: [],
      });
    }
    const block = byKey.get(key);
    block.all.push(t);
    if (shown.has(t.name)) block.chips.push(t);
  }
  const order = [...tagGroups.groups.map((g) => String(g.id)), "none"];
  return order.map((key) => byKey.get(key)).filter((b) => b && b.chips.length);
});

/** What the body draws: the groups, or one flat block with no heading. */
const shownBlocks = computed(() =>
  showGroups.value
    ? groupBlocks.value
    : [
        {
          key: "all",
          heading: false,
          all: applied.value,
          chips: shownApplied.value,
        },
      ],
);

const groupDropKey = (block) => `group:${block.key}`;

function copyGroupLabel(block) {
  const count = block.all.length;
  return `Copy the ${count.toLocaleString()} ${block.name} tag${count === 1 ? "" : "s"}`;
}

/** A chip being dragged leaves a dashed place where it was. */
const isDragSource = (from, name) =>
  drag.value?.from === from && drag.value.names.includes(name);

/**
 * ×: the tag goes from every selected picture and the tagger is told it was
 * wrong (the server records that with the removal), one gesture, so one undo
 * step. Several tags (a selection) are one gesture too. It never asks: the undo
 * notice turns amber for a large one (#3858).
 */
async function removeAndReject(...tags) {
  const batchId = newOperationBatchId();
  // All at once: each reads the pictures on screen as it starts, so one that
  // waited for the last would act on the picture stepped to meanwhile.
  await Promise.all(tags.map((t) => removeTagFromAll(t, { batchId })));
}

/**
 * A part-tinted chip's click adds it to the rest of the selection. Not past
 * the read cap: there "the rest" is every picture not read one by one, a
 * request each, so the click selects instead (#3323).
 */
const addsToRest = (t) =>
  !readOnly.value && !tagDataCapped.value && t.count < totalWithTagData.value;

function chipTip(t) {
  if (many.value) {
    const total = totalWithTagData.value;
    if (t.count === total) return `On all ${total}`;
    const rest = total - t.count;
    return !addsToRest(t)
      ? `On ${t.count} of ${total}`
      : `On ${t.count} of ${total} · click to add it to the other ${rest}`;
  }
  return t.confidence == null
    ? "Added by hand"
    : `Tagger: ${Math.round(t.confidence * 100)}% sure`;
}

const rejected = computed(() =>
  aggregatedPredictions.value
    .map((p) => ({
      ...p,
      anomaly: isAnomaly(p.tag),
      note: many.value
        ? `${p.count}/${fetchedPredictionData.value.length}`
        : `${Math.round(p.avgConf * 100)}%`,
    }))
    .sort((a, b) => b.anomaly - a.anomaly),
);

// Faint rejections fold behind a link; anomalies never do.
const showFaint = ref(false);
const isFaint = (p) => !p.anomaly && p.avgConf * 100 < FAINT_PCT;
const faintRejected = computed(() => rejected.value.filter(isFaint).length);
const shownRejected = computed(() =>
  showFaint.value ? rejected.value : rejected.value.filter((p) => !isFaint(p)),
);

// A folded head's one line: the first few, cut by the pane's edge.
const SUMMARY_TAGS = 8;
const tagsSummary = computed(() => {
  if (applied.value.length) {
    return applied.value.slice(0, SUMMARY_TAGS).map((t) => t.label).join(", ");
  }
  return tagDataLoading.value || tagReadFailed.value ? "" : "No tags yet";
});
const rejectedSummary = computed(() =>
  [...rejected.value]
    .sort((a, b) => b.avgConf - a.avgConf)
    .slice(0, SUMMARY_TAGS)
    .map((p) => p.tag)
    .join(", "),
);

// The section is only there with something to say. While the next picture is
// read it stays as it was, or its open list would close and open at each step.
const showRejected = ref(false);
watch(
  () => [
    rejected.value.length > 0 || predictionReadFailed.value,
    props.hold || predictionLoading.value,
  ],
  ([has, reading]) => {
    if (!reading) showRejected.value = has;
  },
  { immediate: true, flush: "sync" },
);

function rejectedTip(p) {
  const pct = Math.round(p.avgConf * 100);
  if (!many.value) {
    const perLabel = labelThresholds.value[p.tag];
    const threshold = Number.isFinite(perLabel)
      ? perLabel
      : Number(predictionAcceptanceThreshold.value) || 0.95;
    return `Rejected at ${pct}% (the tagger adds it from ${Math.round(threshold * 100)}%) · accept to add it`;
  }
  return `Rejected on ${p.count} of ${fetchedPredictionData.value.length}, ${pct}% on average · accept to add it to those ${p.count}`;
}

// ── Selection (#2139) ────────────────────────────────────────────────────────
// Chips picked to copy or remove together, labels in click order. Rejected
// chips select too, to copy; removal passes them over.
const selectedLabels = ref([]);
const hasSelection = computed(() => selectedLabels.value.length > 0);
// The selection's count and verbs take the place of a head's own verbs, so
// picking a chip moves nothing: on Tags when it holds an applied tag.
const selbarOn = computed(() => {
  if (!hasSelection.value) return null;
  return applied.value.some((t) => isSelected(t.name)) ? "applied" : "rejected";
});
// The pointer is on the × of a selected chip: every selected chip's × lights
// up, because that click removes the whole selection.
const removeHot = ref(false);

const isSelected = (label) => selectedLabels.value.includes(label);

function toggleSelected(label) {
  selectedLabels.value = isSelected(label)
    ? selectedLabels.value.filter((l) => l !== label)
    : [...selectedLabels.value, label];
}

function clearSelection() {
  selectedLabels.value = [];
  removeHot.value = false;
}

function onChipLabelClick(t, event) {
  const modified = event.ctrlKey || event.metaKey || event.shiftKey;
  if (addsToRest(t) && !modified) void addTagToRemaining(t);
  else toggleSelected(t.name);
}

/** A right-click selects the chip, so the selection bar is right there. */
function onChipContextMenu(label, event) {
  event.preventDefault();
  if (!isSelected(label)) selectedLabels.value = [...selectedLabels.value, label];
}

/** The selected chips that are applied tags, not rejected ones. */
const selectedApplied = () => applied.value.filter((t) => isSelected(t.name));

function copySelection() {
  return tagClipboard.copyTags([...new Set(selectedLabels.value)]);
}

async function removeSelection() {
  const tags = selectedApplied();
  if (readOnly.value || !tags.length) return;
  clearSelection();
  await removeAndReject(...tags);
}

function removeLabel(t) {
  const n = selectedApplied().length;
  if (n > 1 && isSelected(t.name)) return `Remove ${n} selected tags (Del)`;
  return many.value ? `Remove ${t.label} from ${t.count}` : `Remove ${t.label}`;
}

/** A selected chip's × removes the whole selection. */
function onRemoveClick(t, event) {
  void keepChipFocus(event, () =>
    isSelected(t.name) ? removeSelection() : removeAndReject(t),
  );
}

/** ✓ on a rejected chip: the tag is added, and its chip leaves this list. */
function onAcceptClick(p, event) {
  void keepChipFocus(event, () => confirmPredictionOnAll(p));
}

/**
 * Run `action`, which may take away the chip `from` is in (a removal, or
 * accepting a rejected tag). If that leaves focus on the page, put it on the
 * chip now in the same place in the same list, the one before when it was
 * the last, or the tag field when the list is empty, so a keyboard user
 * goes on from where they were. A mouse click (its `detail` counts it) leaves
 * focus on the page: the next key is the lightbox's or the grid's.
 */
async function keepChipFocus(event, action, from = document.activeElement) {
  if (event.detail) return action();
  const chipEl = from?.closest?.(".rail-chip");
  const list = chipEl?.closest(".rail-tags__applied, .rail-tags__rejected");
  if (!list || !rootRef.value?.contains(list)) return action();
  const listSel = list.classList.contains("rail-tags__applied")
    ? ".rail-tags__applied"
    : ".rail-tags__rejected";
  const index = [...list.querySelectorAll(".rail-chip")].indexOf(chipEl);
  const part = from.classList.contains("rail-chip__x")
    ? ".rail-chip__x"
    : ".rail-chip__label";
  try {
    return await action();
  } finally {
    await nextTick();
    const active = document.activeElement;
    const dropped = !active || active === document.body || active === from;
    if (dropped && from.isConnected) from.focus();
    else if (dropped) {
      const chips = rootRef.value?.querySelectorAll(`${listSel} .rail-chip`);
      const near = chips?.[Math.min(index, chips.length - 1)];
      const to =
        near?.querySelector(part) ??
        near?.querySelector(".rail-chip__label") ??
        inputRef.value;
      to?.focus();
    }
  }
}

// ── The chip menu ────────────────────────────────────────────────────────────
// Opened at a point (`useContextMenuAt`, as the grid's selection bar does), so
// the chip that asked gets its focus back on close. It acts on the applied
// chips selected when it opened: the chip itself is selected first, as a
// right-click always selected it.
const { contextOpen, contextAt, openContextMenu } = useContextMenuAt();
// The chip label the menu opened from: Remove keeps focus near it.
let chipMenuTrigger = null;
const menuRef = ref(null);
const moveRowRef = ref(null);
const newRowRef = ref(null);
const nameInputRef = ref(null);
const menuTag = ref("");
const menuNames = ref([]);
const subOpen = ref(false);
const naming = ref(false);
const newGroupName = ref("");
let namingBusy = false;

/** The group every chip the menu acts on shares: its id, or undefined when they differ. */
const currentGroup = computed(() => {
  const ids = menuNames.value.map(groupIdOf);
  return ids.every((id) => id === ids[0]) ? ids[0] : undefined;
});

const removeText = computed(() => {
  const count = menuNames.value.length;
  const verb = count > 1 ? `Remove ${count} tags` : "Remove";
  return many.value ? `${verb} from all ${n.value}` : `${verb} from picture`;
});

/**
 * Open the chip menu for `t`, selecting it first. `trigger` is the element
 * focus goes back to on close.
 */
function openChipMenu(t, x, y, trigger) {
  chipMenuTrigger = trigger;
  if (!isSelected(t.name)) selectedLabels.value = [...selectedLabels.value, t.name];
  menuTag.value = t.name;
  menuNames.value = selectedApplied().map((a) => a.name);
  subOpen.value = false;
  naming.value = false;
  newGroupName.value = "";
  openContextMenu(x, y, trigger);
}

/** Right-click on an applied chip: the menu at the pointer. */
function onAppliedContextMenu(t, event) {
  event.preventDefault();
  const label = event.currentTarget?.querySelector(".rail-chip__label");
  openChipMenu(t, event.clientX, event.clientY, label);
}

/** The Menu key, or Shift+F10, on a focused chip label: the menu under it. */
function onAppliedChipKey(t, event) {
  if (event.key !== "ContextMenu" && !(event.key === "F10" && event.shiftKey)) return;
  event.preventDefault();
  const rect = event.currentTarget.getBoundingClientRect();
  openChipMenu(t, rect.left, rect.bottom, event.currentTarget);
}

function focusMenu() {
  menuRef.value?.focus();
}

/** Escape closes the menu from anywhere in it; the rest is the roving rows'. */
function onMenuKey(event) {
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    contextOpen.value = false;
    return;
  }
  onMenuKeydown(event);
}

function openSub() {
  if (readOnly.value) return;
  subOpen.value = true;
}

function closeSub(focusRow) {
  subOpen.value = false;
  naming.value = false;
  newGroupName.value = "";
  if (focusRow) nextTick(() => moveRowRef.value?.focus());
}

/** Right moves into the submenu; Left and Escape come back out of it. */
function onMoveRowKey(event) {
  if (event.key !== "ArrowRight") return;
  event.preventDefault();
  event.stopPropagation();
  openSub();
  nextTick(() => menuRef.value?.querySelector(".ctx-submenu .ctx-item")?.focus());
}

function onSubKey(event) {
  // The naming field keeps its own keys (Left moves the caret, Esc cancels).
  if (event.target?.tagName === "INPUT") return;
  if (event.key === "ArrowLeft" || event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    closeSub(true);
    return;
  }
  onMenuKeydown(event);
}

function menuCopy() {
  contextOpen.value = false;
  copySelection();
}

/** Every shown chip in the chosen tag's group, Ungrouped included, selected. */
function menuSelectGroup() {
  const id = groupIdOf(menuTag.value);
  selectedLabels.value = shownApplied.value
    .filter((t) => groupIdOf(t.name) === id)
    .map((t) => t.name);
  contextOpen.value = false;
}

async function menuMove(groupId) {
  const names = [...menuNames.value];
  contextOpen.value = false;
  await tagGroups.moveTags(names, groupId);
}

async function menuRemove(event) {
  contextOpen.value = false;
  await keepChipFocus(event, removeSelection, chipMenuTrigger);
}

function startNaming() {
  naming.value = true;
  nextTick(() => nameInputRef.value?.focus());
}

function cancelNaming() {
  naming.value = false;
  newGroupName.value = "";
  nextTick(() => newRowRef.value?.focus());
}

/** Make the group, then file the chips under it. Nothing moves if it fails. */
async function commitNaming() {
  const name = newGroupName.value.trim();
  if (!name || namingBusy) return;
  namingBusy = true;
  const names = [...menuNames.value];
  try {
    const group = await tagGroups.createGroup(name);
    if (!group) return;
    contextOpen.value = false;
    await tagGroups.moveTags(names, group.id);
  } finally {
    namingBusy = false;
  }
}

const rootRef = ref(null);

/** Out of sight: the lightbox's pane shut, or Info behind another tab. */
const hidden = () => Boolean(rootRef.value?.closest('[style*="display: none"]'));

/**
 * A selection is one gesture: a press anywhere outside these chips ends it,
 * so a chip picked a while ago never takes a key meant for the grid.
 */
function onWindowPointerdown(e) {
  // The chip menu is teleported out of the rail: a press in it is no press
  // outside. Nor is a press in the question Q or R asks, wherever its dialog is.
  if (
    hasSelection.value &&
    !askingKey &&
    !rootRef.value?.contains(e.target) &&
    !menuRef.value?.contains(e.target)
  ) {
    clearSelection();
  }
}

/**
 * With chips selected, Ctrl+C copies them, Delete removes them, Escape
 * clears them, and in the lightbox Q and R take them as the key's tags,
 * wherever focus is but a text field. Capture phase, so the grid's and the
 * lightbox's own handlers (Delete sends pictures to the Scrapheap, Q and R
 * switch the key's tags) never see the key.
 */
function onWindowKeydown(e) {
  if (!hasSelection.value || e.altKey || hidden()) return;
  // The chip menu, its naming field, or a dialog over the panel takes its own
  // keys; so does the question Q or R asks, from the moment it is asked.
  if (contextOpen.value || askingKey) return;
  if (document.querySelector(".v-overlay--active.v-menu, .v-overlay--active.v-dialog")) {
    return;
  }
  let act = null;
  if (e.ctrlKey || e.metaKey) {
    if (!e.shiftKey && e.key?.toLowerCase() === "c" && !hasNativeCopyContext(e.target)) {
      act = copySelection;
    }
  } else if (!isTypingTarget(e.target)) {
    const letter = bareLetter(e);
    if (e.key === "Escape") act = clearSelection;
    else if (e.key === "Delete" || e.key === "Backspace") {
      act = () => keepChipFocus(e, removeSelection, e.target);
    } else if (
      (letter === "q" || letter === "r") &&
      props.tagKeys &&
      !isReadOnly.value &&
      // Before they load, the other key would read as empty and be overwritten.
      userPrefsStore.tagShortcutsLoaded &&
      keyTagsOfSelection().length
    ) {
      act = () => giveSelectionToKey(letter === "q" ? 0 : 1);
    }
  }
  if (!act) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  void act();
}

/** The selected applied tags a key can hold: rejected chips are passed over,
 * as Delete passes them over, and so is a spelling already taken. */
function keyTagsOfSelection() {
  const names = selectedApplied()
    .map((t) => t.name)
    .filter((name) => !isSentinelTag(name));
  return names.filter((name, i) => names.findIndex((n) => fold(n) === fold(name)) === i);
}

/**
 * Q (0) or R (1) with chips selected: the key takes the selected tags. A key
 * that holds other tags asks first, because those are dropped from it.
 */
let askingKey = false;
async function giveSelectionToKey(index) {
  const next = keyTagsOfSelection();
  const held = userPrefsStore.tagShortcuts[index];
  const key = index ? "R" : "Q";
  const sameTags = (a, b) => a.map(fold).sort().join("\n") === b.map(fold).sort().join("\n");
  const quoted = (tags) => tags.map((t) => `“${t}”`).join(", ");
  if (held.length && !sameTags(held, next)) {
    askingKey = true;
    let replace;
    try {
      replace = await useConfirm().confirm({
        title: `Replace the tags for ${key}?`,
        message: `${key} switches ${quoted(held)} now. It will switch ${quoted(next)} instead.`,
        confirmLabel: "Replace",
      });
    } finally {
      askingKey = false;
    }
    if (!replace) return;
  }
  // Kept when the save is refused, to try again.
  if (await userPrefsStore.setTagShortcut(index, next)) clearSelection();
}

// ── Detected tags ────────────────────────────────────────────────────────────
let hoveredTag = null;
function hoverTag(name) {
  const next = name && isBoxed(name) ? name : null;
  if (next === hoveredTag) return;
  hoveredTag = next;
  emit("hover-tag", next);
}

// A chip removed under the pointer sends no mouseleave: let its box go too.
watch(applied, (tags) => {
  if (hoveredTag && !tags.some((t) => t.name === hoveredTag)) hoverTag(null);
});

// ── Drag between Tags and Rejected ───────────────────────────────────────────
const drag = ref(null);
const dropOn = ref(null);
// The drop label under a group heading the pointer is over: where, and what.
const dropTip = ref(null);

function onDragStart(from, tag, event) {
  if (readOnly.value) return;
  // A selected applied chip carries the whole selection to a group.
  const names =
    from === "applied" && isSelected(tag) && selectedApplied().length > 1
      ? selectedApplied().map((t) => t.name)
      : [tag];
  drag.value = { from, tag, names };
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = "move";
    // Firefox starts no drag without data.
    event.dataTransfer.setData("text/plain", tag);
  }
}

function onDragEnd() {
  drag.value = null;
  dropOn.value = null;
  dropTip.value = null;
}

function onDragOver(to, event) {
  if (!drag.value || drag.value.from === to) return;
  event.preventDefault();
  dropOn.value = to;
}

function onDragLeave(to, event) {
  if (dropOn.value === to && !event.currentTarget.contains(event.relatedTarget)) {
    dropOn.value = null;
  }
}

async function onDrop(to) {
  const dragged = drag.value;
  onDragEnd();
  if (!dragged || dragged.from === to || readOnly.value) return;
  if (to === "applied") {
    const p = rejected.value.find((r) => r.tag === dragged.tag);
    if (p) await confirmPredictionOnAll(p);
  } else {
    const t = applied.value.find((a) => a.name === dragged.tag);
    if (t) await removeAndReject(t);
  }
}

// ── Drag between groups ──────────────────────────────────────────────────────
// Only applied chips move between headings. A rejected chip dropped on one
// is no move: the event bubbles to the Tags body, which accepts it.

/** The count a drop label gives: the library's pictures carrying the tags. */
const libraryCounts = computed(
  () =>
    new Map(
      library.value.map((row) => [String(row.tag), row.count]),
    ),
);

function dropCountText(names) {
  // Tags are case-sensitive names ("Hair" and "hair" are two), so the exact
  // name first; the lower-case spelling only when the exact one is unknown.
  const counts = names.map(
    (name) =>
      libraryCounts.value.get(name) ??
      libraryCounts.value.get(name.toLowerCase()),
  );
  if (counts.some((c) => c == null)) {
    return `on every picture that carries ${names.length > 1 ? "them" : "it"}`;
  }
  const sum = counts.reduce((a, b) => a + b, 0);
  if (names.length === 1) return `on all ${sum} ${sum === 1 ? "picture" : "pictures"}`;
  // Several tags can share a picture, so the sum is an upper bound.
  return `on up to ${sum.toLocaleString()} pictures`;
}

function onGroupDragOver(block, event) {
  const dragged = drag.value;
  if (!block.heading || !dragged || dragged.from !== "applied" || readOnly.value) return;
  // Already filed there: nothing would move, so no wash and no drop.
  if (dragged.names.every((name) => groupIdOf(name) === block.id)) return;
  event.preventDefault();
  if (dropOn.value === groupDropKey(block)) return;
  dropOn.value = groupDropKey(block);
  const head = event.currentTarget.querySelector(".rail-tags__group-head");
  const rect = (head ?? event.currentTarget).getBoundingClientRect();
  const names = dragged.names;
  const subject = names.length === 1 ? names[0] : `${names.length} tags`;
  dropTip.value = {
    x: rect.left,
    y: rect.bottom + 4,
    text: `Move ${subject} to ${block.name} · ${dropCountText(names)}`,
  };
}

function onGroupDragLeave(block, event) {
  if (
    dropOn.value === groupDropKey(block) &&
    !event.currentTarget.contains(event.relatedTarget)
  ) {
    dropOn.value = null;
    dropTip.value = null;
  }
}

async function onGroupDrop(block, event) {
  const dragged = drag.value;
  if (!block.heading || !dragged || dragged.from !== "applied") return;
  event.preventDefault();
  onDragEnd();
  if (readOnly.value) return;
  // Back onto the heading it is drawn under: no label was shown, no move.
  if (dragged.names.every((name) => groupIdOf(name) === block.id)) return;
  await tagGroups.moveTags(dragged.names, block.id);
}

// ── The field ────────────────────────────────────────────────────────────────
const inputRef = ref(null);
const draft = ref("");
const focused = ref(false);
// The arrowed completion, by name: an earlier add that lands reshapes the
// list under it, and a row number would then point at another tag.
const highlighted = ref(null);
// The text the completions were dismissed for (Esc or a pick); typing on
// brings them back.
const dismissedFor = ref(null);
const listId = `rail-tag-suggestions-${(listSerial.n += 1)}`;

const query = computed(() => draft.value.trim().toLowerCase());

// Per library: a switch reloads the page, and the next library has its own
// key. With no library known (a share or read-only session) nothing is kept.
const librariesStore = useLibrariesStore();
const recentKey = computed(() => {
  const uuid = librariesStore.activeLibrary?.uuid;
  return uuid ? `${RECENT_TAGS_KEY}${uuid}` : "";
});
const recentTags = ref([]);

function readRecentTags() {
  if (!recentKey.value) return [];
  try {
    const list = JSON.parse(localStorage.getItem(recentKey.value) || "[]");
    return Array.isArray(list) ? list.filter((v) => typeof v === "string" && v) : [];
  } catch (e) {
    console.warn(`Couldn't read the recent tags under ${recentKey.value}`, e);
    return [];
  }
}

/** Put *tags* first among the recent tags, the first of them newest. */
function rememberTags(tags) {
  if (!recentKey.value) return;
  let list = readRecentTags();
  for (const tag of [...tags].reverse()) list = withRecent(list, tag);
  recentTags.value = list;
  try {
    localStorage.setItem(recentKey.value, JSON.stringify(list));
  } catch (e) {
    console.warn(`Couldn't remember the recent tags under ${recentKey.value}`, e);
  }
}

/**
 * Library tags that start with what is typed, none the whole selection
 * already has. With nothing typed, the tags last added from the field,
 * newest first, among those the library still has. Each says how much of the
 * selection has it, or else how many pictures in the library do.
 */
const suggestions = computed(() => {
  const coverage = new Map(
    applied.value.map((t) => [t.name.toLowerCase(), t.count]),
  );
  const total = totalWithTagData.value;
  const wanted = (item) =>
    coverage.get(String(item?.tag || "").toLowerCase()) !== total;
  let items;
  if (query.value) {
    items = library.value
      .filter(
        (item) =>
          String(item?.tag || "").toLowerCase().startsWith(query.value) &&
          wanted(item),
      )
      .sort((a, b) => (b.count || 0) - (a.count || 0));
  } else {
    // A tag no picture has any more is gone from the library list. The
    // spelling added is looked up first, then any case of it.
    const byTag = new Map(library.value.map((item) => [item?.tag, item]));
    const byFold = new Map(
      [...library.value].reverse().map((item) => [fold(item?.tag), item]),
    );
    const seen = new Set();
    items = recentTags.value
      .map((tag) => byTag.get(tag) ?? byFold.get(fold(tag)))
      .filter((item) => {
        if (!item || seen.has(item.tag) || !wanted(item)) return false;
        seen.add(item.tag);
        return true;
      });
  }
  return items
    .slice(0, SUGGESTIONS)
    .map((item) => {
      const on = coverage.get(item.tag.toLowerCase());
      return {
        tag: item.tag,
        note: on ? `${on}/${total}` : (item.count || 0).toLocaleString(),
      };
    });
});

const suggestionsOpen = computed(
  () =>
    focused.value &&
    suggestions.value.length > 0 &&
    dismissedFor.value !== draft.value,
);
// The arrowed completion's row, or -1 when nothing is arrowed or the list no
// longer has it.
const suggestionIndex = computed(() =>
  highlighted.value === null
    ? -1
    : suggestions.value.findIndex((item) => item.tag === highlighted.value),
);
// Tab takes the arrowed completion, or else the first.
const tabTarget = computed(() =>
  Math.min(Math.max(0, suggestionIndex.value), suggestions.value.length - 1),
);
const activeId = computed(() =>
  suggestionsOpen.value && suggestionIndex.value >= 0
    ? `${listId}-${suggestionIndex.value}`
    : undefined,
);

watch(draft, () => {
  highlighted.value = null;
});

// What had focus before the field: Esc gives it back, so a keyboard user is
// not left on the page with no place in it.
let focusCameFrom = null;

function onFocus(event) {
  focused.value = true;
  focusCameFrom = event?.relatedTarget ?? null;
  // An Esc on the recent tags lasts until the field is left.
  if (!draft.value) dismissedFor.value = null;
  // Read again each time: another rail or window may have added tags since.
  recentTags.value = readRecentTags();
  fetchLibrary();
}

function focus() {
  // The tags being added to are in sight while they are added.
  if (props.pane) openSection("tags");
  nextTick(() => inputRef.value?.focus({ preventScroll: false }));
}

function fill(item) {
  draft.value = item.tag;
  dismissedFor.value = draft.value;
}

function pick(item) {
  fill(item);
  void commit();
}

async function commit() {
  // Arrowed to a completion: that is the tag. Otherwise what is typed is,
  // comma-separated text (a prompt pasted in) being one tag per item.
  const active = suggestionsOpen.value && suggestions.value[suggestionIndex.value];
  if (active) fill(active);
  const sent = draft.value;
  const tags = splitTagText(sent);
  if (!tags.length || !n.value) return;
  // Empty at once, so the next tag can be typed while this one is written;
  // a failed add gives its text back unless something new was typed.
  draft.value = "";
  // Reset here: an arrowed recent tag takes the draft from empty back to
  // empty in one tick, which the draft watcher never sees.
  highlighted.value = null;
  dismissedFor.value = null;
  retagNote.value = "";
  keepInSight(tags);
  if (await addTagsToAll(tags)) {
    rememberTags(tags);
    void fetchLibrary({ force: true });
  } else if (!draft.value) draft.value = sent;
}

function onKey(event) {
  const list = suggestions.value;
  if (event.key === "Enter" && !isImeKey(event)) {
    event.preventDefault();
    void commit();
  } else if (event.key === "ArrowDown" && !isImeKey(event)) {
    if (!list.length) return;
    event.preventDefault();
    if (!suggestionsOpen.value) {
      dismissedFor.value = null;
      highlighted.value = list[0].tag;
      return;
    }
    highlighted.value =
      list[Math.min(suggestionIndex.value + 1, list.length - 1)].tag;
  } else if (event.key === "ArrowUp" && !isImeKey(event)) {
    if (!suggestionsOpen.value) return;
    event.preventDefault();
    highlighted.value = list[suggestionIndex.value - 1]?.tag ?? null;
  } else if (event.key === "Tab" && !isImeKey(event)) {
    // Tab completes, never writes. With nothing to complete, or nothing typed
    // (the recent tags), it falls through and focus moves on (WCAG 2.1.2).
    if (!suggestionsOpen.value || !query.value) return;
    event.preventDefault();
    fill(list[tabTarget.value]);
  } else if (event.key === "Escape") {
    // One layer per press: the completions, then the field, back to what had
    // focus. The grid's own Esc (clear the selection) waits for the next press.
    event.preventDefault();
    event.stopPropagation();
    if (isImeKey(event)) return;
    if (suggestionsOpen.value) {
      dismissedFor.value = draft.value;
      highlighted.value = null;
      return;
    }
    const back = focusCameFrom;
    focusCameFrom = null;
    if (back?.isConnected) back.focus();
    if (document.activeElement === inputRef.value) inputRef.value?.blur();
    emit("leave");
  }
}

// T from the grid or the selection pill, from before this field existed too.
watch(
  () => props.takesTagKey && sidebarStore.tagFieldPending,
  (pending) => {
    if (!pending) return;
    // Taken even where there is no field to focus (a locked picture), or
    // the next T would set a flag that is already set and change nothing.
    sidebarStore.tagFieldPending = false;
    if (!readOnly.value) focus();
  },
  { immediate: true },
);

// ── Verbs ────────────────────────────────────────────────────────────────────
const clipboardCount = computed(() => tagClipboard.clipboardTags.length);
const pasteLabel = computed(() => {
  const what = `${clipboardCount.value} tag${clipboardCount.value === 1 ? "" : "s"}`;
  return many.value ? `Paste ${what} on all ${n.value}` : `Paste ${what}`;
});
const pasteTooltip = computed(
  () => `Paste ${tagClipboard.clipboardTags.join(", ")}`,
);

async function pasteClipboard() {
  if (readOnly.value) return;
  keepInSight(tagClipboard.clipboardTags);
  const result = await tagClipboard.pasteClipboard(pictureIds.value);
  if (result?.pictureIds.length) {
    emit("tags-applied", {
      tag: tagClipboard.clipboardTags.join(", "),
      pictureIds: result.pictureIds,
      action: "add",
    });
    await refreshSelectionTags();
  }
}

const taggerMenuOpen = ref(false);
const taggers = ref([]);
const taggersLoading = ref(false);
const retagging = ref(false);
const retagNote = ref("");
const retagLabel = computed(() =>
  many.value
    ? `Generate tags for all ${n.value} with the default tagger`
    : "Generate tags with the default tagger",
);

async function fetchTaggers() {
  if (taggersLoading.value || taggers.value.length) return;
  taggersLoading.value = true;
  try {
    const body = await listTaggers();
    taggers.value = (body?.plugins ?? []).filter((p) => p.supports_tags);
  } catch (e) {
    console.warn("Couldn't list the taggers", e);
    taggers.value = [];
  } finally {
    taggersLoading.value = false;
  }
}

/** Reset the selection's tags and queue it for the tagger (`model`, or the default). */
async function retag(model = null) {
  const ids = pictureIds.value;
  if (!ids.length || retagging.value) return;
  if (!(await confirmRetag(ids.length))) return;
  retagging.value = true;
  tagError.value = "";
  retagNote.value = "";
  try {
    await resetPicturesTags(ids, model ? { model } : {});
    const what = ids.length === 1 ? "picture" : `${ids.length} pictures`;
    retagNote.value = `Queued ${what} for tagging${model ? ` with ${model}` : ""}`;
    emit("tags-applied", { pictureIds: ids, action: "reset" });
    await refreshSelectionTags();
  } catch (e) {
    console.error("Couldn't queue the selection for tagging", ids, e);
    tagError.value = `Couldn't queue them for tagging: ${errorDetail(e) || e?.message || e}`;
  } finally {
    retagging.value = false;
  }
}

// ── Reading what the selection carries ─────────────────────────────────────
let settleTimer = null;
watch(
  () => pictureIds.value.join(","),
  () => {
    clearTimeout(settleTimer);
    showSingles.value = false;
    showFaint.value = false;
    retagNote.value = "";
    clearSelection();
    keptInSight.value = new Set();
    const read = () => {
      fetchSelectedImageTags();
      fetchSelectedImagePredictions();
    };
    if (many.value) settleTimer = setTimeout(read, SETTLE_MS);
    else read();
  },
  { immediate: true },
);

// Something changed these pictures' tags: a tagger run, another window, or
// this window outside the rail (an undo or redo, Ctrl+V on the grid).
// This window's changes carry its own origin too, so the origin is no guide.
let wsTimer = null;
watch(
  () => wsStore.wsTagUpdate,
  (update) => {
    const mine = new Set(pictureIds.value.map(String));
    if (!(update?.pictureIds || []).some((id) => mine.has(String(id)))) return;
    clearTimeout(wsTimer);
    wsTimer = setTimeout(() => void refreshSelectionTags(), SETTLE_MS);
  },
);

// The live stream reopened without replaying the tag changes it missed.
watch(
  () => wsStore.wsResync,
  () => void refreshSelectionTags(),
);

onMounted(() => {
  fetchAnomalies();
  // The map answers nothing to a read share session: the rail stays a list.
  void tagGroups.fetch();
  // A drop label counts the library's pictures per tag.
  if (!isReadOnly.value) void fetchLibrary();
  if (props.autofocus) focus();
  window.addEventListener("keydown", onWindowKeydown, true);
  window.addEventListener("pointerdown", onWindowPointerdown, true);
});
onBeforeUnmount(() => {
  clearTimeout(settleTimer);
  clearTimeout(wsTimer);
  window.removeEventListener("keydown", onWindowKeydown, true);
  window.removeEventListener("pointerdown", onWindowPointerdown, true);
  hoverTag(null);
});

// ── Q and R (#3898) ──────────────────────────────────────────────────────────
const keyRowsRef = ref(null);
const keyRows = computed(() => ({
  pictureId: pictureIds.value[0],
  applied: tagsOnAll.value.map((t) => t.name),
  own: applied.value.map((t) => t.name).filter((name) => !isSentinelTag(name)),
  library: library.value.filter(
    (row) => row?.tag && !isHidden(row.tag) && !isSentinelTag(row.tag),
  ),
}));

const { toggle: switchTag } = useTagShortcuts({
  onApplied(change) {
    emit("tags-applied", change);
    const known = change.tags.every((tag) =>
      library.value.some((row) => fold(row.tag) === fold(tag)),
    );
    if (!known) void fetchLibrary({ force: true });
    // Another picture may be open by now; its tags did not change.
    if (!change.pictureIds.includes(pictureIds.value[0])) return;
    keepInSight(change.tags);
    void refreshSelectionTags();
  },
});

function onKeyToggle({ tag, pictureId, addOnly }) {
  void switchTag(pictureId, tag, { addOnly });
}

defineExpose({
  focus,
  /** Q or R with tags: switch them on the picture the key was pressed on. */
  switchTag,
  /** Q or R without one: choose it, and put it on that picture. */
  chooseKeyTag: (index, pictureId) => keyRowsRef.value?.choose(index, pictureId),
  /** The caret is in the tag field: a host defers re-renders that would blur it. */
  editing: focused,
  pasteClipboard,
  /** The pictures' tags, or the rejected ones, are still being read. */
  loading: computed(() => tagDataLoading.value || predictionLoading.value),
});
</script>

<style scoped>
/* `--rail-line` and `--rail-field` are a host's way to re-ink the field and
   the quiet chips: the lightbox's pane is dark in both themes. */
.rail-tags,
.rail-tags__top {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  font-size: var(--text-xs);
}

/* The picture pane: who it is and the field stay put, the sections fill the
   rest edge to edge. */
.rail-tags--pane {
  flex: 1 0 auto;
  gap: 0;
}

.rail-tags--pane > .rail-tags__top {
  flex: none;
  gap: var(--space-4);
  padding: var(--space-4);
}

/* "Assign" stands beside the field while a key has no tag; everything else
   takes the full width. */
.rail-tags__compose--keys {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
}

.rail-tags__compose--keys > .rail-tags__note {
  grid-column: 1 / -1;
}

.rail-tags__combo {
  position: relative;
}

.rail-tags__field {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  height: var(--control-h-bar);
  padding: 0 var(--space-2) 0 var(--space-3);
  border: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
  border-radius: var(--radius-sm);
  background: var(--rail-field, rgb(var(--v-theme-input-background)));
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  cursor: text;
}

/* The keycap's own inks are the page's (App.css); it takes the field's. */
.rail-tags__field .fm-kbd {
  border-color: var(--rail-line, rgb(var(--v-theme-border)));
  background: var(--rail-field, rgb(var(--v-theme-input-background)));
}

.rail-tags__field--focus {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  box-shadow: var(--focus-glow);
}

.rail-tags__input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: none;
  background: transparent;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-sm);
}

.rail-tags__input::placeholder {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-tags__to {
  font-size: var(--text-2xs);
  white-space: nowrap;
}

/* A dropdown under the field, over the tags rather than pushing them down.
   `--rail-pop` is a host's way to give it a dark ground, as `--rail-field`
   re-inks the field. */
.rail-tags__sugg {
  position: absolute;
  top: calc(100% + var(--space-1));
  left: 0;
  right: 0;
  z-index: var(--z-dropdown);
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  padding: var(--space-2);
  border: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
  border-radius: var(--radius-md);
  background: var(--rail-pop, rgb(var(--v-theme-surface)));
  box-shadow: var(--elevation-2);
}

.rail-tags__sugg mark {
  background: none;
  color: inherit;
  font-weight: var(--weight-semibold);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.rail-tags__note {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  margin: var(--space-3) 0 0;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-tags__body > .rail-tags__note:first-child {
  margin-top: 0;
}

.rail-tags__note--error {
  color: rgb(var(--v-theme-surface-error));
}

.rail-sec__count {
  font-weight: var(--weight-medium);
  font-variant-numeric: tabular-nums;
}

.rail-split {
  display: inline-flex;
}

.rail-ib {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  padding: 0;
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  cursor: pointer;
}

.rail-ib--chevron {
  width: auto;
  margin-left: calc(-1 * var(--space-1));
}

.rail-ib:hover:not(:disabled) {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-on-surface));
}

.rail-ib--on {
  background: var(--active-wash);
  color: rgb(var(--v-theme-on-surface));
}

.rail-ib:disabled {
  cursor: default;
  opacity: var(--opacity-disabled);
}

.rail-tags__chips {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

/* One chip shape; the strength of its tint is the measure. `--tint` runs
   0..1: coverage for several (ink), confidence for one (teal). */
.rail-chip {
  --ink: var(--v-theme-on-surface);
  --a: calc(0.04 + var(--tint, 1) * 0.2);
  --b: calc(var(--a) + 0.06);
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  max-width: 100%;
  min-height: var(--control-h-sm);
  padding: 0 var(--space-3);
  border: 1px solid rgba(var(--ink), var(--b));
  border-radius: var(--radius-sm);
  background: rgba(var(--ink), var(--a));
  /* A colour-named chip sets --chip-ink (tagColour.js); the rest stay on-surface. */
  color: rgb(var(--chip-ink, var(--v-theme-on-surface)));
  font-size: var(--text-xs);
  overflow-wrap: anywhere;
}

.rail-chip--conf {
  --ink: var(--v-theme-tertiary);
  --a: calc(0.08 + var(--tint, 1) * 0.44);
  --b: calc(var(--a) + 0.2);
}

.rail-chip--anomaly {
  --ink: var(--v-theme-error);
  --b: calc(var(--a) + 0.25);
}

/* Black and white fill with no edge of their own: on the light surface white
   vanishes and on the dark one black does. The edge is the on-surface ink, so
   it re-inks with the lightbox pane like every other rail edge. */
.rail-chip--neutral {
  border-color: rgba(var(--v-theme-on-surface), 0.45);
}

.rail-chip__warn {
  margin-left: calc(-1 * var(--space-1));
  color: rgb(var(--v-theme-surface-error));
}

.rail-chip__box {
  margin-left: calc(-1 * var(--space-1));
  opacity: var(--opacity-text-secondary);
}

/* Selected is olive (shell rule 3): the active wash and edge over the chip's
   own tint, so its measure still reads. */
.rail-chip--selected {
  border-color: var(--active-bar);
  box-shadow: inset 0 0 0 1px var(--active-bar);
  background-image: linear-gradient(var(--active-wash), var(--active-wash));
}

/* The × of every selected chip while the pointer is on one of them. */
.rail-chip--remove-hot .rail-chip__x {
  opacity: 1;
  color: rgb(var(--v-theme-surface-error));
}

.rail-tags__section--drop {
  outline: 1px dashed var(--active-bar);
  outline-offset: calc(-1 * var(--space-1));
}

.rail-tags__summary-warn {
  margin-right: var(--space-2);
  color: rgb(var(--v-theme-surface-error));
}

.rail-tags__selbar {
  display: flex;
  align-items: center;
  gap: var(--space-1);
  padding: 0 0 0 var(--space-3);
  font-size: var(--text-xs);
  border: 1px solid var(--active-bar);
  border-radius: var(--radius-sm);
  background: var(--active-wash);
}

.rail-tags__selcount {
  margin-right: var(--space-2);
  font-weight: var(--weight-medium);
  white-space: nowrap;
}

.rail-chip--quiet {
  background: transparent;
  border-color: var(--rail-line, rgb(var(--v-theme-border)));
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-chip--anomaly-quiet {
  background: rgba(var(--v-theme-error), 0.08);
  border-color: rgba(var(--v-theme-error), 0.32);
}

.rail-chip--anomaly-quiet .rail-chip__warn {
  opacity: var(--opacity-text-secondary);
}

.rail-chip--sugg {
  --tint: 0;
  cursor: pointer;
}

.rail-chip--sugg:hover,
.rail-chip--on {
  background: var(--hover-wash);
  border-color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-chip__n {
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  opacity: var(--opacity-text-secondary);
}

.rail-chip__label,
.rail-chip__x {
  display: inline-flex;
  align-items: center;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
}

.rail-chip__label {
  text-align: left;
}

.rail-chip__x {
  margin-right: calc(-1 * var(--space-1));
  opacity: var(--opacity-text-secondary);
}

.rail-chip__x:hover:not(:disabled) {
  opacity: 1;
}

.rail-chip__label:disabled,
.rail-chip__x:disabled {
  cursor: default;
  opacity: var(--opacity-disabled);
}

.rail-tags__more {
  display: block;
  margin-top: var(--space-3);
  padding: 0;
  border: 0;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  font: inherit;
  font-size: var(--text-xs);
  text-decoration: underline;
  text-underline-offset: 3px;
  cursor: pointer;
}

.rail-ib:focus-visible,
.rail-chip__label:focus-visible,
.rail-chip__x:focus-visible,
.rail-tags__more:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
}

/* ── By group ─────────────────────────────────────────────────────────────
   One row per group: its name in a narrow first column, its chips beside it. */
.rail-tags__groups {
  display: grid;
  grid-template-columns: fit-content(72px) minmax(0, 1fr);
  gap: var(--space-2) var(--space-3);
}

.rail-tags__groups > .rail-tags__group {
  display: grid;
  grid-column: 1 / -1;
  grid-template-columns: subgrid;
  align-items: start;
}

/* A heading takes a drop: the olive wash and ring the rail uses for a drop. */
.rail-tags__group--drop {
  border-radius: var(--radius-sm);
  background: var(--active-wash);
  outline: 1px dashed var(--active-bar);
  outline-offset: var(--space-1);
}

/* The name folds its row. Copy lies over its end, shown on the row in use. */
.rail-tags__group-head {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--space-1);
  min-width: 0;
  min-height: var(--control-h-sm);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-tags__group-toggle {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
}

.rail-tags__group-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rail-tags__group-copy {
  position: absolute;
  right: calc(-1 * var(--space-2));
  background: var(--rail-pop, rgb(var(--v-theme-sidebar)));
  opacity: 0;
}

.rail-tags__group:hover .rail-tags__group-copy,
.rail-tags__group-copy:focus-visible {
  opacity: 1;
}

.rail-tags__group-toggle:hover {
  color: rgb(var(--v-theme-on-surface));
}

.rail-tags__group-toggle:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
}

.rail-chip__warn-wrap {
  display: inline-flex;
}

/* A chip being dragged: a dashed place where it was, its × gone. */
.rail-chip--source {
  background: transparent;
  border: 1px dashed var(--rail-line, rgb(var(--v-theme-border)));
  box-shadow: none;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.rail-chip--source .rail-chip__x {
  opacity: 0;
}

/* The chip menu's naming field, in the submenu's last row. */
.rail-tags__naming {
  padding: 0 var(--space-4) var(--space-2);
}

.rail-tags__naming-input {
  width: 100%;
  height: var(--control-h-bar);
  padding: 0 var(--space-3);
  border: 1px solid var(--rail-line, rgb(var(--v-theme-border)));
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-input-background));
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-size: var(--text-sm);
}

.rail-tags__naming-input:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
}

/* The drop label: the tooltip surface, pointer-transparent so the drag goes
   on to the heading under it. */
.rail-tags__droptip {
  position: fixed;
  z-index: var(--z-dropdown);
  padding: var(--space-2) var(--space-3);
  border: 1px solid rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  box-shadow: var(--elevation-3);
  font-size: var(--text-xs);
  white-space: nowrap;
  pointer-events: none;
}
</style>
