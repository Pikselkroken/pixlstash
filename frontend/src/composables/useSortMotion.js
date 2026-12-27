import { onScopeDispose, ref } from "vue";
import { cssDurationMs } from "../utils/dom.js";
import { reducedMotion } from "../utils/reducedMotion.js";

// How faint the other pictures are while the new order loads, and where they
// start from when it arrives. Matches `.image-grid--sort-pending`.
const DIM = 0.35;
// Each ring of pictures around the held one starts this much later.
const LEAVE_RING_MS = 20;
const ARRIVE_RING_MS = 35;
const TRAVEL_DELAY_MS = 120;
const SETTLED_BEATS = 2;
// Who passes over whom: the held picture over everything, and what leaves
// under what comes, unless it is selected and has to be followed.
const UNDER = "var(--z-base)";
const PASSING = "var(--z-raised)";
const HELD_OVER = "var(--z-sticky)";

/** The grid's design tokens the motion is built from. */
function motionTokens() {
  const style = getComputedStyle(document.documentElement);
  const ease = (name) => style.getPropertyValue(name).trim() || "ease";
  return {
    leaveMs: cssDurationMs(style, "--dur-3", 250),
    travelMs: cssDurationMs(style, "--dur-4", 420),
    beatMs: cssDurationMs(style, "--dur-attention", 500),
    standard: ease("--ease-standard"),
    accelerate: ease("--ease-accelerate"),
    decelerate: ease("--ease-decelerate"),
  };
}

/** A transform that draws a card resting at `rest` as if it were at `at`. */
function drawnAt(at, rest) {
  const move = `translate(${at.x - rest.x}px, ${at.y - rest.y}px)`;
  const sx = at.w / rest.w;
  const sy = at.h / rest.h;
  // Only the justified grid fits a card to its row, so only there it resizes.
  return sx === 1 && sy === 1 ? move : `${move} scale(${sx}, ${sy})`;
}

/**
 * A crossing card's path. One that would pass through the held picture goes
 * round it, all of them in the same direction.
 */
function pathRound(from, to, middle, pitch, dim) {
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const length = Math.hypot(dx, dy) || 1;
  const along = Math.max(
    0,
    Math.min(
      1,
      ((middle.x - from.x) * dx + (middle.y - from.y) * dy) / length ** 2,
    ),
  );
  const nearest = Math.hypot(
    from.x + dx * along - middle.x,
    from.y + dy * along - middle.y,
  );
  const bend =
    Math.max(0, 1 - nearest / (1.4 * pitch)) *
    Math.max(length / 2, 1.1 * pitch);
  const steps = bend ? 12 : 1;
  return Array.from({ length: steps + 1 }, (_, i) => {
    const t = i / steps;
    const out = bend * Math.sin(Math.PI * t);
    const on = bend ? (1 - Math.cos(Math.PI * t)) / 2 : t;
    const at = {
      x: from.x + dx * on - (dy / length) * out,
      y: from.y + dy * on + (dx / length) * out,
      w: from.w + (to.w - from.w) * t,
      h: from.h + (to.h - from.h) * t,
    };
    return { transform: drawnAt(at, to), opacity: dim + (1 - dim) * t };
  });
}

/**
 * How every card on screen before or after a new sort order moves.
 *
 * Places are `{x, y, w, h}` in px from the top left of the view.
 *
 * @param {Object} scene
 * @param {string|null} scene.heldId - the picture that keeps its height, or
 *   null when there was none on screen: the new order then only fades in.
 * @param {Array<{id: string, from: Object|null, to: Object|null,
 *   side: number, selected: boolean}>} scene.cards - where each card was and
 *   is, null when off screen. `side` is the edge an arriving card comes from,
 *   or a leaving one goes to: -1 the top, 1 the bottom, 0 neither (it is new
 *   to the list, or gone from it).
 * @param {number} scene.viewHeight
 * @param {boolean} scene.reduced - no travel, only the fade.
 * @param {Object} tokens - from `motionTokens`.
 * @returns {Array<{id: string, leaving: boolean, frames: Array<Object>,
 *   timing: Object}>}
 */
export function sortMoves({ heldId, cards, viewHeight, reduced }, tokens) {
  const held = heldId === null ? null : cards.find((c) => c.id === heldId);
  const moves = [];
  const add = (card, frames, timing) =>
    moves.push({ id: card.id, leaving: !card.to, frames, timing });

  if (!held?.from || !held.to || reduced) {
    for (const card of cards) {
      // A held picture stays lit: the fade is everything round it.
      if (!card.to || (card === held && held.from)) continue;
      add(card, [{ opacity: 0 }, { opacity: 1 }], { duration: tokens.leaveMs });
    }
    return moves;
  }

  const pitch = held.to.h;
  const middle = {
    x: (held.from.x + held.to.x) / 2,
    y: (held.from.y + held.to.y) / 2,
  };
  const ringOf = (at) =>
    Math.max(
      Math.abs(at.x - held.to.x) / held.to.w,
      Math.abs(at.y - held.to.y) / pitch,
    );
  const travel = {
    duration: tokens.travelMs,
    delay: TRAVEL_DELAY_MS,
    easing: tokens.standard,
  };

  for (const card of cards) {
    const { from, to, side, selected } = card;
    if (card === held) {
      add(
        card,
        [
          { transform: drawnAt(from, to), zIndex: HELD_OVER },
          { transform: "none", zIndex: HELD_OVER },
        ],
        travel,
      );
    } else if (from && to) {
      const path = pathRound(from, to, middle, pitch, selected ? 1 : DIM);
      add(card, path.map((frame) => ({ ...frame, zIndex: PASSING })), travel);
    } else if (from) {
      // One row, fading. A selected one goes all the way off the edge instead,
      // at full strength, so it can be followed.
      const far = selected
        ? side < 0
          ? from.y + from.h
          : viewHeight - from.y
        : pitch;
      const zIndex = selected ? PASSING : UNDER;
      add(
        card,
        [
          { transform: "none", opacity: selected ? 1 : DIM, zIndex },
          {
            transform: `translateY(${side * far}px)`,
            opacity: selected && side ? 1 : 0,
            zIndex,
          },
        ],
        {
          duration: selected ? tokens.travelMs : tokens.leaveMs,
          delay: ringOf(from) * LEAVE_RING_MS,
          easing: tokens.accelerate,
        },
      );
    } else if (to) {
      const far = selected
        ? side < 0
          ? to.y + to.h
          : viewHeight - to.y
        : pitch;
      const zIndex = PASSING;
      add(
        card,
        [
          {
            transform: `translateY(${side * far}px)`,
            opacity: selected && side ? 1 : 0,
            zIndex,
          },
          { transform: "none", opacity: 1, zIndex },
        ],
        {
          duration: tokens.travelMs,
          delay: TRAVEL_DELAY_MS + ringOf(to) * ARRIVE_RING_MS,
          easing: tokens.decelerate,
        },
      );
    }
  }
  return moves;
}

/**
 * The motion from one sort order to the next: the old pictures dim while the
 * new order loads, then every card goes where the order sends it while the
 * last-clicked one keeps its height, and the selection pulses.
 *
 * The grid owns the list and the scroll position. This owns what is drawn on
 * the way, and leaves nothing behind when it ends or is cancelled.
 *
 * @param {import('vue').Ref} scrollWrapper - the grid's scroller.
 * @param {import('vue').Ref} gridContainer - the cards' parent.
 */
export function useSortMotion(scrollWrapper, gridContainer) {
  /** The new order is loading and the old one is still on screen. */
  const sortPending = ref(false);
  /** The id of the picture being kept in place, as a string. */
  const sortHeldId = ref(null);
  /** The pictures are in place and the selection marker pulses. */
  const sortSettled = ref(false);

  let run = 0;
  let playing = [];
  let leavingLayer = null;
  let settledTimer = null;

  function stopPlaying() {
    playing.forEach((animation) => animation.cancel());
    playing = [];
    leavingLayer?.remove();
    leavingLayer = null;
  }

  function cancel() {
    run += 1;
    stopPlaying();
    clearTimeout(settledTimer);
    sortPending.value = false;
    sortHeldId.value = null;
    sortSettled.value = false;
  }
  onScopeDispose(cancel, true);

  /** The new order is on its way: dim everything but the held picture. */
  function hold(id) {
    cancel();
    sortPending.value = true;
    sortHeldId.value = id === null ? null : String(id);
  }

  /** The load that `hold` waited for will not swap the grid after all. */
  function release() {
    if (sortPending.value) cancel();
  }

  /** The cards on screen by picture id: their element and place in the view. */
  function cardsOnScreen() {
    const cards = new Map();
    const view = scrollWrapper.value?.getBoundingClientRect();
    if (!view || !gridContainer.value) return cards;
    const elements = gridContainer.value.querySelectorAll(
      ":scope > .image-card[data-picture-id]",
    );
    for (const el of elements) {
      const box = el.getBoundingClientRect();
      const y = box.top - view.top;
      if (y + box.height <= 0 || y >= view.height) continue;
      const id = el.dataset.pictureId;
      if (cards.has(id)) continue;
      cards.set(id, {
        el,
        at: { x: box.left - view.left, y, w: box.width, h: box.height },
      });
    }
    return cards;
  }

  /** Whether at least half of a card from `cardsOnScreen` shows. */
  function isSeen(card) {
    if (!card) return false;
    const viewHeight = scrollWrapper.value.clientHeight;
    const { y, h } = card.at;
    return y > -h / 2 && y < viewHeight - h / 2;
  }

  // The cards that left have no place in the grid any more. They are drawn
  // where they were, in a layer the size of the view, so that nothing in it
  // makes the grid taller. It sits inside the grid for the grid's own styles.
  function drawLeaving(cards) {
    const view = scrollWrapper.value;
    const layer = document.createElement("div");
    layer.inert = true;
    layer.setAttribute("aria-hidden", "true");
    layer.style.cssText = `position:absolute;top:0;left:0;width:${view.clientWidth}px;height:${view.clientHeight}px;overflow:hidden;pointer-events:none`;
    gridContainer.value.append(layer);
    const box = layer.getBoundingClientRect();
    const viewBox = view.getBoundingClientRect();
    layer.style.top = `${viewBox.top - box.top}px`;
    layer.style.left = `${viewBox.left - box.left}px`;
    for (const { el, at } of cards) {
      // Vue keeps the element when the picture has the same number in the new
      // order but is off screen, and drops it otherwise.
      const card = el.isConnected ? el.cloneNode(true) : el;
      card.style.cssText = `position:absolute;left:${at.x}px;top:${at.y}px;width:${at.w}px;height:${at.h}px;margin:0`;
      layer.append(card);
    }
    leavingLayer = layer;
    return [...layer.children];
  }

  /**
   * Move the cards from `before` to where they are now, then pulse.
   *
   * @param {Map} before - `cardsOnScreen()` from before the list changed.
   * @param {Object} scene
   * @param {string|null} scene.heldId
   * @param {Set<string>} scene.selected
   * @param {(id: string) => number|undefined} scene.oldIndex
   * @param {(id: string) => number|undefined} scene.newIndex
   */
  async function play(before, { heldId, selected, oldIndex, newIndex }) {
    cancel();
    const mine = run;
    const after = cardsOnScreen();
    const tokens = motionTokens();
    const sideOf = (index, shown, indexOf) => {
      if (index === undefined) return 0;
      const first = Math.min(...[...shown.keys()].map(indexOf));
      return index < first ? -1 : 1;
    };
    const cards = [...new Set([...before.keys(), ...after.keys()])].map(
      (id) => {
        const from = before.get(id)?.at ?? null;
        const to = after.get(id)?.at ?? null;
        let side = 0;
        if (!to) side = sideOf(newIndex(id), after, newIndex);
        else if (!from) side = sideOf(oldIndex(id), before, oldIndex);
        return { id, from, to, side, selected: selected.has(id) };
      },
    );
    const moves = sortMoves(
      {
        heldId,
        cards,
        viewHeight: scrollWrapper.value.clientHeight,
        reduced: reducedMotion.value,
      },
      tokens,
    );
    sortHeldId.value = heldId;
    const leaving = moves.filter((move) => move.leaving);
    const drawn = leaving.length
      ? drawLeaving(leaving.map((move) => before.get(move.id)))
      : [];
    const elementOf = (move) =>
      move.leaving ? drawn[leaving.indexOf(move)] : after.get(move.id).el;
    playing = moves
      .map((move) =>
        elementOf(move).animate?.(
          move.frames.map((frame) => ({ ...frame, transformOrigin: "0 0" })),
          // A leaving card stays faded out until its layer goes.
          { ...move.timing, fill: move.leaving ? "both" : "backwards" },
        ),
      )
      .filter(Boolean);
    // A cancelled animation rejects; `run` says whether this one still counts.
    await Promise.allSettled(playing.map((animation) => animation.finished));
    if (mine !== run) return;
    stopPlaying();
    sortHeldId.value = null;
    if (!selected.size) return;
    sortSettled.value = true;
    settledTimer = setTimeout(() => {
      sortSettled.value = false;
    }, SETTLED_BEATS * tokens.beatMs);
  }

  return {
    sortPending,
    sortHeldId,
    sortSettled,
    cancel,
    hold,
    release,
    cardsOnScreen,
    isSeen,
    play,
  };
}
