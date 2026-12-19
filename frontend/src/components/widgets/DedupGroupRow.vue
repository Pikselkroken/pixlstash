<template>
  <div
    class="grow"
    :class="{ 'grow--focus': focused, 'grow--selected': selected }"
    role="group"
    :aria-label="`Group ${index + 1}, ${composition}`"
    :aria-current="focused ? 'true' : undefined"
    :aria-selected="selected ? 'true' : undefined"
    :data-testid="`dedup-group-${group.signature}`"
    @mousedown="onRowMouseDown"
    @click="emit('focus', $event)"
    @dblclick="onDblClick"
  >
    <div class="ginfo">
      <div class="gn">
        <v-icon v-if="focused" class="gcaret" size="18">mdi-menu-right</v-icon>
        <b>Group {{ index + 1 }}</b>
        <span class="gn-sep" aria-hidden="true">|</span>
        <!-- The COMPOSITION, not a picture count: `Stack of 5 + 1 picture`.
             The size never leaves the header, because the verdict button is
             allowed to shed it under width pressure and this is then the only
             place the group's true depth is stated. -->
        <span>{{ composition }}</span>
      </div>
      <DedupConfidencePill :group="group" />
      <!-- The evidence stays on every row; the focused row is already marked
           four ways (bar, caret, wash, filled button) and the kbd chips on the
           verdict buttons say where the keyboard acts (owner call,
           2026-07-29: the explicit label was noise). -->
      <DedupWhyPills :why="group.why" :limit="whyLimit" />
    </div>

    <!-- Two lanes on the open queue: the framed one is the stack, and a
         left-out unit MOVES to the one beside it instead of fading in place,
         so in or out is where a picture is rather than a mark on it. The
         second lane exists only when it has something in it, except on the
         focused row, where a placeholder says where X sends a picture. A
         decided row is history, not a choice, and keeps the single strip. -->
    <div :class="verdict ? 'glanes glanes--plain' : 'glanes'">
      <div
        v-for="lane in lanes"
        :key="lane.key"
        :class="['glane', `glane--${lane.key}`]"
        :role="lane.label ? 'group' : undefined"
        :aria-label="lane.ariaLabel || undefined"
        :data-testid="lane.label ? `dedup-lane-${lane.key}` : undefined"
      >
        <div v-if="lane.label" class="glh section-label" aria-hidden="true">
          <v-icon size="12">{{ lane.icon }}</v-icon><span class="glh-text">{{
            lane.label
          }}</span>
        </div>
        <div
          v-if="lane.ghost"
          class="gghost"
          :style="{ height: `${thumbHeight}px` }"
        >
          <span>Press <kbd>X</kbd> to move a picture here</span>
        </div>
        <!-- Thumbnails at grid scale, carrying no metadata: only the cover
             label and the index, and the index only while the row is focused
             because that is the only row `1`-`9` can address. The index is
             the unit's own and survives a move between lanes, so the digit
             keys never re-map under the user's fingers.

             ONE TILE PER UNIT, not per picture. A deck occupies one slot
             however many of its members the group named, because a stack
             verdict moves the whole stack.

             The strip itself is `DedupPictureStrip`, shared with the Mixed
             stacks row, so the two rows cannot drift apart. -->
        <DedupPictureStrip
          v-else
          :tiles="lane.tiles"
          :thumb-height="thumbHeight"
          :focused="focused"
          :load-thumbnails="loadThumbnails"
          :cursor-index="lane.cursorIndex"
          @pick="onPick($event.unit)"
          @toggle="onToggle($event.unit)"
        >
          <template #behind="{ tile }">
            <StackEdgeTicks
              v-if="tile.unit.kind === 'deck'"
              :count="tile.unit.depth"
            />
          </template>
          <template #top-right="{ tile }">
            <!-- The badge is the EXPANSION trigger (D4). -->
            <StackBadge
              v-if="tile.unit.kind === 'deck'"
              :count="tile.unit.depth"
              :tabindex="focused ? 0 : -1"
              :expanded="isExpanded(tile.unit)"
              :flagged="isFlagged(tile.unit)"
              :dense="denseBadges"
              :action-title="expandTitle(tile.unit)"
              @activate="onExpand(tile.unit)"
            />
            <!-- Hover-only, DISPLAY-ONLY (pointer-events stays off, see the
                 strip's CSS). aria-hidden, because the same facts live in
                 Compare's meta grid. -->
            <span
              v-if="loadThumbnails && tile.unit.face"
              class="gstars"
              aria-hidden="true"
            >
              <StarRatingOverlay
                :score="Number(tile.unit.face.score) || 0"
                :icon-size="14"
                :compact="true"
              />
            </span>
          </template>
          <template #bottom-right="{ tile }">
            <!-- The move, as a labelled button shown on hover and on the
                 member cursor; right-click stays a synonym. The X chip is
                 drawn only on the cursor tile, because that is the unit X
                 acts on. -->
            <AppButton
              v-if="tile.move"
              class="gmove"
              size="sm"
              variant="secondary"
              on-dark
              :icon-left="tile.move === 'out' ? 'arrow-right' : 'arrow-left'"
              :key-hint="focused && tile.cursor ? 'x' : ''"
              :tabindex="focused ? 0 : -1"
              :aria-label="tile.moveLabel"
              data-testid="dedup-move"
              @click.stop="onToggle(tile.unit)"
            >
              {{ tile.move === "out" ? "Leave out" : "Put back" }}
            </AppButton>
          </template>
        </DedupPictureStrip>
      </div>
    </div>

    <div v-if="verdict" class="gact">
      <!-- A decided row states its verdict and offers the one way back.
           Clearing never touches pictures: a reopened "stacked" group stays
           stacked until unstacked from the Stacks view. -->
      <Tooltip :text="decidedTitle">
        <template #activator="{ props: tipProps }">
          <span class="gverdict" v-bind="tipProps">
            <v-icon size="16">{{
              verdict === "stacked" ? "mdi-layers" : "mdi-call-split"
            }}</v-icon>
            {{ verdict === "stacked" ? "Stacked" : "Kept separate" }}
          </span>
        </template>
      </Tooltip>
      <!-- When the decision was made, in the user's own date format. Older
           rows (or an older backend) serve no decided_at: no cell, no dash. -->
      <span v-if="decidedStamp" class="gdecided-at">{{ decidedStamp }}</span>
      <AppButton
        variant="outline"
        icon-left="restore"
        data-testid="dedup-clear-decision"
        :disabled="busy || readOnly"
        :tooltip="
          bulk
            ? `Clear the decision on every one of the ${selectionCount} selected groups: they return to the review queue. Stacked pictures stay stacked until you unstack them.`
            : 'Clear this decision: the group returns to the review queue. Stacked pictures stay stacked until you unstack them.'
        "
        @click.stop="emit('clear-decision')"
      >
        {{ bulk ? `Clear ${selectionCount} decisions` : "Clear decision" }}
      </AppButton>
    </div>
    <div v-else class="gact gact--choose">
      <!-- The two verdict buttons carry what the verdict COSTS, because neither
           one asks for a confirmation: stacking never deletes a file, and
           keeping separate is remembered for good. A user meeting the queue for
           the first time should not have to run one to find that out. -->
      <!-- Amendment #3: S became a SYNONYM of Enter for Stack (the owner's
           S-for-Stack slip is now self-healing), and K took Keep separate.
           The chips stay one key per button - the primary key shown, the
           synonym taught in copy - while aria-keyshortcuts carries the full
           machine-readable set (the chips are aria-hidden, so this is the
           only channel that announces the keys at all). -->
      <AppButton
        :variant="focused ? 'primary' : 'outline'"
        icon-left="layers-plus"
        data-testid="dedup-stack"
        :tabindex="focused ? 0 : -1"
        :disabled="busy || readOnly || noLegalStack"
        aria-keyshortcuts="Enter S"
        :aria-label="
          bulk ? `Stack ${selectionCount} groups` : verdictLabel.full
        "
        :key-hint="showsVerdictKeys ? 'enter' : ''"
        :tooltip="
          noLegalStack
            ? lockedStackReason
            : bulk
              ? `Stack every one of the ${selectionCount} selected groups behind its own cover. Every file stays on disk, and one Ctrl+Z reverses them all.`
              : 'Group these behind one cover. Every file stays on disk, and Ctrl+Z reverses it.'
        "
        @click.stop="emit('stack')"
      >
        <!-- The button NAMES ITS OUTCOME (`Stack 3` / `Add 1 to stack of 4` /
             `Merge 2 stacks`), because expansion is opt-in: a user working at
             speed with Enter never opens one, so this is the last text before
             committing. Under width pressure it sheds the size and then the
             destination, in CSS both ways: the fold is a container query, not
             a measurement, exactly as the toolbar's overflow works. The
             degrading classes are applied ONLY when there is something to shed,
             so a label with one form is never hidden with nothing to replace
             it. -->
        <span v-if="bulk">Stack {{ selectionCount }} groups</span>
        <template v-else>
          <span :class="verdictLabel.degrades ? 'gsl gsl--full' : null">{{
            verdictLabel.full
          }}</span>
          <template v-if="verdictLabel.degrades">
            <span class="gsl gsl--mid">{{ verdictLabel.mid }}</span>
            <span class="gsl gsl--short">{{ verdictLabel.short }}</span>
          </template>
        </template>
      </AppButton>
      <AppButton
        variant="outline"
        icon-left="call-split"
        data-testid="dedup-keep-separate"
        :tabindex="focused ? 0 : -1"
        :disabled="busy || readOnly"
        aria-keyshortcuts="K"
        :aria-label="bulk ? `Keep ${selectionCount} separate` : 'Keep separate'"
        :key-hint="showsVerdictKeys ? 'k' : ''"
        :tooltip="
          bulk
            ? `Leave all ${selectionCount} selected groups as separate pictures. They stay in your library and stop being suggested.`
            : 'Leave these as separate pictures. They stay in your library and stop being suggested.'
        "
        @click.stop="emit('keep-separate')"
      >
        {{ bulk ? `Keep ${selectionCount} separate` : "Keep separate" }}
      </AppButton>
      <AppButton
        variant="ghost"
        icon-left="compare-horizontal"
        data-testid="dedup-compare"
        :key-hint="focused ? 'c' : ''"
        :tabindex="focused ? 0 : -1"
        :aria-label="`Compare all ${units.length}`"
        :tooltip="`Open all ${units.length} side by side to compare them.`"
        @click.stop="emit('compare')"
      >
        Compare all {{ units.length }}
      </AppButton>
    </div>

    <!-- ── The expansion: what is inside a deck (D4) ──────────────────────
         A full-width band BELOW the row's three columns, never inline in
         `.gstrip`: that strip is already an `overflow-x` scroller, and
         nesting a second horizontal scroller on the same axis is ambiguous
         on a trackpad and on touch. Exploding a deck into the strip would
         also destroy the unit reading the row exists to create.

         The queue owns the "at most one open, on the focused row" rule,
         because its scroll spacers are sized from a single uniform row
         pitch and a variable-height row breaks that arithmetic.

         READ-ONLY here, deliberately: `StackExpansionStrip` can emit
         `unstack` and `set-cover`, and both would rewrite the user's
         library from inside a panel they opened in order to LOOK.
         Promotion lives in Compare, where the consequence sentence has
         room to be read. -->
    <div
      v-if="expandedUnit"
      class="gexp"
      data-testid="dedup-row-expansion"
      @click.stop
    >
      <!-- ── The way from a flagged deck to its Mixed stacks row (D5) ────
           The badge is already spoken for: pressing it is the disclosure,
           and a second corner control would double-mark a corner that has
           no room for one. So the shortcut lives HERE, in the band that
           press opens, where there is width for a sentence saying what the
           flag means.

           It also costs the COLLAPSED row no height, which matters: the
           queue sizes both scroll spacers from one uniform row pitch, so a
           line that appeared on some rows and not others would put a
           per-row variable into that arithmetic. The band is already
           excluded from that sample.

           Read-only, like the rest of the band: it changes the PAGE, not
           the library. -->
      <div v-if="expansionFlagged" class="gexp-flag">
        <v-icon size="14">mdi-alert-outline</v-icon>
        <span>These pictures don't all match at the current threshold.</span>
        <AppButton
          variant="ghost"
          size="sm"
          icon-left="format-list-bulleted"
          :tabindex="focused ? 0 : -1"
          tooltip="Open this stack's row on the Mixed stacks page. Your place in the queue is kept."
          @click.stop="emit('show-mixed', expandedUnit.stackId)"
          >Review this stack</AppButton
        >
      </div>
      <div v-if="expansionLoading" class="gexp-state" role="status">
        <v-icon size="16" class="mdi-spin">mdi-loading</v-icon>
        Reading the pictures in this stack
      </div>
      <!-- The verdict is still live while the read fails: the band is
           disclosure, and a failure to disclose must not read as a failure
           to decide. -->
      <div
        v-else-if="expansionFailed"
        class="gexp-state gexp-state--error"
        role="alert"
      >
        <v-icon size="16">mdi-alert-outline</v-icon>
        <span
          >Could not read the pictures in this stack. The verdict buttons still
          work.</span
        >
        <AppButton
          variant="ghost"
          size="sm"
          :tabindex="focused ? 0 : -1"
          @click.stop="emit('retry-expansion')"
          >Try again</AppButton
        >
      </div>
      <!-- ── The way from a flagged deck to its Mixed stacks row (D5) ────
           The badge is already spoken for: pressing it is the disclosure,
           and a second corner control would double-mark a corner that has
           no room for one. So the shortcut lives HERE, in the band the
           press opens, where there is width for a sentence saying what the
           flag means. It also costs the row no height in its collapsed
           state, which matters: the queue sizes both scroll spacers from
           one uniform row pitch, so a line that appeared on some rows and
           not others would put a per-row variable into that arithmetic.

           Read-only, like the rest of the band: it changes the PAGE, not
           the library. -->
      <!-- The row's own height-driven recipe, not the strip's 128x96
           default: the queue runs a 112-406px size slider, and a band that
           ignored it would contradict the tiles directly above it. Height
           only: the width follows the decoded image, because stored
           dimensions ignore EXIF rotation. -->
      <StackExpansionStrip
        v-else
        :count="expandedUnit.depth"
        :members="expansionMembers"
        :cover-id="expansionCoverId"
        :reason="expansionReason"
        :thumb-height="thumbHeight"
        read-only
        :show-unstack="false"
      />
    </div>
  </div>
</template>

<script setup>
// One group in the triage queue.
//
// Exactly one row in the queue is focused, and it says so four ways at once:
// an accent left bar, a caret, a tinted background and a filled Stack button.
// That redundancy is the point. `Up`/`Down` then `Enter`/`S` can never be
// ambiguous about which group they hit, and a user who looks away mid-run can
// find the cursor again without reading anything. (The former "Keyboard acts
// here" label was dropped as noise - owner call, 2026-07-29; the kbd chips on
// the verdict buttons carry that message.)
//
// The row owns no data of its own: covers, exclusions and verdicts all belong
// to the queue, which owns the auto-advance. This component only reports what
// was clicked.
//
// Every control here is a roving tab stop. A screenful of twenty groups holds
// well over a hundred buttons, and a Tab key that walks all of them is a Tab
// key nobody presses twice; only the focused row is reachable that way, which
// is also the only row the keyboard model acts on.
//
// `aria-current` on the row is the only part of the focused treatment that is
// not purely visual. Without it the five CSS signals say nothing at all to a
// screen reader, and "which group does Enter hit" becomes exactly the ambiguity
// the treatment exists to remove.

import { computed } from "vue";
import AppButton from "./AppButton.vue";
import DedupConfidencePill from "./DedupConfidencePill.vue";
import DedupPictureStrip from "./DedupPictureStrip.vue";
import DedupWhyPills from "./DedupWhyPills.vue";
import { pictureThumbnailUrl } from "../../api/pictures";
import {
  candidateSmartScore,
  groupUnits,
  isUnitExcluded,
  includedUnits,
  unitForPictureId,
  unitCompositionLabel,
  stackVerdictLabel,
  DENSE_STACK_BADGE_BELOW_PX,
} from "../../utils/dedup";
import { buildLockReason } from "../../stores/useLockedSetsStore";
import { formatUserDate } from "../../utils/utils";
import StarRatingOverlay from "./StarRatingOverlay.vue";
import StackBadge from "./StackBadge.vue";
import StackEdgeTicks from "./StackEdgeTicks.vue";
import StackExpansionStrip from "./StackExpansionStrip.vue";
import Tooltip from "./Tooltip.vue";
import {
  DEFAULT_THUMBNAIL_SIZE_LEVEL,
  stripHeightForSizeLevel,
} from "../../utils/thumbnailSizes";
import { MIN_STACK_MEMBERS } from "../../stores/useDedupStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";

/**
 * Below this height the info column, not the strip, sets the row height, and
 * the second why-pill is what keeps it tall. Dropping to one pill is safe
 * BECAUSE `orderEvidence` puts counter-evidence first: the pill that survives
 * the limit is always the one that argues against stacking.
 */
const ONE_PILL_BELOW_PX = 96;

const props = defineProps({
  group: { type: Object, required: true },
  index: { type: Number, default: 0 },
  focused: { type: Boolean, default: false },
  // Part of a Ctrl/Shift-click multi-selection. While the selection holds two
  // or more groups, the verdict buttons rename themselves to say they act on
  // ALL of them - a bulk action must never look like a single one.
  selected: { type: Boolean, default: false },
  selectionCount: { type: Number, default: 0 },
  // True when Enter/S would genuinely take the whole selection (the focused
  // row is inside it). Every selected row then wears the Enter/S chips;
  // Compare's C stays on the focused row alone, since it opens one group.
  bulkKeys: { type: Boolean, default: false },
  // "stacked" | "keep_separate" on the decided page; empty on the open queue.
  // A decided row swaps its verdict buttons for the verdict and a Clear.
  verdict: { type: String, default: "" },
  decidedAt: { type: String, default: "" },
  // Decided is a history surface: show every candidate from the group rather
  // than replacing the pictures the user decided on with one current deck.
  collapseStacks: { type: Boolean, default: true },
  coverId: { type: [Number, String], default: null },
  // Any picture of the unit the member cursor is on: the one `X` moves. Drawn
  // only on the focused row, the only row the keys reach.
  cursorId: { type: [Number, String], default: null },
  excludedIds: { type: Array, default: () => [] },
  // False for a row outside the read-ahead window: the thumbnails are the
  // expensive half of a row, so an off-screen group holds a placeholder box of
  // the same size rather than a decoded image.
  loadThumbnails: { type: Boolean, default: true },
  // How tall the candidate strip draws its pictures, from the queue's size
  // control. The row is laid out from this one number: the box, the placeholder
  // estimate and the panorama ceiling all follow it.
  // `defineProps` is hoisted, so the default is computed from the imported
  // ladder rather than from a local constant.
  thumbHeight: {
    type: Number,
    default: stripHeightForSizeLevel(DEFAULT_THUMBNAIL_SIZE_LEVEL),
  },
  busy: { type: Boolean, default: false },
  readOnly: { type: Boolean, default: false },
  // Picture ids to flash the lock chip on: the sighted counterpart to the
  // announcement when a Stack was refused. The queue sets it and clears it.
  flashIds: { type: Array, default: () => [] },
  // ── The expansion band (D4) ────────────────────────────────────────────
  // The stack whose members are showing under this row, or null. The QUEUE
  // owns this state, not the row: at most one expansion exists in the whole
  // queue and it lives on the focused row, because `DuplicateQueue` sizes
  // both scroll spacers from a single uniform row pitch and a second
  // variable-height row breaks that arithmetic.
  expandedStackId: { type: [Number, String], default: null },
  // `[{ id, thumbnail_version }]` in stack order, fetched lazily by the queue.
  expansionMembers: { type: Array, default: () => [] },
  expansionLoading: { type: Boolean, default: false },
  expansionFailed: { type: Boolean, default: false },
  // ── The mixed-stack flag (D5) ──────────────────────────────────────────
  // Stack ids (as strings) whose members do not all match at the current
  // threshold, the STRONG case only. Read straight through to the deck's
  // badge, which turns its icon slot into the mark. It is a standing fact
  // about the stack and NEVER gates a verdict: a mixed stack is one a user may
  // legitimately want to add to, and a warning that blocked would be the third
  // control this feature offered that it could not honour.
  flaggedStackIds: { type: Object, default: () => new Set() },
});

const emit = defineEmits([
  "focus",
  "stack",
  "keep-separate",
  "compare",
  "set-cover",
  "set-cursor",
  "toggle-excluded",
  "clear-decision",
  "toggle-expansion",
  "retry-expansion",
  "show-mixed",
]);

const userPrefsStore = useUserPrefsStore();

/**
 * When the decision was made, in the user's own date format - the same
 * `formatUserDate(iso, dateFormat)` pattern every other timestamp in the app
 * renders through (scrapheap deadlines, picture metadata). `decided_at`
 * arrives as a naive-UTC ISO string per house convention; the util
 * normalises it. Empty when the backend served none.
 */
const decidedStamp = computed(() =>
  props.decidedAt
    ? formatUserDate(props.decidedAt, userPrefsStore.dateFormat)
    : "",
);

/** The verdict label's tooltip, carrying the timestamp when one is known. */
const decidedTitle = computed(() => {
  const what =
    props.verdict === "stacked"
      ? "This group was stacked."
      : "This group was kept separate.";
  return decidedStamp.value ? `${what} Decided ${decidedStamp.value}.` : what;
});

/**
 * The row's UNITS: the things a stack verdict can move independently.
 *
 * Every loop, count, index and label below is over these rather than over
 * `group.candidates`, which is what makes the thing on screen the thing the
 * backend moves.
 */
const units = computed(() =>
  groupUnits(props.group, { collapseStacks: props.collapseStacks }),
);

/** The group's composition, for the header and the row's accessible name. */
const composition = computed(() => unitCompositionLabel(units.value));

/** The units a locked picture set keeps out of the stack. */
const lockedUnits = computed(() =>
  units.value.filter((unit) => !unit.stackable),
);

/** The units the Stack button would collect. */
const includedUnitList = computed(() =>
  includedUnits(units.value, props.excludedIds),
);

/** What the Stack button is about to do, at three widths. */
const verdictLabel = computed(() => stackVerdictLabel(includedUnitList.value));

/**
 * Whether a locked set keeps this unit out.
 *
 * Unit-level, because a locked set freezes a whole stack: one frozen member
 * blocks its entire deck, including siblings the group never named.
 *
 * @param {Object} unit
 * @returns {boolean}
 */
function isLockedOut(unit) {
  return !unit.stackable;
}

/**
 * True when no legal stack exists at all: a locked set leaves fewer than two
 * units that may be stacked together. The row still offers Keep separate,
 * which is a real decision about a real duplicate pair and the only one left.
 */
const noLegalStack = computed(
  () =>
    lockedUnits.value.length > 0 &&
    includedUnitList.value.length < MIN_STACK_MEMBERS,
);

/** Why Stack is unavailable, naming the sets so the fix is discoverable. */
const lockedStackReason = computed(() => {
  const names = [
    ...new Set(
      lockedUnits.value
        .flatMap((unit) => unit.blockedBySets.map((entry) => entry.name))
        .filter(Boolean),
    ),
  ];
  const reason = buildLockReason(names);
  return reason
    ? `A stack needs at least two pictures that are not frozen. ${reason} Keep separate still works.`
    : "A stack needs at least two pictures that are not frozen by a locked set. Keep separate still works.";
});

/** Whether a verdict from this row would act on the whole selection. */
const bulk = computed(() => props.selected && props.selectionCount > 1);

/** Enter/S chips: the focused row always; every selected row while the bulk
 * gesture is live, because the keys genuinely act on all of them. */
const showsVerdictKeys = computed(
  () => props.focused || (props.selected && props.bulkKeys),
);

/**
 * Whether one more exclusion would drop this group below the stack floor.
 *
 * The store refuses that exclusion, because the server refuses a one-member
 * stack. The row has to say so before the gesture rather than after it, or the
 * tooltip is promising an action that will not happen.
 */
const atStackFloor = computed(
  () => includedUnitList.value.length <= MIN_STACK_MEMBERS,
);

/**
 * Whether a unit is currently left out of the stack.
 * @param {Object} unit
 * @returns {boolean}
 */
function isOut(unit) {
  return isUnitExcluded(unit, props.excludedIds);
}

/**
 * Whether a unit is the group's cover.
 *
 * A deck answers to its leader as well as to its matched members, because the
 * cover choice resolves to the leader and the leader is frequently not in the
 * group at all.
 *
 * @param {Object} unit
 * @returns {boolean}
 */
function isCover(unit) {
  return unitForPictureId([unit], props.coverId) === unit;
}

/**
 * Whether a refused Stack named a picture of this unit, for the lock flash.
 * @param {Object} unit
 * @returns {boolean}
 */
function isFlashing(unit) {
  return unit.pictureIds.some((id) => props.flashIds.includes(id));
}

/**
 * The thumbnail URL for one unit's face.
 *
 * A deck's face is its stack's LEADER, which the payload names and versions
 * separately precisely because it is usually not one of the group's candidates.
 *
 * @param {Object} unit
 * @returns {string}
 */
function thumbUrl(unit) {
  return pictureThumbnailUrl(unit.coverPictureId, {
    version: unit.thumbnailVersion,
  });
}

/**
 * The strip's tiles: one per unit, in strip order.
 *
 * The strip draws chips and borders from data rather than from a second copy of
 * the row's logic, so the two rows that mount it get the same treatment for the
 * same facts. Each tile keeps a handle on its `unit` so the row's own handlers
 * and the badge slot can address it without a second lookup.
 */
const tiles = computed(() =>
  units.value.map((unit, i) => {
    const locked = isLockedOut(unit);
    const out = isOut(unit) && !locked;
    const cover = isCover(unit) && !out && !locked;
    const smart = smartTextOf(unit);
    const noun = unit.kind === "deck" ? "stack" : "picture";
    return {
      key: unit.key,
      unit,
      number: i + 1,
      // Which lane the unit sits in. A locked unit cannot be stacked, so it
      // stays separate too, still dimmed and chipped as the server's choice.
      lane: out || locked ? "out" : "in",
      cursor: unit === cursorUnit.value,
      move: moveOf(unit, out, locked),
      moveLabel: out
        ? `Put ${noun} ${i + 1} back in the stack`
        : `Leave ${noun} ${i + 1} out of the stack`,
      src: thumbUrl(unit),
      // A deck whose leader is not a group candidate has no dimensions to
      // estimate a placeholder from, and falls through to the strip's 4:3 box.
      box: unit.face
        ? { width: unit.face.width, height: unit.face.height }
        : null,
      ariaLabel: thumbLabel(unit, i),
      title: thumbTitle(unit, i),
      pressed: isCover(unit),
      cover,
      // Left-out pictures keep full brightness: the lane already says out,
      // and a fade would make the one picture to check the hardest to see.
      locked,
      lockFlash: isFlashing(unit),
      cornerLabel: cover ? "Cover" : "",
      // The smart score is drawn from the unit's FACE, so a deck shows it only
      // when its leader is one of the group's candidates: the alternative is
      // labelling the leader's picture with a matched member's number, which is
      // exactly the mismatch the deck exists to remove.
      chip: smart ? { icon: "mdi-brain", text: smart } : null,
    };
  }),
);

/** The unit the member cursor is on, or null. */
const cursorUnit = computed(() =>
  props.cursorId === null || props.cursorId === undefined
    ? null
    : (unitForPictureId(units.value, props.cursorId) ?? null),
);

/**
 * Which way a tile's move button goes: "out", "in", or "" for none. None on a
 * decided row, in a read-only session, on a locked unit (the server's choice,
 * not the user's), and on an included unit at the stack floor, where leaving
 * it out is refused.
 * @param {Object} unit
 * @param {boolean} out
 * @param {boolean} locked
 * @returns {string}
 */
function moveOf(unit, out, locked) {
  if (props.verdict || props.readOnly || locked) return "";
  if (out) return "in";
  return atStackFloor.value ? "" : "out";
}

/**
 * How many PICTURES a list of tiles stands for: a deck counts its whole
 * stack, so a deck of 3 and two loose pictures read 5, the number that will
 * actually exist.
 * @param {Array<Object>} list
 * @returns {number}
 */
function pictureTotal(list) {
  return list.reduce(
    (n, tile) => n + (tile.unit.kind === "deck" ? tile.unit.depth || 1 : 1),
    0,
  );
}

/**
 * The strip's lanes. A decided row has one unlabelled lane; an open row has
 * "Into one stack" and, when it holds something or the row is focused,
 * "Stays separate".
 */
const lanes = computed(() => {
  const cursorIn = (list) =>
    props.focused && !props.verdict
      ? list.findIndex((tile) => tile.cursor)
      : -1;
  if (props.verdict) {
    return [{ key: "all", tiles: tiles.value, cursorIndex: -1 }];
  }
  const inTiles = tiles.value.filter((tile) => tile.lane === "in");
  const outTiles = tiles.value.filter((tile) => tile.lane === "out");
  const inCount = pictureTotal(inTiles);
  const outCount = pictureTotal(outTiles);
  const result = [
    {
      key: "in",
      icon: "mdi-layers-outline",
      label: `Into one stack · ${inCount} ${inCount === 1 ? "picture" : "pictures"}`,
      ariaLabel: `Into one stack, ${inCount} ${inCount === 1 ? "picture" : "pictures"}`,
      tiles: inTiles,
      cursorIndex: cursorIn(inTiles),
    },
  ];
  if (outTiles.length) {
    result.push({
      key: "out",
      icon: "mdi-call-split",
      label: `Stays separate · ${outCount}`,
      ariaLabel: `Stays separate, ${outCount} ${outCount === 1 ? "picture" : "pictures"}`,
      tiles: outTiles,
      cursorIndex: cursorIn(outTiles),
    });
  } else if (props.focused && !props.readOnly && !atStackFloor.value) {
    result.push({
      key: "out",
      icon: "mdi-call-split",
      label: "Stays separate",
      ariaLabel: "",
      ghost: true,
      tiles: [],
      cursorIndex: -1,
    });
  }
  return result;
});

/** How many why-pills the info column has room for at this size. */
const whyLimit = computed(() =>
  props.thumbHeight < ONE_PILL_BELOW_PX ? 1 : 2,
);

/**
 * Whether the deck badges run their dense rule at this thumbnail size.
 *
 * Row-level, not per-badge: the strip's height is one number for the whole
 * row, so a badge that inverted on one tile and not the next would be reading
 * the size differently from its neighbour.
 */
const denseBadges = computed(
  () => props.thumbHeight < DENSE_STACK_BADGE_BELOW_PX,
);

/**
 * Whether this deck's stack does not hang together at the current threshold.
 *
 * A loose picture is never flagged: it belongs to no stack, so there is
 * nothing about it that could be mixed.
 *
 * @param {Object} unit
 * @returns {boolean}
 */
function isFlagged(unit) {
  if (unit.kind !== "deck" || unit.stackId === null) return false;
  return props.flaggedStackIds?.has?.(String(unit.stackId)) === true;
}

/**
 * The locked sets freezing a unit, by name.
 * @param {Object} unit
 * @returns {Array<string>}
 */
function lockNamesOf(unit) {
  return [
    ...new Set(unit.blockedBySets.map((entry) => entry.name).filter(Boolean)),
  ];
}

/**
 * What a tile is called.
 *
 * The image itself is decorative here (the row deliberately carries no
 * metadata), so without this every tile reaches a screen reader as the same
 * unlabelled control repeated N times.
 *
 * **A deck's name states the stack's true size**, and how many of it the group
 * actually matched when those differ. On a real library one stack-touching
 * group in three names only ONE member of a stack, so the tile shows a picture
 * that stands for four; that sentence is the whole disclosure until the count
 * badge is pressed, and there is no visual substitute for it; the corner has
 * no budget for a second numeral (the spec's dropped "1 of 4 matched" marker).
 *
 * @param {Object} unit
 * @param {number} i - the unit's zero-based position, which is what `1`-`9`
 *   addresses.
 * @returns {string}
 */
function thumbLabel(unit, i) {
  const position = `${i + 1} of ${units.value.length}`;
  const parts =
    unit.kind === "deck"
      ? [
          `Item ${position}`,
          unit.matchedCount < unit.depth
            ? `a stack of ${unit.depth} pictures, ${unit.matchedCount} of them matched`
            : `a stack of ${unit.depth} pictures`,
        ]
      : [`Picture ${position}`];
  if (isLockedOut(unit)) {
    // Named, not just "locked": the set is the thing the user has to unlock,
    // and a screen reader gets no tooltip to fall back on.
    const names = lockNamesOf(unit);
    parts.push(
      names.length
        ? `frozen by the locked set ${names.join(", ")}, cannot be stacked`
        : "frozen by a locked set, cannot be stacked",
    );
  } else if (isOut(unit)) parts.push("stays separate");
  else if (isCover(unit)) parts.push("cover");
  return parts.join(", ");
}

/**
 * The tooltip for a tile, naming the key as well as the mouse gesture.
 *
 * Only the focused row answers to `1`-`9` and `X`, so only the focused row
 * claims they work.
 *
 * @param {Object} unit
 * @param {number} i
 * @returns {string}
 */
function thumbTitle(unit, i) {
  if (props.verdict) {
    return props.focused
      ? "Double-click, or press C, to compare this decided group"
      : "Double-click to compare this decided group";
  }
  const noun = unit.kind === "deck" ? "stack" : "picture";
  if (isLockedOut(unit)) {
    // The single-sourced "why is this read-only / how do I unlock" sentence, so
    // the queue never re-words what the grid and the overlay already say.
    const reason = buildLockReason(lockNamesOf(unit));
    return reason
      ? `${reason} It stays out of the stack.`
      : `This ${noun} is in a locked set, so it stays out of the stack.`;
  }
  if (isOut(unit)) {
    return props.focused
      ? `This ${noun} stays separate. Click Put back, or press ${i + 1} then X, to move it into the stack.`
      : `This ${noun} stays separate. Click Put back to move it into the stack.`;
  }
  const cover =
    unit.kind === "deck"
      ? "to keep this stack's cover"
      : "to make this the cover";
  // At the floor the exclusion gesture is refused, so it must not be offered.
  if (atStackFloor.value) {
    const floor =
      "A stack needs at least two items in this row, so this one cannot be left out.";
    return props.focused
      ? `Click, or press ${i + 1}, ${cover}. ${floor}`
      : `Click ${cover}. ${floor}`;
  }
  return props.focused
    ? `Pictures in the frame become one stack. Click, or press ${i + 1}, ${cover}. Click Leave out, or press ${i + 1} then X, to move it to Stays separate.`
    : `Pictures in the frame become one stack. Click ${cover}. Click Leave out to move it to Stays separate.`;
}

// ── The expansion band ─────────────────────────────────────────────────────
// Disclosure, not a mode: opening one changes nothing else about the row. The
// verdicts stay live, the other units keep their numbers, their cover and their
// exclusion state, and an `Enter` pressed straight after opening does exactly
// what it would have done anyway.

/** The deck whose members are on screen, or null. */
const expandedUnit = computed(() => {
  if (props.expandedStackId === null || props.expandedStackId === undefined) {
    return null;
  }
  return (
    units.value.find(
      (unit) =>
        unit.kind === "deck" &&
        String(unit.stackId) === String(props.expandedStackId),
    ) ?? null
  );
});

/** What the band's header says about the group's reach into this stack. */
const expansionReason = computed(() => {
  const unit = expandedUnit.value;
  if (!unit) return "";
  return unit.matchedCount === 1
    ? "1 of them is in this group"
    : `${unit.matchedCount} of them are in this group`;
});

/**
 * Which member the strip flags as the cover: the group's own cover when it is
 * one of these pictures, the stack's leader otherwise. A promotion made in
 * Compare therefore still reads as the cover here.
 */
const expansionCoverId = computed(() => {
  const unit = expandedUnit.value;
  if (!unit) return null;
  if (props.coverId != null) {
    const ids = props.expansionMembers.map((member) => member.id);
    if (ids.includes(props.coverId)) return props.coverId;
  }
  return unit.coverPictureId;
});

/** Whether the open band belongs to a stack that does not hang together. */
const expansionFlagged = computed(
  () => expandedUnit.value !== null && isFlagged(expandedUnit.value),
);

/**
 * Whether this unit's members are the ones on screen.
 * @param {Object} unit
 * @returns {boolean}
 */
function isExpanded(unit) {
  return expandedUnit.value === unit;
}

/**
 * What the count badge promises, and where it puts it.
 *
 * Only the focused row answers to `E`, so only the focused row claims it works.
 *
 * @param {Object} unit
 * @returns {string}
 */
function expandTitle(unit) {
  if (isExpanded(unit)) {
    return props.focused
      ? "Hide the pictures in this stack, or press E"
      : "Hide the pictures in this stack";
  }
  const what = `Show the ${unit.depth} pictures in this stack, below the row`;
  return props.focused ? `${what}, or press E` : what;
}

/**
 * The badge opens the deck in place.
 *
 * It focuses the row first, because the expansion may only live on the focused
 * row: pressing a badge on another row moves the cursor there rather than
 * leaving two rows disagreeing about which one the keyboard acts on.
 *
 * @param {Object} unit
 */
function onExpand(unit) {
  emit("focus");
  emit("toggle-expansion", unit.stackId);
}

/**
 * A modified press means "select rows", so the browser's own gesture on the
 * same input - extending a text selection from wherever the caret last was -
 * must not also run. Selection starts on mousedown, before the click handler
 * ever sees the event, so this is the only place it can be refused.
 * @param {MouseEvent} event
 */
function onRowMouseDown(event) {
  if (event.shiftKey || event.ctrlKey || event.metaKey) {
    event.preventDefault();
  }
}

/**
 * A unit's smart score for the hover chip: the metadata panel's own two-decimal
 * precision, empty when the backend served none (NULL), when the computation
 * failed (-1.0), or when the unit is a deck whose leader is not in the group,
 * no chip in any of those cases.
 * @param {Object} unit
 * @returns {string}
 */
function smartTextOf(unit) {
  const value = unit.face ? candidateSmartScore(unit.face) : null;
  return value === null ? "" : value.toFixed(2);
}

/**
 * Clicking a tile focuses the row and makes that unit the cover.
 *
 * On a deck the cover resolves to the stack's LEADER, the picture the tile is
 * already showing: because that is the only picture the server can lead the
 * resulting stack with, and picking a matched member instead would re-curate a
 * stack the user already made.
 *
 * The tile alone: the deck's count badge is the expansion trigger (D4), not a
 * second way to press the tile it sits on.
 *
 * @param {Object} unit
 */
function onPick(unit) {
  emit("focus");
  if (props.verdict) return;
  // A locked unit cannot lead the stack, and X cannot move it, so it takes
  // neither the cover nor the cursor. Focusing the row still happens.
  if (isLockedOut(unit)) return;
  emit("set-cursor", unit.coverPictureId);
  // A left-out unit takes the cursor (so X can put it back), not the cover.
  if (isOut(unit)) return;
  emit("set-cover", unit.coverPictureId);
}

/**
 * Right-clicking a tile focuses the row and toggles the WHOLE unit's exclusion.
 *
 * The store resolves the picture to its unit and takes the deck out entire:
 * per-picture exclusion was a silent no-op, because the backend folds every
 * member of any stack the group touches back in.
 *
 * @param {Object} unit
 */
function onToggle(unit) {
  emit("focus");
  if (props.verdict) return;
  // The cursor follows the moved unit, so a following X undoes this move
  // rather than acting on some other picture. Not onto a locked unit, which
  // the queue refuses out loud and X could never move.
  if (!isLockedOut(unit)) emit("set-cursor", unit.coverPictureId);
  emit("toggle-excluded", unit.coverPictureId);
}

/**
 * Double-click means "open this": the same Compare the `C` key and the
 * Compare button reach, from the row surface or a thumbnail.
 *
 * A double-click also delivers its two single clicks first, and that is fine
 * by construction: on the row surface they focus (idempotent), on a thumbnail
 * they pick the same cover twice, and Compare then opens over that state.
 * Two carve-outs keep the gesture from surprising anyone:
 *
 *   * the action buttons (Stack, Keep separate, Compare, the Clear on a decided row)
 *     keep their own double-click meaning - a fast double press on Stack is
 *     two Stack clicks, already guarded by `busy`, and must not ALSO open a
 *     dialog over the next group;
 *   * a modified double-click belongs to the selection gestures (Ctrl/Shift
 *     click), which double-fire harmlessly and must not open anything.
 *
 * @param {MouseEvent} event
 */
function onDblClick(event) {
  if (event.ctrlKey || event.metaKey || event.shiftKey) return;
  const el = event.target instanceof Element ? event.target : null;
  if (el && el.closest("button") && !el.closest(".gthumb")) return;
  emit("compare");
}
</script>

<style scoped>
.grow {
  position: relative;
  display: grid;
  /* Three columns - info | pictures | verdicts - per the owner's layout call
     (2026-07-29): the row reads left to right as "what this is, what's in it,
     what to do about it". The middle track's minimum is the lanes' floor
     (.glanes), not their content, which is what makes the picture strip
     scroll horizontally INSIDE its cell (one scrollbar per row) instead of
     blowing the row wide. No column ever wraps under another. */
  grid-template-columns: minmax(150px, 190px) minmax(auto, 1fr) auto;
  align-items: center;
  gap: var(--space-3) var(--space-5);
  /* Tight vertically, comfortable horizontally. The row's height is spent on
     the pictures - the one thing in it the user actually has to look at - so
     the vertical padding is the smallest step that still reads as a card
     (owner call, 2026-07-29: the previous --space-4 was padding the strip out
     of the room it needed). */
  padding: var(--space-3) var(--space-4);
  padding-left: var(--space-5);
  /* The row is the query container for its own verdict label, so that label
     degrades on the width it actually has rather than on the viewport's. Same
     mechanism as the toolbar's overflow fold: CSS both ways, no measurement.
     Inline-size only: the row's HEIGHT must stay content-driven, because
     DuplicateQueue samples its scroll pitch from it. */
  container: grow / inline-size;
  border-radius: var(--radius-md);
  border: 1px solid rgb(var(--v-theme-divider));
  background: rgb(var(--v-theme-surface));
  cursor: pointer;
  transition:
    background var(--dur-1) var(--ease-standard),
    border-color var(--dur-1) var(--ease-standard);
}

.grow:hover {
  background: var(--hover-wash);
}

/* The focused row's five simultaneous signals. The left bar is a pseudo-element
   so it cannot shift the row's layout when the focus moves. */
.grow--focus {
  background: var(--active-wash);
  border-color: var(--active-bar);
}

.grow--focus::before {
  content: "";
  position: absolute;
  inset: 0 auto 0 0;
  width: 3px;
  border-radius: var(--radius-md) 0 0 var(--radius-md);
  background: var(--active-bar);
}

/* Part of a multi-selection: the same olive selection as the focus treatment,
   minus the left bar, which stays the keyboard cursor's. */
.grow--selected {
  border-color: var(--active-bar);
  background: var(--active-wash);
}

/* The info column stacks its facts top-to-bottom and never wraps sideways. */
.ginfo {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--space-2);
  min-width: 0;
}

.gcaret {
  color: var(--active-text);
  flex-shrink: 0;
  align-self: center;
  margin-left: calc(-1 * var(--space-2));
}

.gn {
  display: flex;
  align-items: baseline;
  gap: var(--space-3);
  min-width: 0;
}

/* Decorative divider between the group number and its member count; the row's
   aria-label already phrases the pair, so this is aria-hidden. */
.gn-sep {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.35);
}

.gn b {
  font-size: var(--text-base);
  font-weight: var(--weight-semibold);
  color: rgb(var(--v-theme-on-surface));
}

.gn span {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

/* The decided row's verdict statement - reads as state, not as a button.
   TEXT-edge aligned with the Clear button below it (owner report: the outer
   borders lined up, the text did not): the label wears AppButton's md box -
   a 1px border made transparent, the same horizontal padding, the same
   height and icon gap - so its icon and text columns start precisely where
   the button's do, in both themes. It stays a <span> with no hover, focus or
   cursor treatment, so the invisible border can never read as an affordance. */
.gverdict {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
  border: 1px solid transparent;
  padding: 0 var(--space-5);
  font-size: var(--text-sm);
  font-weight: var(--weight-medium);
  color: rgba(var(--v-theme-on-surface), 0.75);
}

/* The decision's timestamp: the row's own muted-metadata treatment (the
   `.gn span` recipe) with tabular numerals like every timestamp, sharing the
   verdict label's transparent-border inset so all three text edges in the
   column align. */
.gdecided-at {
  border-inline: 1px solid transparent;
  padding: 0 var(--space-5);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

/* ── The expansion band ────────────────────────────────────────────────────
   Its own grid row, spanning all three columns: the band belongs to the row,
   not to any one of its columns, and `1 / -1` is what keeps it out of the
   picture strip's `overflow-x` scroller. A reading surface, so it does not
   take the row's pointer affordance. */
.gexp {
  grid-column: 1 / -1;
  min-width: 0;
  cursor: default;
}

/* The Compare band's own state recipe (`.dc-expansion-state`), so the two
   surfaces that can show a stack's members report a slow or failed read the
   same way. */
.gexp-state {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-4);
  border: 1px solid rgb(var(--v-theme-divider));
  border-radius: var(--radius-md);
  background: rgb(var(--v-theme-surface));
  font-size: var(--text-sm);
  color: rgba(var(--v-theme-on-surface), 0.7);
}

/* The hue is on the glyph and the border; the text stays `on-surface`, because
   `on-<x>` is only ever correct on a solid `<x>` fill. */
.gexp-state--error {
  border-color: rgb(var(--v-theme-surface-warning));
  color: rgb(var(--v-theme-on-surface));
}

.gexp-state--error .v-icon {
  color: rgb(var(--v-theme-surface-warning));
}

/* The flag's sentence and its way to the Mixed stacks page. A line, not a
   card: the band below it already carries the border, and a second boxed
   surface inside the same disclosure would read as two panels. The hue is on
   the glyph only; the text is `on-surface`, because `on-warning` is correct
   only on a solid warning fill. */
.gexp-flag {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: 0 var(--space-1) var(--space-3);
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.75);
}

.gexp-flag .v-icon {
  flex-shrink: 0;
  color: rgb(var(--v-theme-surface-warning));
}

/* ── The two lanes ─────────────────────────────────────────────────────────
   The frame IS the stack: a well cut into the row on the page ground,
   outlined olive on the focused row and with the card border elsewhere.
   "Stays separate" sits beside it with a transparent border and the same
   vertical padding, so both lanes are one height and every row keeps the
   uniform pitch the queue samples its scroll spacers from. Both lanes shrink
   and their strips scroll inside them, down to a 96px floor each: wide
   enough for the "move here" target's text and a slice of a picture to click.
   The floor is reserved in the grid's middle track, so a squeezed row takes
   the room from the info column first and never draws the buttons over a
   lane (#4169). */
.glanes {
  display: flex;
  align-items: stretch;
  gap: var(--space-5);
  min-width: calc(2 * 96px + var(--space-5));
}

/* A decided row has one strip. */
.glanes--plain {
  min-width: 96px;
}

.glane {
  flex: 0 1 auto;
  min-width: 96px;
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-3) var(--space-4);
  border: 1px solid transparent;
  border-radius: var(--radius-md);
}

.glane--in {
  background: rgb(var(--v-theme-background));
  border-color: rgb(var(--v-theme-border));
}

.grow--focus .glane--in {
  border-color: var(--active-bar);
}

.glane--out {
  padding-inline: 0;
}

/* A decided row: one unframed strip, as before the lanes. */
.glanes--plain .glane {
  padding: 0;
}

/* Every lane strip reserves the cursor rail's room, so the focused row (the
   only one that draws the rail) is not taller than the rest. */
.glane :deep(.gstrip) {
  padding-bottom: var(--space-3);
}

.glh {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--badge-size);
  min-width: 0;
  white-space: nowrap;
}

/* A heading wider than its lane ends in an ellipsis inside the lane rather
   than running under the next one. The lane's own name carries the full text
   to assistive tech; the heading is aria-hidden. */
.glh-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* Olive marks the mark, never the label (style.css). */
.grow--focus .glane--in .glh {
  color: var(--active-text);
}

.grow--focus .glane--in .glh .v-icon {
  color: var(--selected-ink);
}

/* Where X sends a picture, on the focused row before anything is out. */
.gghost {
  flex: 0 0 auto;
  width: 120px;
  max-width: 100%;
  margin-top: var(--space-2);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-4);
  text-align: center;
  border: 1px dashed rgb(var(--v-theme-border));
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* The move control: on the photo scrim, shown on hover, on the member cursor
   and on keyboard focus. Its column is pointer-inert; the button opts back
   in. */
.gmove {
  pointer-events: auto;
  opacity: 0;
  transition: opacity var(--dur-1) var(--ease-standard);
}

.gbr .app-btn--on-dark.gmove {
  background-color: var(--scrim-photo-strong);
}

.gunit:hover .gmove,
.gunit--cursor .gmove,
.gmove:focus-visible {
  opacity: 1;
}

/* The verdict column: one action per line, never wrapping under the strip. */
.gact {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: var(--space-2);
}

/* Left-aligned, not AppButton's centred default: the stretched buttons share
   one text edge with the verdict label above them. */
.gact > button {
  justify-content: flex-start;
}

/* ── The Stack label's degrade ladder ──────────────────────────────────────
   `Add 1 to stack of 4` → `Add 1 to stack` → `Add 1`. All three forms are in
   the DOM and a container query picks one, which is the shipped toolbar fold
   pattern (no ResizeObserver, no JS measurement). The classes are applied only
   when there IS something to shed, so a one-form label (`Stack 3`,
   `Merge 2 stacks`) is never hidden with no replacement in flow.

   The widths are the point at which the three-column row starts squeezing the
   picture strip rather than the verdict column, measured against the row's own
   inline size: the strip is the column that must keep its room. */
.gsl--mid,
.gsl--short {
  display: none;
}

@container grow (max-width: 880px) {
  .gsl--full {
    display: none;
  }

  .gsl--mid {
    display: inline;
  }
}

@container grow (max-width: 720px) {
  .gsl--mid {
    display: none;
  }

  .gsl--short {
    display: inline;
  }
}

/* ── The narrow row (#4169) ────────────────────────────────────────────────
   The desktop app's smallest window with the inspector open leaves a row of
   about 420px. Labelled buttons took half of it and left the lanes a few
   pixels each. Below 600px the row stays three columns (owner call,
   2026-07-29) and its height stays content-driven, but:

   - the choice buttons go icon-only. Each keeps its full verb as its
     accessible name and its tooltip, and the key chips go with the labels
     (aria-keyshortcuts still names the keys);
   - the info column gives back everything above its 150px floor: the lanes'
     minimum is the row less that floor, one button and the two column gaps,
     so the grid has nothing left to grow the info column with. On that
     narrowest row this is about 200px: the two 96px lane floors and the
     tighter gap between them.

   A decided row keeps its labels: its column is as wide as the verdict text
   above the Clear button, so an icon-only button would win it nothing. */
@container grow (max-width: 600px) {
  .gact--choose > button {
    justify-content: center;
    width: var(--control-h);
    padding-inline: 0;
  }

  .gact--choose :deep(.app-btn__label),
  .gact--choose :deep(.app-btn__keys) {
    display: none;
  }

  .glanes {
    gap: var(--space-3);
    min-width: calc(100cqi - 150px - var(--control-h) - 2 * var(--space-5));
  }

  .glanes--plain {
    min-width: 96px;
  }
}
</style>
