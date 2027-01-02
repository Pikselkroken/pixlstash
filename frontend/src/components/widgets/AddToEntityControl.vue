<template>
  <div
    ref="rootRef"
    class="ate"
    :class="{
      open: menuOpen,
      disabled,
      'ate--readonly': readonly,
      'ate--flyout': flyout,
      'ate--flip': flyoutFlipped,
      'ate--force-dark': forceDark,
    }"
    @mouseenter="onFlyoutMouseenter"
    @mouseleave="onFlyoutMouseleave"
  >
    <!-- In flyout mode the trigger is a row of the menu it sits in, so it takes
         the shared row and its two glyph slots (styles/context-menu.css). -->
    <button
      class="ate-btn"
      :class="{ 'ctx-item': flyout }"
      type="button"
      :disabled="disabled"
      :aria-expanded="menuOpen"
      aria-haspopup="listbox"
      :aria-controls="ariaControls"
      :aria-label="config.ariaLabel"
      :aria-keyshortcuts="keyHint || undefined"
      @click.stop="toggleMenu"
    >
      <v-icon :size="flyout ? undefined : 18" :class="{ 'ctx-icon': flyout }">{{
        config.icon
      }}</v-icon>
      <span class="ate-label">{{ effectiveLabel }}</span>
      <kbd v-if="keyHint" class="fm-kbd ate-kbd" aria-hidden="true">{{
        keyHint
      }}</kbd>
      <v-icon
        :size="flyout ? undefined : 16"
        class="ate-chevron"
        :class="{ 'ctx-arrow': flyout }"
        >{{ flyout ? "mdi-chevron-right" : "mdi-chevron-down" }}</v-icon
      >
    </button>

    <Teleport :disabled="!floating" to="body">
      <div
        ref="menuRef"
        class="ate-menu ctx-menu"
        :style="[menuStyle, { maxWidth: flyoutMaxWidth }]"
        :class="{
          open: menuOpen,
          flyout,
          'force-dark': forceDark,
          'ctx-menu--on-dark': forceDark,
          'ate-menu--floating': floating,
        }"
        @keydown="onMenuKeydown"
      >
        <div class="ate-search">
          <v-icon size="14">mdi-magnify</v-icon>
          <input
            ref="searchInputRef"
            v-model="searchQuery"
            type="text"
            :aria-label="config.searchLabel"
            :placeholder="config.searchPlaceholder"
            @keydown.enter.prevent="!isImeKey($event) && onSearchEnter()"
          />
        </div>

        <!-- Only the item list scrolls; the search box above and status below stay
             pinned. The list's max height is sized to the viewport in sizeMenu(), so
             a long list (or a flyout opened low on screen) scrolls instead of
             running off the bottom. -->
        <div class="ate-list">
          <div v-if="isLoading" class="ate-empty">{{ config.loadingText }}</div>
          <!-- No-match empty state (character only): the empty state itself
               becomes the create action, quoting the typed query. Enter in the
               search box activates it too (onSearchEnter). -->
          <button
            v-else-if="showEmptyCreateRow"
            :class="[
              'ate-item',
              'ctx-item',
              'ate-item--create',
              { 'ate-item--disabled ctx-item--disabled': createDisabled },
            ]"
            type="button"
            :disabled="createDisabled"
            @click.stop="requestCreate"
          >
            <v-icon class="ate-item-check ctx-icon">mdi-account-plus</v-icon>
            <span class="ate-item-name ctx-label-text"
              >Create "{{ trimmedQuery }}"…</span
            >
          </button>
          <div v-else-if="!pinnedPerson && listedCount === 0" class="ate-empty">
            {{ config.emptyText }}
          </div>
          <!-- Only the entity rows are the listbox. The loading / empty / create
               states above are not options and must stay outside it, or a screen
               reader counts them as choosable entries. A pinned person's block
               (#2124) is its own small listbox, so the person's name labels its
               rows. -->
          <div
            v-for="group in listGroups"
            :key="group.key"
            :class="{ 'ate-pin': group.pinned }"
          >
            <div v-if="group.pinned" class="ate-pin-head">
              <img
                class="ate-pin-avatar"
                :src="characterThumbnailUrl(pinnedPerson.id)"
                alt=""
              />
              <span class="ate-pin-text">
                <span class="ate-pin-name">{{ pinnedPerson.name }}</span>
                <span class="ate-pin-sub">this person</span>
              </span>
            </div>
            <div v-else-if="group.label" class="ate-section-label">
              {{ group.label }}
            </div>
            <!-- A search the person's sets survive can still empty the rest;
                 say so under its heading rather than leave it bare. -->
            <div
              v-if="group.label && !group.items.length && !isLoading"
              class="ate-empty"
            >
              {{ config.emptyText }}
            </div>
            <div
              :id="group.pinned ? pinnedListboxId : listboxId"
              role="listbox"
              :aria-label="group.listLabel || config.listLabel"
              :aria-multiselectable="isMultiSelect ? 'true' : undefined"
            >
              <button
                v-for="item in group.items"
                :key="item.key"
                :class="[
                  'ate-item',
                  'ctx-item',
                  {
                    'ate-item--disabled ctx-item--disabled': isItemDisabled(item),
                    'ate-item--checked':
                      !isFace && getItemState(item) === 'checked',
                  },
                ]"
                type="button"
                role="option"
                :aria-selected="getAriaSelected(item)"
                :disabled="isItemDisabled(item)"
                @click.stop="toggleItem(item)"
              >
                <Tooltip
                  v-if="isItemLocked(item)"
                  text="This set is locked"
                  activator="parent"
                />
                <v-icon class="ate-item-check ctx-icon">
                  {{ getItemGlyph(item) }}
                </v-icon>
                <span class="ate-item-name ctx-label-text" :title="item.name">{{
                  item.name
                }}</span>
                <!-- Partial membership is carried as text folded into the
                     accessible name ("Vacation 2024, partially applied"), which
                     is announced far more reliably than aria-checked="mixed" on
                     an option. -->
                <span
                  v-if="!isFace && getItemState(item) === 'partial'"
                  class="visually-hidden"
                  >, partially applied</span
                >
                <span v-if="isSet" class="ate-item-meta">
                  <v-icon
                    v-if="isItemLocked(item)"
                    size="14"
                    class="ate-item-lock"
                    >mdi-lock-outline</v-icon
                  >
                  <span v-else-if="isLastUsedItem(item)" class="ate-item-last"
                    ><Tooltip
                      :text="
                        lastSetKey
                          ? `Last added to. ${lastSetKey} adds this picture.`
                          : 'Last added to'
                      "
                      activator="parent"
                    /><v-icon size="16">mdi-history</v-icon
                    ><kbd v-if="lastSetKey" class="ate-item-key">{{
                      lastSetKey
                    }}</kbd></span
                  >
                </span>
              </button>
            </div>
            <button
              v-if="group.pinned && canCreateSet"
              :class="[
                'ate-item',
                'ctx-item',
                'ate-item--create',
                { 'ate-item--disabled ctx-item--disabled': createDisabled },
              ]"
              type="button"
              :disabled="createDisabled"
              @click.stop="requestCreateSet"
            >
              <v-icon class="ate-item-check ctx-icon">mdi-folder-plus-outline</v-icon>
              <span class="ate-item-name ctx-label-text ate-pin-text">
                <span class="ate-pin-name">New set in {{ pinnedPerson.name }}…</span>
                <span class="ate-pin-sub">{{
                  normalisedPictureIds.length === 1
                    ? "1 picture"
                    : `${normalisedPictureIds.length} pictures`
                }}</span>
              </span>
            </button>
          </div>
        </div>

        <!-- Pinned create affordance (character only, allowCreate hosts
             only): sits below the scrolling list so it stays visible however
             long the list is. Creation itself is the host's job; this only
             emits "create". -->
        <div v-if="canCreateSet && !pinnedPerson" class="ate-create-pinned">
          <button
            :class="[
              'ate-item',
              'ctx-item',
              'ate-item--create',
              { 'ate-item--disabled ctx-item--disabled': createDisabled },
            ]"
            type="button"
            :disabled="createDisabled"
            @click.stop="requestCreateSet"
          >
            <v-icon class="ate-item-check ctx-icon">mdi-folder-plus-outline</v-icon>
            <span class="ate-item-name ctx-label-text">New set…</span>
          </button>
        </div>
        <div v-if="canCreate" class="ate-create-pinned">
          <button
            :class="[
              'ate-item',
              'ctx-item',
              'ate-item--create',
              { 'ate-item--disabled ctx-item--disabled': createDisabled },
            ]"
            type="button"
            :disabled="createDisabled"
            @click.stop="requestCreate"
          >
            <v-icon class="ate-item-check ctx-icon">mdi-account-plus</v-icon>
            <span class="ate-item-name ctx-label-text">New person…</span>
          </button>
        </div>

        <div
          v-if="statusMessage"
          class="ate-status"
          role="status"
          aria-live="polite"
        >
          {{ statusMessage }}
        </div>
      </div>
    </Teleport>

    <div
      v-if="isSet && statusMessage && !menuOpen"
      class="ate-shortcut-status"
      role="status"
      aria-live="polite"
    >
      {{ statusMessage }}
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from "vue";
import {
  getPictureSetMembership,
  bulkAddPicturesToSet,
  removePictureFromSet,
} from "../../api/pictureSets";
import { getProjectMembership } from "../../api/projects";
import {
  getCharacterMembership,
  addCharacterFaces,
  removeCharacterFaces,
  characterThumbnailUrl,
} from "../../api/characters";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { ancestorsOf } from "../../utils/setTree.js";
import { errorDetail } from "../../utils/apiError";
import { API_BASE_URL } from "../../utils/apiClient";
import {
  assignmentMessage,
  faceAssignmentOutcome,
  idsThatJoined,
} from "../../utils/faceAssignment.js";
import Tooltip from "./Tooltip.vue";
import { isImeKey } from "../../utils/keyboard";
import { entityMenuWidth, isTypingTarget } from "../../utils/dom.js";
import { fixedFrame } from "../../utils/submenuFit.js";
const props = defineProps({
  // 'set' | 'project' | 'character' | 'face'.
  //
  // `face` is a SEPARATE single-select mode, deliberately not bolted onto the
  // character path: a face has exactly one person or none, so the character
  // mode's tri-state checkboxes, toggle semantics and picture-id writes are all
  // wrong for it. It lists people with radio glyphs plus an Unassigned row and
  // performs NO writes of its own, emitting `assign` / `unassign` so the host
  // keeps its face-level API calls. It lives here rather than in a local
  // lightbox menu because the `.ate-*` skin is scoped to this file, and one
  // create rule has to serve both call sites.
  type: { type: String, required: true },
  backendUrl: { type: String, default: () => API_BASE_URL },
  // The subjects the tri-state is computed across. Named for what it is rather
  // than for pictures, because the model shelf attaches ADAPTERS through this
  // same picker (shelf plan F3) and an adapter is not a picture.
  //
  // `required` on purpose, and it is the only protection that works here: every
  // call site stubs this component in its tests, so a binding that goes missing
  // would land in `$attrs` with no warning, leave this list empty, and make the
  // menu open with every row unchecked and every click a no-op. Vue warns for a
  // missing REQUIRED prop; it says nothing about an unknown attribute. Face
  // mode has no subject list and passes `[]`.
  subjectIds: { type: Array, required: true },
  // Membership supplied by the host: `item.key -> Set<string>` of subject ids.
  //
  // Supplying it is the single switch into host-driven mode. The internal
  // readers below answer "which of these PICTURES are in each entity", which
  // only the picture hosts can ask; the model shelf already has every adapter's
  // attachments on the rows it drew, so it hands them straight in and no read
  // happens at all. Null keeps the picture path exactly as it was.
  membership: { type: Object, default: null },
  // Emit the intent and write nothing. Not a new behaviour: `face` has always
  // worked this way and so has `project`, which emits `selected` and updates
  // optimistically. This names it so a fourth host can ask for it, and so the
  // two existing cases stop reading as special.
  //
  // Supplying `membership` implies it. A host that owns the data owns the
  // writes; "your membership, my API calls" is a combination with no meaning
  // and no caller, and leaving it representable is how it eventually gets
  // written by accident.
  hostOwnsWrites: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false },
  readonly: { type: Boolean, default: false },
  label: { type: String, default: null },
  // The key that opens this picker from where it is mounted, drawn after the
  // label (the selection pill's S, #2160). The host binds the key itself.
  keyHint: { type: String, default: "" },
  // Sets: the key that adds to the last used set from where this menu is
  // mounted (the lightbox's G), drawn beside the clock that marks that set.
  // Empty where no key does: the grid's G jumps to the first picture.
  lastSetKey: { type: String, default: "" },
  includeDeletedMembers: { type: Boolean, default: false },
  expandStacks: { type: Boolean, default: true },
  placement: { type: String, default: "bottom" },
  forceDark: { type: Boolean, default: false },
  // Ids of locked sets. A locked set can't take or drop members, so its row is
  // greyed and unselectable here (membership in *unlocked* sets is unaffected).
  lockedSetIds: { type: Object, default: () => new Set() },
  // Opt-in create affordance. Characters: the pinned "New person…" row, the
  // no-match Create "query"… row, and Enter-on-no-match (#645). Sets: "New set
  // in <Person>…" in the pinned person's block, else "New set…", emitting
  // `create` with `{ characterId, name }` (#2124). Off by default because only
  // hosts that handle the "create" event may show it; a visible row that does
  // nothing would be worse than no affordance. Enabled only by
  // ImageGridContextMenu.
  allowCreate: { type: Boolean, default: false },
  // Opt-in: teleport the menu to <body> and position it against the viewport
  // instead of rendering it in place.
  //
  // The default (in place, `position: absolute`) is only safe when no ancestor
  // clips or scrolls. The `placement="right"` flyout is `position: fixed`
  // instead, so the grid context menu and SelectionMenu, which scroll on a
  // short window, do not clip it. It is NOT true in the
  // overlay's topbar, which scrolls sideways and so clips to its own band, nor
  // inside the Faces panel (`FacesPanel`), whose body is `overflow-y: auto`
  // inside an `overflow: hidden` sidebar: an absolutely positioned menu there
  // is both clipped AND inflates the scroller's extent, which is the spurious
  // scrollbar this prop exists to remove.
  //
  // Host layout, not entity type, decides this, which is why it is a prop and
  // not tied to `type === "face"`. Incompatible with `placement="right"`: the
  // flyout is placed beside its own row, inside the menu it is a row of, which
  // has no meaning once the node has left its parent. That is now ENFORCED and
  // not merely stated - see `floating`, which drops the request rather than
  // honouring a pair with no coherent behaviour.
  floatMenu: { type: Boolean, default: false },
  // Face mode only: which face the menu acts on, and who it currently shows.
  faceId: { type: [String, Number], default: null },
  assignedCharacterId: { type: [String, Number], default: null },
  assignedCharacterName: { type: String, default: "" },
});

const emit = defineEmits([
  "added",
  "removed",
  "selected",
  "create",
  "assign",
  "unassign",
  "attach",
  "detach",
]);

// --- Type-derived helpers ---
const isSet = computed(() => props.type === "set");
const isProject = computed(() => props.type === "project");
const isCharacter = computed(() => props.type === "character");
const isFace = computed(() => props.type === "face");
// Both people modes list characters and can offer the create row.
const listsPeople = computed(() => isCharacter.value || isFace.value);
// A picture can be in many sets and carry many characters, but it has exactly
// one project and a face has exactly one person - so only the first two are a
// multi-selectable listbox.
const isMultiSelect = computed(() => isSet.value || isCharacter.value);

// `searchLabel` and `listLabel` are the accessible names for the search box and
// the option list. They are separate from the placeholder because a placeholder
// is not a label: it disappears as soon as the user types.
const config = computed(() => {
  if (isSet.value) {
    return {
      icon: "mdi-folder-plus",
      ariaLabel: "Set",
      searchPlaceholder: "Search sets...",
      searchLabel: "Search sets",
      listLabel: "Sets",
      loadingText: "Loading sets...",
      emptyText: "No sets found",
    };
  }
  if (isProject.value) {
    return {
      icon: "mdi-briefcase-edit-outline",
      ariaLabel: "Set project",
      searchPlaceholder: "Search projects...",
      searchLabel: "Search projects",
      listLabel: "Projects",
      loadingText: "Loading projects...",
      emptyText: "No projects found",
    };
  }
  if (isFace.value) {
    return {
      icon: "mdi-account-outline",
      ariaLabel: "Assign this face to a person",
      searchPlaceholder: "Search people...",
      searchLabel: "Search people",
      listLabel: "People",
      loadingText: "Loading people...",
      emptyText: "No people found",
    };
  }
  return {
    icon: "mdi-account-plus",
    ariaLabel: "Set character",
    searchPlaceholder: "Search characters...",
    searchLabel: "Search characters",
    listLabel: "Characters",
    loadingText: "Loading characters...",
    emptyText: "No characters found",
  };
});

const effectiveLabel = computed(() => {
  if (props.label !== null) return props.label;
  if (isSet.value) return "Set";
  if (isProject.value) return "Project";
  // The face trigger reads as the current state, like the select it replaced.
  if (isFace.value) return props.assignedCharacterName || "Unassigned";
  return "Person";
});

// --- Core state ---
const rootRef = ref(null);
const menuRef = ref(null);
const searchInputRef = ref(null);
const menuOpen = ref(false);
const searchQuery = ref("");
const statusMessage = ref("");
const membersById = ref({}); // key: item.key → Set<string> of subject IDs

/**
 * The membership in play: the host's when it supplied one, else what was read.
 *
 * Resolved once so no reader has to remember which mode it is in, and so the
 * host's map cannot be half-applied - every consumer of membership goes through
 * this.
 */
const effectiveMembers = computed(() => props.membership ?? membersById.value);

/**
 * Whether this control writes, or only announces.
 *
 * `face` and `project` were already announce-only before the flag existed, so
 * they are listed here rather than converted: the behaviour is unchanged and
 * the flag simply has three users on its first day instead of one.
 */
const writesAreHosted = computed(
  () =>
    props.hostOwnsWrites ||
    Boolean(props.membership) ||
    isFace.value ||
    isProject.value,
);
// The trigger's aria-controls target. Several of these controls sit in one menu,
// so the id has to be per-instance.
const listboxId = useId();
// The pinned person's block (#2124) is a second listbox; the trigger controls
// both, so assistive tech is pointed at the person's sets too.
const pinnedListboxId = `${listboxId}-person`;
const ariaControls = computed(() =>
  pinnedPerson.value ? `${pinnedListboxId} ${listboxId}` : listboxId,
);
// Membership is a live per-selection read, so until it lands we know which
// entities exist but not which ones this selection is already in. Toggling is
// held back until then; the list itself renders immediately.
const membershipLoaded = ref(false);
let statusTimer = null;

// The entity lists are shared, cached and revalidated centrally, so this menu
// renders from whatever the store already has and never waits on the network.
const entityLists = useEntityListsStore();
const entityKind = computed(() =>
  isSet.value ? "sets" : isProject.value ? "projects" : "characters",
);
const isLoading = computed(() => entityLists.isLoading(entityKind.value));

// Set-only state
// { id, name }, shared by every Set menu.
const lastUsedItem = computed({
  get: () => entityLists.lastUsedSet,
  set: (set) => (entityLists.lastUsedSet = set),
});

// Character-only state
const picturesWithFaces = ref(new Set());

const flyoutFlipped = ref(false);
// The flyout's width cap when neither side has room for all of it, else null.
const flyoutMaxWidth = ref(null);
const flyoutClickedOpen = ref(false);

/**
 * Whether the menu actually floats, which is `floatMenu` MINUS the combination
 * it cannot serve.
 *
 * The prop doc has said "incompatible with `placement="right"`" since it was
 * written, and saying it was not enough: the model shelf's row context menu
 * passed both, and the flyout came out below the row it hangs off and outside
 * the `.ate` root it hovers off, so reaching for it fired `mouseleave` and shut
 * it. Refused here rather than at each call site - the guard belongs where all
 * of them route through, and a combination that is documented as meaningless
 * should not be representable.
 */
const flyout = computed(() => props.placement === "right");
const floating = computed(() => props.floatMenu && !flyout.value);

// Dynamic max-height so the menu never runs off the bottom of the screen: measure
// the menu's top in the viewport and cap its height to what's left below it. The
// inner .ate-list scrolls; the search box and status stay pinned. Recomputed on
// open and on resize/scroll (scroll uses capture, to catch a scrolling ancestor
// such as the sidebar when this is a flyout).
const menuStyle = ref({});

// Breathing room to the trigger, keep-off distance from the viewport edges, and
// the height below which "below the trigger" counts as not fitting.
const MENU_GAP_PX = 8;
const MENU_MARGIN_PX = 8;
const MENU_MIN_HEIGHT_PX = 140;

function sizeMenu() {
  nextTick(() => {
    // A flyout's SIDE is as viewport-dependent as its height, and this is the
    // function the `resize` and capture-phase `scroll` listeners call - so a
    // menu that is already open follows the window rather than keeping the side
    // it was opened on. Hover cannot stand in for this: a keyboard user never
    // fires one, and that is the case the flip used to depend on entirely.
    measureFlyoutSide();
    const el = menuRef.value;
    if (!el) return;
    if (!floating.value) {
      // A flyout hangs down from its row; with too little room below it opens
      // upwards, its bottom level with the row's, as `v-submenu-fit` does for
      // every `.ctx-submenu`. Measured off the row, never the menu, which the
      // flip itself moves. It is `position: fixed`, so a host menu that
      // scrolls on a short window does not clip it, and is placed beside the
      // row here, against the box a fixed element is placed in.
      const row = flyout.value ? rootRef.value?.getBoundingClientRect() : null;
      if (row) {
        const frame = fixedFrame(el);
        const side = flyoutFlipped.value
          ? { left: "auto", right: `${Math.round(frame.right - row.left)}px` }
          : { left: `${Math.round(row.right - frame.left)}px`, right: "auto" };
        const below = window.innerHeight - row.top - 12;
        const above = row.bottom - 12;
        if (below < MENU_MIN_HEIGHT_PX && above > below) {
          menuStyle.value = {
            ...side,
            top: "auto",
            bottom: `${Math.round(frame.bottom - row.bottom)}px`,
            maxHeight: `${Math.round(above)}px`,
          };
          return;
        }
        menuStyle.value = {
          ...side,
          top: `${Math.round(row.top - frame.top)}px`,
          bottom: "auto",
          maxHeight: `${Math.max(MENU_MIN_HEIGHT_PX, Math.round(below))}px`,
        };
        return;
      }
      const top = row?.top ?? el.getBoundingClientRect().top;
      const avail = window.innerHeight - top - 12;
      menuStyle.value = {
        maxHeight: `${Math.max(MENU_MIN_HEIGHT_PX, Math.round(avail))}px`,
      };
      return;
    }
    // Floating: the menu no longer moves with its parent, so POSITION is
    // recomputed here too, not just height. This runs on open and on the
    // resize / capture-phase scroll listeners openMenu() already registers;
    // capture phase is what catches the lightbox sidebar scrolling, since the
    // scrolling ancestor is not the window.
    const anchor = rootRef.value?.getBoundingClientRect();
    if (!anchor) return;
    const width = el.getBoundingClientRect().width || entityMenuWidth();
    const left = Math.max(
      MENU_MARGIN_PX,
      Math.min(anchor.left, window.innerWidth - width - MENU_MARGIN_PX),
    );
    const below =
      window.innerHeight - anchor.bottom - MENU_GAP_PX - MENU_MARGIN_PX;
    const above = anchor.top - MENU_GAP_PX - MENU_MARGIN_PX;
    // Flip up for a trigger low in the sidebar, but only when that is actually
    // roomier: near the bottom of a short viewport both are cramped and the
    // menu should stay put and scroll internally.
    const flipUp = below < MENU_MIN_HEIGHT_PX && above > below;
    const maxHeight = Math.max(
      MENU_MIN_HEIGHT_PX,
      Math.round(flipUp ? above : below),
    );
    // Anchoring the flipped menu by its BOTTOM avoids needing its height,
    // which is not known until after max-height has been applied.
    menuStyle.value = flipUp
      ? {
          left: `${Math.round(left)}px`,
          top: "auto",
          bottom: `${Math.round(window.innerHeight - anchor.top + MENU_GAP_PX)}px`,
          maxHeight: `${maxHeight}px`,
        }
      : {
          left: `${Math.round(left)}px`,
          top: `${Math.round(anchor.bottom + MENU_GAP_PX)}px`,
          bottom: "auto",
          maxHeight: `${maxHeight}px`,
        };
  });
}

// --- Normalised subject IDs ---
const normalisedPictureIds = computed(() =>
  (Array.isArray(props.subjectIds) ? props.subjectIds : [])
    .map((id) => String(id))
    .filter(Boolean),
);

const normalisedIdsKey = computed(() => normalisedPictureIds.value.join("|"));

// --- Items, read straight through the shared list store ---
const items = computed(() => {
  if (isSet.value) {
    return entityLists.pictureSets
      .filter((s) => !s?.reference_character)
      .map((s) => ({
        id: s.id,
        key: String(s.id),
        name: s.name,
        count: s.picture_count ?? null,
        parentCharacterId: s.parent_character_id ?? null,
      }));
  }
  if (isProject.value) {
    return entityLists.projects
      .map((row) => ({
        id: Number(row?.id),
        name: String(row?.name || "").trim() || `Project ${row?.id}`,
      }))
      .filter((row) => Number.isFinite(row.id) && row.id > 0)
      .sort((a, b) => a.name.localeCompare(b.name))
      .map((p) => ({
        id: p.id,
        key: `project-${p.id}`,
        name: p.name,
        count: null,
      }));
  }
  return [...entityLists.characters]
    .sort((a, b) => String(a?.name || "").localeCompare(String(b?.name || "")))
    .map((c) => ({ id: c.id, key: String(c.id), name: c.name, count: null }));
});

// --- Filtered items list ---
const filteredItems = computed(() => {
  // Face mode leads with the clear-assignment row, the single-select
  // counterpart of unchecking a box.
  const base = isFace.value
    ? [{ id: null, key: "face-unassigned", name: "Unassigned" }, ...items.value]
    : items.value;
  const needle = searchQuery.value.trim().toLowerCase();
  if (!needle) return base;
  return base.filter((item) =>
    String(item.name || "")
      .toLowerCase()
      .includes(needle),
  );
});

// --- The current person's block (#2124, set type only) ---
// When the view is a person, or a set under one, that person's child sets and
// "New set in <Person>…" are pinned above every other set, and search filters
// only the rest, so filing into a person's sets is one click however large the
// library. On a view with no person, a selection that shows one person and no
// other stands in for it.
const selectionStore = useSelectionStore();
const soleSelectionPersonId = ref(null);

const viewPersonId = computed(() => {
  const viewed = Number(selectionStore.selectedCharacter);
  if (Number.isFinite(viewed) && viewed > 0) return viewed;
  const setIds = selectionStore.selectedSetIds ?? [];
  if (setIds.length !== 1) return null;
  return ancestorsOf(setIds[0], entityLists.pictureSets).characterId;
});

const pinnedPerson = computed(() => {
  if (!isSet.value) return null;
  const id = viewPersonId.value ?? soleSelectionPersonId.value;
  if (id == null) return null;
  return entityLists.characters.find((c) => Number(c.id) === id) ?? null;
});

const pinnedItems = computed(() =>
  pinnedPerson.value
    ? items.value.filter(
        (item) => Number(item.parentCharacterId) === Number(pinnedPerson.value.id),
      )
    : [],
);

/** The list as groups: the pinned person's block, then everything else. */
const listGroups = computed(() => {
  if (!pinnedPerson.value) {
    return [{ key: "all", pinned: false, items: filteredItems.value }];
  }
  const pinnedKeys = new Set(pinnedItems.value.map((item) => item.key));
  return [
    {
      key: "person",
      pinned: true,
      items: pinnedItems.value,
      listLabel: `${pinnedPerson.value.name}'s sets`,
    },
    {
      key: "others",
      pinned: false,
      label: "Other sets",
      items: filteredItems.value.filter((item) => !pinnedKeys.has(item.key)),
    },
  ];
});

const listedCount = computed(() =>
  listGroups.value.reduce((sum, group) => sum + group.items.length, 0),
);

// --- Item state helpers ---
// A set frozen by the lock cannot gain or lose members.
function isItemLocked(item) {
  return isSet.value && !!props.lockedSetIds?.has?.(item.id);
}

function isItemDisabled(item) {
  if (props.readonly) return true;
  // Face mode is scoped by a face, not by a picture selection.
  if (isFace.value) return !props.faceId;
  if (!normalisedPictureIds.value.length) return true;
  if (isItemLocked(item)) return true;
  if (isCharacter.value) return false;
  // A set/project toggle is a diff against current membership, so it stays
  // inert for the moment between the list rendering and the membership landing.
  return !membershipLoaded.value;
}

// Face mode: exactly one row is selected, so the glyph is a radio, and it stays
// on-dark-surface in BOTH states. The shape carries selected/unselected, which
// is what lets the olive be spent on the create row alone.
function isFaceItemSelected(item) {
  if (!isFace.value) return false;
  const current =
    props.assignedCharacterId != null ? String(props.assignedCharacterId) : "";
  const value = item?.id != null ? String(item.id) : "";
  return current === value;
}

function getItemGlyph(item) {
  if (isFace.value) {
    return isFaceItemSelected(item)
      ? "mdi-radiobox-marked"
      : "mdi-radiobox-blank";
  }
  const state = getItemState(item);
  if (state === "checked") return "mdi-checkbox-marked";
  if (state === "partial") return "mdi-minus-box-outline";
  return "mdi-checkbox-blank-outline";
}

// The option's ARIA state. `aria-selected` is what a listbox option is expected
// to expose; `aria-checked` (and "mixed" least of all) is not reliably announced
// on one, so partial membership is carried as text in the row instead. "false"
// for a partial row is not a lie: clicking it adds the rest of the selection,
// exactly like an unchecked row, because only "checked" removes.
function getAriaSelected(item) {
  if (isFace.value) return isFaceItemSelected(item) ? "true" : "false";
  return getItemState(item) === "checked" ? "true" : "false";
}

function getItemState(item) {
  const ids = normalisedPictureIds.value;
  if (!ids.length) return "unchecked";
  const members = effectiveMembers.value?.[item.key];
  if (!members || members.size === 0) return "unchecked";

  // The face narrowing is a PICTURE rule - a picture with no face cannot be a
  // character member - so it must not survive into host-driven mode. Left in,
  // it would filter the shelf's adapter ids against a set that never contains
  // them, and every row would read `unchecked` however many were attached.
  const relevantIds =
    isCharacter.value && !props.membership
      ? ids.filter((id) => picturesWithFaces.value.has(String(id)))
      : ids;
  if (!relevantIds.length) return "unchecked";

  const matched = relevantIds.filter((id) => members.has(String(id))).length;
  if (matched === 0) return "unchecked";
  if (matched === relevantIds.length) return "checked";
  return "partial";
}

function isLastUsedItem(item) {
  return Boolean(
    isSet.value &&
      !writesAreHosted.value &&
      lastUsedItem.value &&
      item?.id === lastUsedItem.value.id,
  );
}

// --- Create-person affordance (character type only, opt-in) ---
// Rendered only when the host declares it handles the "create" event via
// `allowCreate`. Disabled under the same conditions as sibling rows:
// read-only sessions and an empty picture selection. Creation logic lives in
// the host; this component only announces the intent, carrying the typed
// query.
const canCreate = computed(() => listsPeople.value && props.allowCreate);
// Sets: "New set in <Person>…" in the pinned block, else a plain "New set…".
const canCreateSet = computed(() => isSet.value && props.allowCreate);

const trimmedQuery = computed(() => searchQuery.value.trim());

const createDisabled = computed(() => {
  if (props.readonly) return true;
  // Each people mode is gated by whatever it acts on.
  return isFace.value ? !props.faceId : !normalisedPictureIds.value.length;
});

const showEmptyCreateRow = computed(
  () =>
    canCreate.value &&
    !isLoading.value &&
    filteredItems.value.length === 0 &&
    trimmedQuery.value.length > 0,
);

function requestCreateSet() {
  if (!canCreateSet.value || createDisabled.value) return;
  const person = pinnedPerson.value;
  closeMenu();
  emit("create", {
    characterId: person ? Number(person.id) : null,
    name: person?.name ?? "",
  });
}

function requestCreate() {
  if (!canCreate.value || createDisabled.value) return;
  const query = trimmedQuery.value;
  // Capture the query BEFORE closeMenu(), which clears the search box.
  closeMenu();
  emit("create", query);
}

// Enter in the search box activates the empty-state create row when the query
// matches nothing; with matches on screen it stays inert (clicking a row is
// the assignment gesture, and Enter must not create a duplicate person).
function onSearchEnter() {
  if (!showEmptyCreateRow.value) return;
  requestCreate();
}

// --- Menu open/close ---
function toggleMenu() {
  if (props.disabled) return;
  if (props.placement === "right") {
    // A second click closes the flyout. The first one only opens or keeps it:
    // with a mouse, hover has already opened it by the time of the click.
    if (menuOpen.value && flyoutClickedOpen.value) {
      closeMenu();
    } else {
      if (!menuOpen.value) openMenu();
      // Deliberate activation (click, Enter, Space) puts the caret in the search
      // box, same as the default placement. Hover-open goes through
      // onFlyoutMouseenter instead and moves focus only once a letter is typed.
      pinFlyout();
      nextTick(() => searchInputRef.value?.focus());
    }
    return;
  }
  menuOpen.value = !menuOpen.value;
  if (menuOpen.value) {
    openMenu();
  } else {
    closeMenu();
  }
}

/** Keep a flyout open until a click outside it, instead of until hover-out. */
function pinFlyout() {
  flyoutClickedOpen.value = true;
  document.removeEventListener("keydown", onHoverTyping, true);
  document.addEventListener("pointerdown", handleOutsideClick, true);
}

/**
 * The first character typed over a flyout that hover opened goes to its search
 * box, and the flyout stays open from then on (#4068). Opening by hover must
 * not move focus itself: the pointer crosses these rows on its way elsewhere.
 *
 * Focus moves during keydown, so the browser enters the character in the box.
 * It stops here, or the grid would also take the letter as a shortcut.
 */
function onHoverTyping(event) {
  // Space is left out: it presses the focused row.
  if (event.key.length !== 1 || event.key === " ") return;
  if (event.ctrlKey || event.altKey || event.metaKey) return;
  if (isTypingTarget(event.target)) return;
  event.stopPropagation();
  pinFlyout();
  searchInputRef.value?.focus();
}

/**
 * Which side a flyout opens on, and how wide it may be there, measured off the
 * trigger.
 *
 * It opens to the right when the full `--filter-menu-w` fits there, and
 * otherwise on whichever side has more room. When even that side is too narrow
 * (a narrow window with the menu near the middle) the width is capped to the
 * room on that side, so the menu never hangs off the edge. The width is the
 * token's, not `offsetWidth`, which would read back the cap set last time.
 * 8px is the same keep-off distance `sizeMenu` uses. It used to live in
 * `onFlyoutMouseenter` alone, so a flyout opened from the KEYBOARD near the
 * right edge kept the last measurement - `false` on the first open - and
 * painted off-screen with nothing to clamp it.
 *
 * Three callers, and each covers a case the others cannot: `openMenu`
 * synchronously, so the first paint is already on the correct side; `sizeMenu`,
 * which is what the `resize` / `scroll` listeners call, so an open menu follows
 * the window; and `onFlyoutMouseenter`, which is the only one that sees a hover
 * of an already-open menu.
 */
function measureFlyoutSide() {
  if (props.placement !== "right") return;
  const rect = rootRef.value?.getBoundingClientRect();
  if (!rect) return;
  const width = entityMenuWidth();
  const right = window.innerWidth - MENU_MARGIN_PX - rect.right;
  const left = rect.left - MENU_MARGIN_PX;
  flyoutFlipped.value = width > right && left > right;
  const room = Math.floor(flyoutFlipped.value ? left : right);
  flyoutMaxWidth.value = width > room ? `${Math.max(0, room)}px` : null;
}

function openMenu() {
  menuOpen.value = true;
  measureFlyoutSide();
  // Stale-while-revalidate, both halves fired without awaiting: the list is
  // already on screen from the store's cache, and revalidating on open is the
  // only invalidation a share/scoped session gets (the ws stream is owner-only).
  entityLists.refresh(entityKind.value);
  // The pinned person block names a person, so a set list needs the people too;
  // once is enough, since nothing on it is a membership.
  if (isSet.value && !entityLists.has("characters")) {
    entityLists.refresh("characters");
  }
  fetchMembers();
  sizeMenu();
  window.addEventListener("resize", sizeMenu);
  window.addEventListener("scroll", sizeMenu, true);
  if (props.placement !== "right") {
    nextTick(() => searchInputRef.value?.focus());
    document.addEventListener("pointerdown", handleOutsideClick, true);
  }
}

function closeMenu() {
  // Whoever was driving the menu from the keyboard is about to lose their focus
  // holder, so hand it back to the trigger instead of dropping it on <body>.
  // Guarded on focus actually being inside: a hover-out or a click elsewhere
  // must not yank focus away from wherever the user just went.
  const returnFocus = menuRef.value?.contains(document.activeElement) ?? false;
  menuOpen.value = false;
  searchQuery.value = "";
  window.removeEventListener("resize", sizeMenu);
  window.removeEventListener("scroll", sizeMenu, true);
  document.removeEventListener("keydown", onHoverTyping, true);
  if (flyoutClickedOpen.value) {
    document.removeEventListener("pointerdown", handleOutsideClick, true);
    flyoutClickedOpen.value = false;
  }
  if (props.placement !== "right") {
    document.removeEventListener("pointerdown", handleOutsideClick, true);
  }
  if (returnFocus) focusTrigger();
}

// --- Keyboard ownership ---
// Navigation lives here rather than in each host's roving-focus query: with
// `floatMenu` the menu is teleported to <body>, so a host keydown listener never
// sees these keys at all. Order is [search box, ...enabled rows]; no wrapping, so
// ArrowUp off the first row lands back in the search box.
function navigableItems() {
  const menu = menuRef.value;
  if (!menu) return [];
  // Options only. The create rows share `.ate-item` but sit outside the listbox
  // on purpose, and they are actions rather than choices, so they keep their
  // normal Tab order instead of joining this roving focus.
  const rows = Array.from(
    menu.querySelectorAll('[role="option"]:not([disabled])'),
  );
  const input = searchInputRef.value;
  return input ? [input, ...rows] : rows;
}

function onMenuKeydown(event) {
  if (!menuOpen.value) return;
  const key = event.key;
  const inSearch = event.target === searchInputRef.value;

  if (key === "Escape") {
    // The first Escape dismisses this list only. Hosts that also watch Escape
    // (the grid context menu) exempt events originating inside `.ate-menu`, so
    // the menu behind us survives and takes the second press.
    event.preventDefault();
    event.stopPropagation();
    if (isImeKey(event)) return;
    closeMenu();
    return;
  }

  // Every other key of a composition in the search box is the input method's.
  // It stops here too: the menu around this control would take the arrows
  // (SelectionMenu) or close on a Tab (the Studio card menu).
  if (inSearch && isImeKey(event)) {
    event.stopPropagation();
    return;
  }

  // "Back" in the flyout idiom. Inside the search box only at caret start, so
  // it stays a text-editing key while there is text to move through.
  if (key === "ArrowLeft" && props.placement === "right") {
    if (
      inSearch &&
      !(event.target.selectionStart === 0 && event.target.selectionEnd === 0)
    ) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    closeMenu();
    return;
  }

  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) return;
  // Home/End keep their text-editing meaning while the caret is in the search box.
  if (inSearch && (key === "Home" || key === "End")) return;
  const items = navigableItems();
  if (!items.length) return;
  event.preventDefault();
  event.stopPropagation();
  const rows = items.filter((el) => el !== searchInputRef.value);
  const current = items.indexOf(document.activeElement);
  let target;
  if (key === "Home") target = rows[0];
  else if (key === "End") target = rows[rows.length - 1];
  else if (key === "ArrowDown")
    target = items[Math.min(current + 1, items.length - 1)];
  else target = items[Math.max(current - 1, 0)];
  target?.focus();
}

function onFlyoutMouseenter() {
  if (props.placement !== "right" || props.disabled) return;
  // Re-measured on a hover of an ALREADY-open menu too, which is the one case
  // `openMenu` cannot cover: the window may have been resized under it.
  if (menuOpen.value) {
    sizeMenu();
    return;
  }
  openMenu();
  document.addEventListener("keydown", onHoverTyping, true);
}

function onFlyoutMouseleave() {
  if (props.placement !== "right") return;
  if (flyoutClickedOpen.value) return; // user clicked to open - keep it open
  closeMenu();
}

function handleOutsideClick(event) {
  const target = event?.target;
  if (!target || !(target instanceof HTMLElement)) return;
  if (rootRef.value?.contains(target)) return;
  if (menuRef.value?.contains(target)) return;
  closeMenu();
}

// --- Membership (a live per-selection read) ---
// Membership is NOT cached: it answers "is *this* selection in each entity",
// which changes with every click. It is fetched alongside the list rather than
// before it, so the flyout paints its rows immediately and the checkmarks fill
// in a moment later. Every response is stamped with the selection it was asked
// for and dropped if the selection has moved on, so one selection's membership
// can never bleed into the next.
async function fetchMembers() {
  const ids = normalisedPictureIds.value;
  const requestKey = normalisedIdsKey.value;
  // The last selection's person must not pin while this one is read.
  soleSelectionPersonId.value = null;
  // Host-driven: the membership arrived as a prop, so there is nothing to read
  // and the picture readers would not understand these ids anyway.
  if (props.membership) {
    membershipLoaded.value = true;
    return;
  }
  if (!props.backendUrl || !ids.length) {
    membersById.value = {};
    picturesWithFaces.value = new Set();
    membershipLoaded.value = false;
    return;
  }
  try {
    const next = isSet.value
      ? await readSetMembers(ids)
      : isProject.value
        ? await readProjectMembers(ids)
        : await readCharacterMembers(ids);
    if (requestKey !== normalisedIdsKey.value) return; // selection moved on
    // Nothing above this guard may write component state: the readers are pure
    // reads that hand everything back, so a superseded response is discarded
    // whole rather than leaking one of its halves.
    membersById.value = next.members;
    if (next.withFaces) picturesWithFaces.value = next.withFaces;
    if (isSet.value) soleSelectionPersonId.value = next.solePerson ?? null;
    membershipLoaded.value = true;
  } catch (e) {
    if (requestKey !== normalisedIdsKey.value) return;
    console.warn(
      `[AddToEntityControl] failed to read ${props.type} membership for ${ids.length} picture(s):`,
      e,
    );
    membersById.value = {};
    picturesWithFaces.value = new Set();
    membershipLoaded.value = false;
  }
}

async function readSetMembers(ids) {
  // Side by side: the person read must not hold up the rows' membership.
  const [read, solePerson] = await Promise.all([
    getPictureSetMembership(ids, {
      includeDeleted: props.includeDeletedMembers ?? false,
    }),
    soleSelectionPerson(ids),
  ]);
  const data = read ?? {};
  const members = {};
  Object.entries(data).forEach(([setId, memberIds]) => {
    members[String(setId)] = new Set(
      (Array.isArray(memberIds) ? memberIds : []).map(String),
    );
  });
  return { members, withFaces: null, solePerson };
}

/**
 * The one person every selected picture shows, when no other person is in
 * any of them; null otherwise. Not asked when the view names a person, nor by
 * a host that cannot create the set (the block's reason to exist).
 */
async function soleSelectionPerson(ids) {
  if (viewPersonId.value != null || !props.allowCreate) return null;
  try {
    const data = (await getCharacterMembership(ids)) ?? {};
    const people = Object.entries(data.character_assignments ?? {}).filter(
      ([, picIds]) => (picIds ?? []).length > 0,
    );
    if (people.length !== 1) return null;
    const [charId, picIds] = people[0];
    const shown = new Set(picIds.map(String));
    return ids.every((id) => shown.has(String(id))) ? Number(charId) : null;
  } catch (e) {
    console.warn(
      `[AddToEntityControl] could not read who ${ids.length} picture(s) show; the set list opens without a pinned person:`,
      e,
    );
    return null;
  }
}

async function readProjectMembers(ids) {
  const data = (await getProjectMembership(ids)) ?? {};
  const assignments = data.project_assignments ?? {};
  const unassignedIds = data.unassigned_picture_ids ?? [];
  const members = { unassigned: new Set(unassignedIds.map(String)) };
  Object.entries(assignments).forEach(([projectId, picIds]) => {
    members[`project-${projectId}`] = new Set((picIds ?? []).map(String));
  });
  return { members, withFaces: null };
}

async function readCharacterMembers(ids) {
  const data = (await getCharacterMembership(ids)) ?? {};
  const members = {};
  Object.entries(data.character_assignments ?? {}).forEach(
    ([charId, picIds]) => {
      members[String(charId)] = new Set(picIds.map(String));
    },
  );
  // Handed back rather than assigned here: this runs before fetchMembers'
  // selection guard, so writing it in place would leak a superseded
  // selection's face ids past the discard.
  return {
    members,
    withFaces: new Set((data.pictures_with_faces ?? []).map(String)),
  };
}

/**
 * Handle a failed assignment.
 *
 * A 404 means the cached list named an entity the server no longer has, so the
 * cache is refetched rather than left to offer the same dead row again.
 */
function reportToggleFailure(e, fallback) {
  const status = e?.response?.status;
  const detail = errorDetail(e) || e?.message || String(e);
  console.warn(
    `[AddToEntityControl] ${props.type} assignment failed (status=${status ?? "n/a"}):`,
    e,
  );
  if (status === 404) {
    entityLists.invalidate([entityKind.value]);
    return `${effectiveLabel.value} no longer exists`;
  }
  return detail ? String(detail) : fallback;
}

// --- Toggle dispatch ---
async function toggleItem(item) {
  if (isItemDisabled(item)) return;
  if (isFace.value) {
    selectFacePerson(item);
    return;
  }
  if (isProject.value) {
    toggleProject(item);
    return;
  }
  // Announce-only: the host holds the API. The payload carries the resolved
  // intent rather than the raw click, because only this component knows whether
  // a partially-applied entity resolves up (it does) and therefore which
  // subjects still need writing.
  if (writesAreHosted.value) {
    announceToggle(item);
    return;
  }
  if (isSet.value) await toggleSet(item);
  else await toggleCharacter(item);
}

/**
 * Emit what a click means, for a host that owns the writes.
 *
 * `attach` / `detach` rather than `added` / `removed`: those two are already
 * spoken for by the picture modes, carry `pictureIds`, and are forwarded
 * verbatim into grid stores. A new name keeps this addition from reaching any
 * existing listener.
 */
function announceToggle(item) {
  const ids = normalisedPictureIds.value;
  if (!ids.length) return;
  const members = effectiveMembers.value?.[item.key];
  const state = getItemState(item);
  if (state === "checked") {
    emit("detach", {
      entityType: props.type,
      entityId: item.id,
      subjectIds: ids,
    });
  } else {
    // Partial resolves UP, the same rule the writing paths apply: only the
    // subjects that are not already in get written, and nothing is detached.
    const missing = members
      ? ids.filter((id) => !members.has(String(id)))
      : ids;
    if (!missing.length) return;
    emit("attach", {
      entityType: props.type,
      entityId: item.id,
      entityName: item.name,
      subjectIds: missing,
    });
  }
  closeMenu();
}

// Face mode performs no writes: the host owns the face-level API calls and its
// optimistic bookkeeping, so this only announces the choice. Re-picking the
// current person is a no-op rather than a redundant request.
function selectFacePerson(item) {
  if (isFaceItemSelected(item)) {
    closeMenu();
    return;
  }
  if (item?.id == null) {
    emit("unassign", { faceId: props.faceId });
  } else {
    emit("assign", {
      faceId: props.faceId,
      characterId: item.id,
      characterName: item.name,
    });
  }
  closeMenu();
}

async function toggleSet(item) {
  if (!item?.id) return;
  const ids = normalisedPictureIds.value;
  if (!ids.length) return;
  const members = membersById.value?.[item.key];
  const state = getItemState(item);
  const shouldRemove = state === "checked";
  const idsToAdd = members ? ids.filter((id) => !members.has(String(id))) : ids;
  const idsToRemove = members
    ? ids.filter((id) => members.has(String(id)))
    : [];
  if (!shouldRemove && !idsToAdd.length) {
    statusMessage.value = "Already in set";
    return;
  }
  if (shouldRemove && !idsToRemove.length) {
    statusMessage.value = "Not in set";
    return;
  }
  statusMessage.value = shouldRemove ? "Removing..." : "Adding...";
  try {
    if (shouldRemove) {
      await Promise.all(
        idsToRemove.map((id) =>
          removePictureFromSet(item.id, id),
        ),
      );
      statusMessage.value = `Removed from ${item.name}`;
      emit("added", {
        setId: item.id,
        pictureIds: idsToRemove,
        action: "removed",
      });
      applyOptimisticMembership(item.key, "removed", idsToRemove);
    } else {
      const result = await bulkAddPicturesToSet(item.id, idsToAdd);
      if (result?.added === 0) {
        // The membership read was stale: they were in the set already.
        statusMessage.value = "Already in set";
        scheduleStatusClear();
        return;
      }
      statusMessage.value = `Added to ${item.name}`;
      emit("added", { setId: item.id, pictureIds: idsToAdd, action: "added" });
      lastUsedItem.value = { id: item.id, name: item.name };
      applyOptimisticMembership(item.key, "added", idsToAdd);
    }
    // The membership just moved, so the list's picture counts did too: ask the
    // server again rather than patching the shared cache from here.
    entityLists.invalidate(["sets"]);
  } catch (e) {
    const detail = errorDetail(e) || e?.message || String(e);
    statusMessage.value = String(detail).includes("already in set")
      ? "Already in set"
      : reportToggleFailure(
          e,
          shouldRemove ? "Failed to remove" : "Failed to add",
        );
  }
  scheduleStatusClear();
}

function toggleProject(item) {
  const ids = normalisedPictureIds.value;
  if (!ids.length) return;
  const state = getItemState(item);
  if (item.id == null && state === "checked") {
    statusMessage.value = "Already unassigned";
    return;
  }
  const shouldRemove = item.id != null && state === "checked";
  const action = shouldRemove ? "removed" : "added";
  statusMessage.value = shouldRemove ? "Removing..." : "Adding...";
  emit("selected", {
    projectId: item.id ?? null,
    projectName: item.name,
    action,
    pictureIds: ids,
    expandStacks: props.expandStacks,
  });
  applyOptimisticProjectUpdate(item, action, ids);
  statusMessage.value =
    action === "removed"
      ? `Removed from ${item.name}`
      : item.id == null
        ? "Set to unassigned"
        : `Added to ${item.name}`;
  scheduleStatusClear(1600);
}

/**
 * Update membersById based on just-written updates.
 *
 * Replacing the map rather than mutating the Set in place matches
 * `applyOptimisticProjectUpdate`; either one re-renders the row.
 */
function applyOptimisticMembership(key, action, ids) {
  if (!ids?.length) return;
  const next = { ...membersById.value };
  const bucket = new Set(next[key] ?? []);
  for (const id of ids) {
    if (action === "removed") bucket.delete(String(id));
    else bucket.add(String(id));
  }
  next[key] = bucket;
  membersById.value = next;
}

function applyOptimisticProjectUpdate(item, action, ids) {
  const next = { ...membersById.value };
  const unassignedKey = "unassigned";
  if (!(next[unassignedKey] instanceof Set)) next[unassignedKey] = new Set();
  for (const proj of items.value) {
    if (!(next[proj.key] instanceof Set)) next[proj.key] = new Set();
  }

  if (item.id == null && action === "added") {
    for (const proj of items.value) {
      ids.forEach((id) => next[proj.key].delete(String(id)));
    }
    ids.forEach((id) => next[unassignedKey].add(String(id)));
    membersById.value = next;
    return;
  }

  if (!(next[item.key] instanceof Set)) next[item.key] = new Set();

  if (action === "removed") {
    ids.forEach((id) => next[item.key].delete(String(id)));
    for (const id of ids) {
      const idStr = String(id);
      const stillAssigned = items.value.some(
        (proj) => next[proj.key] instanceof Set && next[proj.key].has(idStr),
      );
      if (!stillAssigned) next[unassignedKey].add(idStr);
    }
  } else {
    ids.forEach((id) => {
      next[item.key].add(String(id));
      next[unassignedKey].delete(String(id));
    });
  }
  membersById.value = next;
}

async function toggleCharacter(item) {
  if (!item?.id) return;
  const ids = normalisedPictureIds.value;
  if (!ids.length) return;
  const state = getItemState(item);

  if (state === "checked") {
    statusMessage.value = "Removing...";
    try {
      await removeCharacterFaces(item.id, ids);
      statusMessage.value = `Removed from ${item.name}`;
      emit("removed", { characterId: item.id, pictureIds: ids });
      applyOptimisticMembership(item.key, "removed", ids);
    } catch (e) {
      statusMessage.value = reportToggleFailure(e, "Failed to remove");
    }
  } else {
    const members = membersById.value?.[item.key];
    const idsToAdd = members
      ? ids.filter((id) => !members.has(String(id)))
      : ids;
    if (!idsToAdd.length) return;
    statusMessage.value = "Assigning...";
    try {
      const outcome = faceAssignmentOutcome(
        await addCharacterFaces(item.id, idsToAdd),
      );
      statusMessage.value = assignmentMessage(outcome, item.name);
      // A picture with no face was not assigned, so the host must not treat
      // it as one (the Unassigned view would drop its tile).
      if (outcome.joined) {
        emit("added", {
          characterId: item.id,
          pictureIds: idsThatJoined(ids, outcome),
        });
      }
      // Only pictures that actually have faces - a faceless picture cannot be
      // a character member, so the optimistic update must not invent one.
      applyOptimisticMembership(
        item.key,
        "added",
        idsToAdd.filter((id) => picturesWithFaces.value.has(String(id))),
      );
    } catch (e) {
      statusMessage.value = reportToggleFailure(e, "Failed to assign");
    }
  }
  scheduleStatusClear();
}

function scheduleStatusClear(delay = 2000) {
  if (statusTimer) clearTimeout(statusTimer);
  statusTimer = window.setTimeout(() => {
    statusMessage.value = "";
  }, delay);
}

// Set-only: add to last used set without opening menu
async function addToLastSet() {
  if (!lastUsedItem.value) return { error: "no-last-set" };
  const ids = normalisedPictureIds.value;
  if (!ids.length) return { error: "no-pictures" };
  const item = lastUsedItem.value;
  statusMessage.value = `Adding to ${item.name}...`;
  try {
    // Bulk add skips pictures already in the set instead of failing on them.
    const result = await bulkAddPicturesToSet(item.id, ids);
    if (result?.added === 0) {
      statusMessage.value = `Already in ${item.name}`;
      scheduleStatusClear();
      return { success: true, setName: item.name };
    }
    statusMessage.value = `Added to ${item.name}`;
    applyOptimisticMembership(String(item.id), "added", ids);
    emit("added", { setId: item.id, pictureIds: ids, action: "added" });
    scheduleStatusClear();
    return { success: true, setName: item.name };
  } catch (e) {
    const detail = errorDetail(e) || e?.message || String(e);
    statusMessage.value = String(detail).includes("already in set")
      ? `Already in ${item.name}`
      : reportToggleFailure(e, "Failed to add");
    // The set is gone: the next press opens the menu instead.
    if (e?.response?.status === 404) lastUsedItem.value = null;
    scheduleStatusClear();
    return { error: detail };
  }
}

onBeforeUnmount(() => {
  if (statusTimer) clearTimeout(statusTimer);
  document.removeEventListener("pointerdown", handleOutsideClick, true);
  document.removeEventListener("keydown", onHoverTyping, true);
  window.removeEventListener("resize", sizeMenu);
  window.removeEventListener("scroll", sizeMenu, true);
});

watch(
  () => normalisedIdsKey.value,
  () => {
    // Membership belongs to a selection, so it is dropped the moment the
    // selection changes - never carried over - and re-read only if the menu is
    // actually open. The entity list itself is selection-independent and stays.
    membersById.value = {};
    membershipLoaded.value = false;
    if (isCharacter.value) picturesWithFaces.value = new Set();
    if (menuOpen.value) fetchMembers();
  },
);

// Return the keyboard to this control's trigger, e.g. after a host dialog that
// this menu opened has closed.
function focusTrigger() {
  rootRef.value?.querySelector(".ate-btn")?.focus?.();
}

// Expose for external keyboard shortcut access (set type only) and focus return
defineExpose({
  addToLastSet,
  lastUsedSet: lastUsedItem,
  toggleMenu,
  closeMenu,
  focusTrigger,
});
</script>

<style scoped>
/* Sits in the selection pill beside the verbs' keycaps: the tight inset. */
.ate-kbd {
  padding: var(--kbd-pad-tight);
}

/* The menu surface and its rows are the shared `.ctx-menu` / `.ctx-item`
   (styles/context-menu.css). What stays here is placement, the pinned search /
   create / status parts around the list, and the stand-alone trigger. */
.ate {
  position: relative;
  display: inline-flex;
}

/* The stand-alone trigger. In flyout mode `.ate-btn` is a `.ctx-item` row, so
   none of these reach it: `:where` keeps the specificity the host overrides
   (Lightbox's face row, the shelf menu) were written against. */
:where(.ate:not(.ate--flyout)) .ate-btn {
  background-color: rgba(var(--v-theme-surface), 0.85);
  color: rgb(var(--v-theme-on-surface));
  padding: var(--space-1) var(--space-3);
  border-radius: var(--radius-sm);
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  line-height: 1.4;
}

:where(.ate--force-dark:not(.ate--flyout)) .ate-btn {
  background-color: rgba(var(--v-theme-dark-surface), 0.6);
  color: rgba(var(--v-theme-on-dark-surface), 1);
}

:where(.ate:not(.ate--flyout)) .ate-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

.ate--readonly .ate-btn {
  opacity: 0.5;
}

/* A read-only row still opens its list, so it is not `:disabled`, but it reads
   as its disabled neighbours in the menu do. */
.ate--flyout.ate--readonly .ate-btn {
  opacity: var(--opacity-disabled);
}

/* A translucent fill, so a filled control's hover: the neutral step, never a
   brightness filter. On the force-dark skin the theme's neutral would darken a
   dark fill in the light theme, so it takes the on-dark wash instead. */
:where(.ate:not(.ate--flyout)) .ate-btn:hover:not(:disabled) {
  background-image: var(--hover-neutral);
}

:where(.ate--force-dark:not(.ate--flyout)) .ate-btn:hover:not(:disabled) {
  background-image: linear-gradient(
    rgba(var(--v-theme-on-dark-surface), 0.16),
    rgba(var(--v-theme-on-dark-surface), 0.16)
  );
}

.ate-label {
  white-space: nowrap;
}

.ate-menu {
  position: absolute;
  top: calc(100% + 8px);
  left: 0;
  /* The checklist width the filter menus give their long rows (#3342): at the
     old 220px (185px as a flyout) a set name was cut at about 20 characters,
     too short to tell which set you were adding to. The max keeps it on a
     narrow window. A floating menu's position is clamped by sizeMenu(); a
     flyout only picks a side (measureFlyoutSide), and its hosts flip their
     own sub-menus on the same 320px so both open on one side. */
  width: var(--filter-menu-w);
  max-width: calc(100vw - 2 * var(--space-3));
  /* Flex column so the search box and status stay pinned while only the item list
     scrolls. The CSS cap is a fallback; sizeMenu() sets an exact viewport-aware
     max-height inline. overflow:hidden keeps the scroll area within the rounded card. */
  display: flex;
  flex-direction: column;
  max-height: 72vh;
  overflow: hidden;
  opacity: 0;
  transform: translateY(-6px);
  pointer-events: none;
  transition:
    opacity var(--dur-1) var(--ease-standard),
    transform var(--dur-1) var(--ease-standard);
  /* `--z-dropdown` (300), which is the token's own definition: "menus,
     popovers, tooltips anchored to a control". It was a bare `6`, which is
     BELOW `--z-sticky` (100) - so anywhere this menu opens over a sticky
     header it rendered behind it. Found on the model shelf, where the picker
     sits in the selection bar and the folder group headers are sticky; the bug
     was in this shared component, so every caller with a sticky neighbour had
     it. */
  z-index: var(--z-dropdown);
}

/* Floating mode (opt-in, see the `floatMenu` prop): the node has been teleported
   to <body>, so it is positioned against the viewport by sizeMenu() and needs
   its own stacking level. `--z-overlay` is the same token the grid context menu
   uses, and it clears the lightbox (`--z-drawer`) and everything inside it.
   Declared after `.ate-menu` so it wins at equal specificity. */
.ate-menu--floating {
  position: fixed;
  top: 0;
  left: 0;
  z-index: var(--z-overlay);
}

/* The scrolling region: only the item list scrolls when the menu is height-capped.
   min-height:0 lets it shrink inside the flex column so overflow actually engages. */
.ate-list {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.ate-menu.force-dark .ate-search {
  color: rgba(var(--v-theme-on-dark-surface), 0.55);
  background: rgba(var(--v-theme-on-dark-surface), 0.06);
}

.ate-menu.force-dark .ate-search input {
  color: rgb(var(--v-theme-on-dark-surface));
}

.ate-menu.force-dark .ate-item-key {
  border-color: rgba(var(--v-theme-on-dark-surface), 0.32);
  color: rgba(var(--v-theme-on-dark-surface), 0.9);
  background: rgba(var(--v-theme-on-dark-surface), 0.08);
}

.ate-menu.force-dark .ate-empty {
  color: rgba(var(--v-theme-on-dark-surface), 0.6);
}

.ate-menu.force-dark .ate-status {
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
}

.ate.open .ate-menu,
.ate-menu.open {
  opacity: 1;
  transform: translateY(0);
  pointer-events: auto;
}

/* The search field is the menu's one header part: inset from the full-bleed
   rows, which start below it. */
.ate-search {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
  margin: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-on-surface), 0.06);
}

/* The input draws no ring of its own; the search box it fills does. */
.ate-search:focus-within {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: var(--focus-offset);
  box-shadow: var(--focus-glow);
}

.ate-search input {
  background: transparent;
  border: none;
  color: rgb(var(--v-theme-on-surface));
  width: 100%;
  font-size: var(--text-xs);
  outline: none;
}

/* Current value: the shared row's treatment, keyed on the option's own state
   (a listbox option carries `aria-selected`, not `aria-checked`). */
.ate-item--checked {
  font-weight: var(--weight-medium);
}

.ate-item--checked .ate-item-check {
  opacity: 1;
  color: var(--selected-ink);
}

/* Set as a colour: the `v-icon` redeclares `--selected-ink` from its own theme
   class, so the dark ground's lifted olive cannot arrive through the variable. */
.ate-menu.force-dark .ate-item--checked .ate-item-check {
  color: rgb(var(--v-theme-dark-surface-primary));
}

.ate-item-meta {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
}

.ate-item--disabled {
  pointer-events: none;
}

.ate-item-lock {
  color: rgba(var(--v-theme-on-surface), 0.5);
}

/* The create row is an action, not a chosen value, so it takes no olive
   (olive selects). It is told apart by the mdi-account-plus icon, the pinned
   position below the hairline, the trailing ellipsis and weight 500, and its
   words stay ink, which keeps them legible on the hover wash. */
.ate-item--create {
  font-weight: var(--weight-medium);
}

/* `on-surface` flips with the theme but `dark-surface` does not, so without
   this override the lock renders warm near-black on the dark panel in the
   light theme (about 1.05:1, effectively invisible). */
.ate-menu.force-dark .ate-item-lock {
  color: rgba(var(--v-theme-on-dark-surface), 0.7);
}

/* The clock on the set last added to, and the key that adds to it. */
.ate-item-last {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
}

.ate-item-key {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.32);
  border-radius: var(--radius-sm);
  padding: var(--kbd-pad-tight);
  font-size: var(--text-2xs);
  line-height: var(--kbd-leading);
  color: rgba(var(--v-theme-on-surface), 0.9);
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.ate-empty {
  padding: var(--space-2) var(--space-4);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

/* Pinned create row: separated from the scrolling list by a hairline so it
   reads as an action, not another list entry. */
/* The current person's block (#2124): their sets on the sidebar's raised
   group surface, pinned above "Other sets" and never filtered away. */
.ate-pin {
  margin: 0 var(--space-2) var(--space-2);
  padding: var(--space-1) 0;
  background: var(--group-surface);
  border: 1px solid var(--group-border);
  border-radius: var(--radius-md);
}

.ate-menu.force-dark .ate-pin {
  background: rgba(var(--v-theme-on-dark-surface), 0.045);
  border-color: rgba(var(--v-theme-on-dark-surface), 0.1);
}

.ate-pin-head {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: var(--control-h-bar);
  padding: 0 var(--space-3);
  font-size: var(--text-sm);
  font-weight: var(--weight-semibold);
}

.ate-pin-avatar {
  width: var(--entity-thumb);
  height: var(--entity-thumb);
  flex: none;
  border-radius: var(--radius-sm);
  object-fit: cover;
}

/* The flyout has a fixed width, so a second line carries the small print and
   the name keeps the width. */
.ate-pin-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  line-height: var(--leading-tight);
}

.ate-pin-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ate-pin-sub {
  font-size: var(--text-xs);
  font-weight: 400;
  opacity: var(--opacity-text-secondary);
}

.ate-section-label {
  padding: var(--space-2) var(--space-4) var(--space-1);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  letter-spacing: 0.06em;
  text-transform: uppercase;
}

.ate-create-pinned {
  flex: 0 0 auto;
  margin-top: var(--space-1);
  padding-top: var(--space-1);
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.14);
}

.ate-menu.force-dark .ate-create-pinned {
  border-top-color: rgba(var(--v-theme-on-dark-surface), 0.14);
}

.ate-status {
  flex: 0 0 auto;
  margin-top: var(--space-2);
  padding: var(--space-2) var(--space-4);
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.ate-shortcut-status {
  position: absolute;
  top: calc(100% + 8px);
  left: 0;
  max-width: 220px;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  box-shadow: var(--elevation-3);
  font-size: var(--text-xs);
  line-height: 1.2;
  /* Above the menu it belongs to: the same rung, and after the menu in the
     template, so it wins on DOM order (visual-language.md §14). Keep it there. */
  z-index: var(--z-dropdown);
  pointer-events: none;
}

.ate--force-dark .ate-shortcut-status {
  background: rgba(var(--v-theme-dark-surface), 0.92);
  color: rgba(var(--v-theme-on-dark-surface), 1);
}

/* ── Flyout (right-placement) mode ──────────────────────────── */
.ate--flyout {
  width: 100%;
  display: flex;
}

/* Fixed, so a host menu that scrolls on a short window does not clip it.
   sizeMenu() places it beside its row, on the right or under `.ate--flip` on
   the left. */
.ate--flyout .ate-menu,
.ate-menu.flyout {
  position: fixed;
  transform: translateX(-4px);
  /* The submenu rung `styles/context-menu.css` gives a menu's own submenus.
     The flyout is never teleported: it lives inside the host menu's stacking
     context, so it only has to clear that menu's rows. A rung higher would also
     put it over the tips its own rows open, which the grid context menu renders
     inside itself (`data-tooltip-layer`). */
  z-index: var(--z-dropdown);
}

/* A flyout flipped leftward slides in from the other side. */
.ate--flip.ate--flyout .ate-menu,
.ate--flip .ate-menu.flyout {
  transform: translateX(4px);
}

.ate--flip.ate--flyout.open .ate-menu,
.ate--flip.ate--flyout .ate-menu.open,
.ate--flip .ate-menu.flyout.open {
  transform: translateX(0);
}

.ate--flyout.open .ate-menu,
.ate--flyout .ate-menu.open,
.ate-menu.flyout.open {
  transform: translateX(0);
}
</style>
