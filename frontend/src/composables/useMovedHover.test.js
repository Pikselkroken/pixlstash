// A reordered list tells the card under the pointer that the pointer left it.
// The browser does not: without this, a tip that was about to open on a moved
// card still opens, somewhere the pointer is not.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { nextTick, onBeforeUpdate, ref, watch } from "vue";
import { createVuetify } from "vuetify";
import * as components from "vuetify/components";

import Tooltip from "../components/widgets/Tooltip.vue";
import { restPointerOn } from "../testing/restingPointer.js";
import { useMovedHover } from "./useMovedHover.js";

const vuetify = createVuetify({ components });
let wrapper;
let left;
let drawings;

// Tells its parent about each new list while the parent is being drawn, so the
// parent is drawn a second time before its `updated` hooks run.
const Echo = {
  props: { ids: { type: Array, required: true } },
  emits: ["seen"],
  setup(props, { emit }) {
    watch(
      () => props.ids,
      (ids) => emit("seen", ids),
    );
    return () => null;
  },
};

// The last card of three goes to the front: Vue moves that one alone.
const START = [1, 2, 3];
const MOVED = [3, 1, 2];

function mountList({ drawnTwice = false } = {}) {
  left = [];
  drawings = 0;
  wrapper = mount(
    {
      components: { Echo, Tooltip },
      setup() {
        const container = ref(null);
        useMovedHover(container);
        onBeforeUpdate(() => drawings++);
        return {
          container,
          ids: ref(START),
          left,
          drawnTwice,
          seen: ref(null),
        };
      },
      template: `<div ref="container">
        <div v-for="id in ids" :key="id" :id="'card-' + id"
             @mouseleave="left.push('card ' + id)">
          <button @mouseleave="left.push('star ' + id)">
            Star<Tooltip :text="'Rate ' + id" activator="parent" />
          </button>
        </div>
        <Echo v-if="drawnTwice" :ids="ids" @seen="seen = $event" />
        <p v-if="seen">{{ seen.length }} cards</p>
      </div>`,
    },
    { global: { plugins: [vuetify] }, attachTo: document.body },
  );
}
const star = (id) => wrapper.find(`#card-${id} button`).element;
const openTips = () =>
  [...document.querySelectorAll(".v-tooltip.v-overlay--active")].map((el) =>
    el.textContent.trim(),
  );
async function reorder(ids) {
  wrapper.vm.ids = ids;
  await nextTick();
}

beforeEach(() => {
  vi.useFakeTimers();
  mountList();
});
afterEach(() => {
  wrapper.unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("useMovedHover", () => {
  it("stops a tip that was about to open on a card that moved", async () => {
    restPointerOn(star(3));
    await vi.advanceTimersByTimeAsync(300);
    await reorder(MOVED);
    await vi.advanceTimersByTimeAsync(3000);
    expect(openTips()).toEqual([]);
  });

  it("leaves a tip alone on a card that stays", async () => {
    restPointerOn(star(1));
    await vi.advanceTimersByTimeAsync(300);
    await reorder(MOVED);
    await vi.advanceTimersByTimeAsync(3000);
    expect(left).toEqual([]);
    expect(openTips()).toEqual(["Rate 1"]);
  });

  it("tells the card and the control in it once, the inner one first", async () => {
    restPointerOn(star(3));
    await reorder(MOVED);
    expect(left).toEqual(["star 3", "card 3"]);
    await reorder(START);
    expect(left).toEqual(["star 3", "card 3"]);
  });

  it("tells a moved card also when the list is drawn twice at once", async () => {
    wrapper.unmount();
    mountList({ drawnTwice: true });
    restPointerOn(star(3));
    await reorder(MOVED);
    expect(drawings).toBe(2);
    expect(left).toEqual(["star 3", "card 3"]);
  });

  it("sends nothing to a card that left the list", async () => {
    restPointerOn(star(3));
    await reorder([1, 2]);
    expect(left).toEqual([]);
  });
});
