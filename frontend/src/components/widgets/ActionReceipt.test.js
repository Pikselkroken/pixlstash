// The action receipt pill - the transient half of undo/redo.
//
// The store owns the timers and the API (covered in useOperationStore.test.js);
// these tests pin the contracts the PILL is responsible for: which state it
// renders, that the drain window it hands CSS matches the store's own timer,
// that hover and focus freeze that timer (WCAG 2.2.1), and that a receipt
// replaced in place remounts rather than mutating a live region under the
// screen reader.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount } from "@vue/test-utils";

const { routerPush } = vi.hoisted(() => ({ routerPush: vi.fn() }));

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    onSessionReset: () => () => {},
    sessionContext: { value: null },
    apiClient: { get: vi.fn(), post: vi.fn() },
    appendShareToken: (url) => url,
    isReadOnly: ref(false),
    setRequestClientId: vi.fn(),
  };
});

vi.mock("vue-router", () => ({ useRouter: () => ({ push: routerPush }) }));

vi.mock("../../api/operations", () => ({
  getOperationPictures: vi.fn().mockResolvedValue(null),
  listOperations: vi.fn().mockResolvedValue([]),
  getUndoState: vi.fn().mockResolvedValue({ can_undo: false, can_redo: false }),
  undoLastOperation: vi.fn().mockResolvedValue({ operations: [] }),
  redoOperation: vi.fn().mockResolvedValue({ operations: [] }),
  undoOperation: vi.fn().mockResolvedValue({ operations: [] }),
  undoBatch: vi.fn().mockResolvedValue({ operations: [] }),
}));

import ActionReceipt from "./ActionReceipt.vue";
import { useOperationStore } from "../../stores/useOperationStore";

const globalOpts = { global: { stubs: { "v-icon": true } } };

function op(overrides = {}) {
  return {
    id: 10,
    batch_id: null,
    created_at: "2026-07-29T12:00:00",
    op_type: "pictures.tags.add",
    target_count: 12,
    origin_client_id: "me",
    undoable: true,
    status: "applied",
    summary: "Added tag 'portrait'",
    ...overrides,
  };
}

/** Mount the pill with one receipt already raised in the given mode. */
function mountWith(operation, mode = "did", steps = 1, pictures = null) {
  const store = useOperationStore();
  const wrapper = mount(ActionReceipt, globalOpts);
  store.showReceipt(store.buildReceipt(operation, mode, steps, pictures));
  return { store, wrapper };
}

beforeEach(() => {
  vi.useFakeTimers();
  setActivePinia(createPinia());
});

describe("ActionReceipt - states", () => {
  it("renders nothing while there is no receipt", () => {
    mount(ActionReceipt, globalOpts);
    expect(document.querySelector(".receipt")).toBeNull();
  });

  it("shows the count once, the summary, an Undo button and the shortcut hint by default", async () => {
    const { wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-count").text()).toBe("12pictures");
    expect(wrapper.find(".r-text").text()).toBe("Added tag 'portrait'");
    expect(wrapper.find(".r-btn").text()).toContain("Undo");
    expect(wrapper.find(".kbdhint").exists()).toBe(true);
    // The hint is decorative: announcing "Ctrl Z" on every action would make
    // the live region unusable.
    expect(wrapper.find(".kbdhint").attributes("aria-hidden")).toBe("true");
  });

  it("announces through one persistent region, not the pill itself", async () => {
    const { wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();

    // The pill carries no live region: a region created at the same moment as
    // its content announces unreliably, and a burst would create one region
    // per action and queue a backlog of stale sentences.
    const pill = wrapper.find(".receipt");
    expect(pill.attributes("role")).toBeUndefined();
    expect(pill.attributes("aria-live")).toBeUndefined();

    const region = wrapper.find('[data-testid="action-receipt-announcement"]');
    expect(region.attributes("role")).toBe("status");
    expect(region.attributes("aria-live")).toBe("polite");
    expect(region.attributes("aria-atomic")).toBe("true");
  });

  it("speaks once for a burst rather than reading every step aloud", async () => {
    const { store, wrapper } = mountWith(op({ summary: "First" }));
    await wrapper.vm.$nextTick();
    const region = () =>
      wrapper.find('[data-testid="action-receipt-announcement"]').text();
    expect(region()).toBe("");

    store.showReceipt(store.buildReceipt(op({ summary: "Second" }), "did"));
    await wrapper.vm.$nextTick();
    vi.advanceTimersByTime(200);
    store.showReceipt(store.buildReceipt(op({ summary: "Third" }), "did"));
    await wrapper.vm.$nextTick();
    expect(region()).toBe("");

    vi.advanceTimersByTime(400);
    await wrapper.vm.$nextTick();
    expect(region()).toBe("Third \u00b7 12 pictures");
  });

  it("flips in place to the undone state and offers Redo", async () => {
    const { wrapper } = mountWith(op(), "undone");
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-text").text()).toBe(
      "Undone: Added tag 'portrait'",
    );
    expect(wrapper.find(".r-btn").text()).toContain("Redo");
    // One pill, never a second stacked below it.
    expect(wrapper.findAll(".receipt")).toHaveLength(1);
  });

  it("names the step Redo replays, without the undone prefix", async () => {
    const { wrapper } = mountWith(op(), "did");
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".r-btn").attributes("aria-label")).toBe(
      "Undo: Added tag 'portrait' \u00b7 12 pictures",
    );

    const flipped = mountWith(op(), "undone").wrapper;
    await flipped.vm.$nextTick();
    expect(flipped.find(".r-btn").attributes("aria-label")).toBe(
      "Redo: Added tag 'portrait' \u00b7 12 pictures",
    );
  });

  it("says how far a multi-step undo went", async () => {
    const { wrapper } = mountWith(op(), "undone", 3);
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".r-count").text()).toBe("3steps");
    expect(wrapper.find(".r-text").text()).toBe(
      "Undone back to: Added tag 'portrait'",
    );
  });

  // What an action deliberately left alone rides the SAME pill as what it did,
  // as a second sentence, rather than a notice competing with it. Keep cover
  // only is the first consumer: it skips a whole stack when a locked set or a
  // character link would otherwise lose data.
  it("carries the action's second sentence on the same pill", async () => {
    const store = useOperationStore();
    const wrapper = mount(ActionReceipt, globalOpts);
    store.noteNextReceipt(
      "stack.keep_cover_only",
      "2 stacks skipped: held by a locked picture set.",
    );
    store.showReceipt(
      store.buildReceipt(
        op({
          op_type: "stack.keep_cover_only",
          summary: "Kept the cover of 3 stacks · 414 pictures to the Scrapheap",
          target_count: 1,
        }),
        "did",
      ),
    );
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-text").text()).toBe("Kept the cover of 3 stacks");
    expect(wrapper.find(".r-note").text()).toBe(
      "2 stacks skipped: held by a locked picture set.",
    );
  });

  // Once the work is taken back the note describes nothing that still stands.
  it("drops the second sentence when the pill flips to undone", async () => {
    const store = useOperationStore();
    const wrapper = mount(ActionReceipt, globalOpts);
    store.noteNextReceipt("stack.keep_cover_only", "2 stacks skipped.");
    store.showReceipt(
      store.buildReceipt(
        op({
          op_type: "stack.keep_cover_only",
          summary: "Kept the cover of 3 stacks",
          target_count: 1,
        }),
        "undone",
      ),
    );
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-text").text()).toBe(
      "Undone: Kept the cover of 3 stacks",
    );
    expect(wrapper.find(".r-note").exists()).toBe(false);
  });

  // An undo whose set was deleted since still runs. What it could not put back
  // is exactly what the undone pill must say, so this sentence stays.
  it("keeps what an undo skipped on the undone pill", async () => {
    const store = useOperationStore();
    const wrapper = mount(ActionReceipt, globalOpts);
    store.showReceipt(
      store.buildReceipt(
        op({ summary: "Removed from 'Gone'", target_count: 1 }),
        "undone",
        1,
        null,
        "Nothing changed: 1 picture was not put back in a deleted set",
      ),
    );
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-text").text()).toBe(
      "Undone: Removed from 'Gone'",
    );
    expect(wrapper.find(".r-note").text()).toBe(
      "Nothing changed: 1 picture was not put back in a deleted set",
    );
  });

  it("states the limit instead of a dead button when the action is one-way", async () => {
    const { wrapper } = mountWith(op({ undoable: false }), "blocked");
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-limit").text()).toBe("Can't be undone");
    expect(wrapper.find(".r-btn").exists()).toBe(false);
  });
});

describe("ActionReceipt - the drain window", () => {
  it("hands CSS the same window the store's timer uses", async () => {
    const { wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".receipt").attributes("style")).toContain(
      "--r-drain-dur: 8000ms",
    );
  });

  it("uses the longer window in amber, and has none in red", async () => {
    const move = { op_type: "pictures.scrapheap.move" };
    const { wrapper } = mountWith(op({ ...move, target_count: 100 }));
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".receipt").attributes("style")).toContain(
      "--r-drain-dur: 15000ms",
    );
    const { wrapper: red } = mountWith(op({ ...move, target_count: 500 }));
    await red.vm.$nextTick();
    expect(red.find(".receipt--red").exists()).toBe(true);
    expect(red.find(".r-progress").exists()).toBe(false);
  });
});

describe("ActionReceipt - pause on hover and focus (WCAG 2.2.1)", () => {
  it("freezes the countdown while the pointer is on the pill", async () => {
    const { store, wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();

    await wrapper.find(".receipt").trigger("pointerover");
    vi.advanceTimersByTime(60000);
    expect(store.receipt).not.toBeNull();

    await wrapper.find(".receipt").trigger("pointerleave");
    vi.advanceTimersByTime(8000);
    expect(store.receipt).toBeNull();
  });

  it("releases a held pause when the surface unmounts mid-hover", async () => {
    // The regression this pins: a view change under the pointer unmounted the
    // pill while paused, no mouseleave ever fired, and the frozen receipt
    // survived in the store to resurface on whichever surface rendered next.
    const { store, wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();

    await wrapper.find(".receipt").trigger("pointerover");
    wrapper.unmount();
    vi.advanceTimersByTime(60000);
    expect(store.receipt).toBeNull();
  });

  it("freezes the countdown while focus is inside the pill", async () => {
    const { store, wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();

    // Keyboard focus, which jsdom does not tell from a click's.
    const verb = wrapper.find(".r-btn");
    const visible = vi.spyOn(verb.element, "matches").mockReturnValue(true);
    await verb.trigger("focusin");
    vi.advanceTimersByTime(60000);
    expect(store.receipt).not.toBeNull();

    await verb.trigger("focusout");
    visible.mockReturnValue(false);
    // A mouse click leaves focus on the button too, and must not hold it.
    await verb.trigger("focusin");
    vi.advanceTimersByTime(8000);
    expect(store.receipt).toBeNull();
  });
});

describe("ActionReceipt - the action button", () => {
  it("keeps the keyboard on the button when the pill flips to Redo", async () => {
    // Attached to the document: `document.activeElement` only tracks a focus()
    // call on an element that is actually in the page.
    const store = useOperationStore();
    const wrapper = mount(ActionReceipt, {
      ...globalOpts,
      attachTo: document.body,
    });
    store.showReceipt(store.buildReceipt(op(), "did"));
    // The pill is REPLACED on flip; without focus restoration the user who
    // reached Undo by keyboard is dropped to <body> (WCAG 2.4.3).
    vi.spyOn(store, "undo").mockImplementation(async () => {
      store.showReceipt(store.buildReceipt(op(), "undone"));
      return {};
    });
    await wrapper.vm.$nextTick();

    const button = wrapper.find(".r-btn");
    button.element.focus();
    await button.trigger("click");
    await wrapper.vm.$nextTick();
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-btn").text()).toContain("Redo");
    expect(document.activeElement).toBe(wrapper.find(".r-btn").element);
  });

  it("marks itself busy with aria-disabled, never the attribute", async () => {
    const { store, wrapper } = mountWith(op());
    store.busy = true;
    await wrapper.vm.$nextTick();
    const button = wrapper.find(".r-btn");
    // A `disabled` button loses focus to <body> the instant it is disabled.
    expect(button.attributes("disabled")).toBeUndefined();
    expect(button.attributes("aria-disabled")).toBe("true");
  });

  it("advertises its shortcut in a way that survives the hidden keycaps", async () => {
    const { wrapper } = mountWith(op());
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".r-btn").attributes("aria-keyshortcuts")).toMatch(
      /Control\+Z|Meta\+Z/,
    );
  });

  it("undoes from the default state", async () => {
    const { store, wrapper } = mountWith(op());
    const undo = vi.spyOn(store, "undo").mockResolvedValue(null);
    await wrapper.vm.$nextTick();

    await wrapper.find(".r-btn").trigger("click");
    expect(undo).toHaveBeenCalledTimes(1);
  });

  it("redoes from the undone state", async () => {
    const { store, wrapper } = mountWith(op(), "undone");
    const redo = vi.spyOn(store, "redo").mockResolvedValue(null);
    await wrapper.vm.$nextTick();

    await wrapper.find(".r-btn").trigger("click");
    expect(redo).toHaveBeenCalledTimes(1);
    expect(redo).toHaveBeenCalledWith({
      operationId: store.receipt.operationId,
    });
  });
});

describe("ActionReceipt - small and large (#3858)", () => {
  const MOVE = {
    op_type: "pictures.scrapheap.move",
    summary: "Moved 240 pictures to the Scrapheap",
  };
  const pictures = (picture_count, overrides = {}) => ({
    picture_count,
    favourite_count: 9,
    high_score_count: 31,
    picture_ids: [1, 2, 3, 4, 5, 6, 7].slice(0, picture_count),
    ...overrides,
  });
  async function raise(count, operation = MOVE, overrides = {}) {
    const raised = mountWith(op(operation), "did", 1, pictures(count, overrides));
    await raised.wrapper.vm.$nextTick();
    return raised;
  }
  const isOpen = (wrapper) => wrapper.find(".receipt--open").exists();

  it("starts small with three previews, and a click anywhere opens it for good", async () => {
    const { store, wrapper } = await raise(240);
    expect(isOpen(wrapper)).toBe(false);
    expect(wrapper.findAll(".r-pics img")).toHaveLength(3);
    expect(wrapper.find(".r-open").exists()).toBe(false);

    await wrapper.find(".r-text").trigger("click");
    expect(isOpen(wrapper)).toBe(true);
    expect(wrapper.findAll(".r-pics img")).toHaveLength(6);
    expect(wrapper.find(".r-rest").text()).toBe("+ 234");
    expect(wrapper.find(".r-fact").text()).toBe("9 favourites, 31 rated 4 or 5");

    await wrapper.find(".receipt").trigger("pointerleave");
    vi.advanceTimersByTime(60000);
    await wrapper.vm.$nextTick();
    expect(isOpen(wrapper)).toBe(true);
    expect(store.receipt).not.toBeNull();

    await wrapper.find(".r-toggle").trigger("click");
    expect(isOpen(wrapper)).toBe(false);
  });

  it.each([
    [1, 1, false],
    [7, 7, false],
    [8, 6, true],
  ])("large, %i pictures show %i squares", async (count, squares, rest) => {
    const { wrapper } = await raise(count);
    await wrapper.find(".r-toggle").trigger("click");
    expect(wrapper.findAll(".r-pics img")).toHaveLength(squares);
    expect(wrapper.find(".r-rest").exists()).toBe(rest);
  });

  it("opens under a pointer that rests 2 seconds, and goes small when it leaves", async () => {
    const { wrapper } = await raise(12);
    await wrapper.find(".r-text").trigger("pointerover");
    vi.advanceTimersByTime(1999);
    await wrapper.vm.$nextTick();
    expect(isOpen(wrapper)).toBe(false);
    vi.advanceTimersByTime(1);
    await wrapper.vm.$nextTick();
    expect(isOpen(wrapper)).toBe(true);

    await wrapper.find(".receipt").trigger("pointerleave");
    vi.advanceTimersByTime(300);
    await wrapper.vm.$nextTick();
    expect(isOpen(wrapper)).toBe(false);
  });

  it("never opens under a pointer resting on a button", async () => {
    const { wrapper } = await raise(12);
    await wrapper.find(".r-text").trigger("pointerover");
    vi.advanceTimersByTime(1500);
    await wrapper.find(".r-btn").trigger("pointerover");
    vi.advanceTimersByTime(10000);
    await wrapper.vm.$nextTick();
    expect(isOpen(wrapper)).toBe(false);
  });

  it("arrives large in red, and Dismiss ends it", async () => {
    const { store, wrapper } = await raise(1284);
    expect(wrapper.find(".receipt--red").exists()).toBe(true);
    expect(isOpen(wrapper)).toBe(true);
    expect(wrapper.find(".r-count").text()).toBe("1,284pictures");
    await wrapper.find(".r-dismiss").trigger("click");
    expect(store.receipt).toBeNull();
  });

  it("Open shows the Scrapheap after a delete and the History after a tag change", async () => {
    const { store, wrapper } = await raise(12);
    await wrapper.find(".r-toggle").trigger("click");
    await wrapper.find(".r-open").trigger("click");
    expect(routerPush).toHaveBeenCalledWith({ name: "scrapheap" });
    expect(store.historyRequests).toBe(0);

    routerPush.mockClear();
    const tagged = await raise(12, { op_type: "pictures.tags.bulk_remove" });
    await tagged.wrapper.find(".r-toggle").trigger("click");
    // A tag change loses no picture, so it does not count the prized ones.
    expect(tagged.wrapper.find(".r-fact").exists()).toBe(false);
    await tagged.wrapper.find(".r-open").trigger("click");
    expect(routerPush).not.toHaveBeenCalled();
    expect(store.historyRequests).toBe(1);
  });

  it("has nothing to open without pictures", async () => {
    const { wrapper } = mountWith(op(MOVE));
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".r-toggle").exists()).toBe(false);
    await wrapper.find(".r-text").trigger("click");
    expect(isOpen(wrapper)).toBe(false);
  });

  it("undoes its own step, and shows the shortcut only while that is the newest", async () => {
    const { store, wrapper } = await raise(1284);
    const undo = vi.spyOn(store, "undo").mockResolvedValue(null);
    store.nextUndo = op({ id: 99 });
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".kbdhint").exists()).toBe(false);
    await wrapper.find(".r-btn").trigger("click");
    expect(undo).toHaveBeenCalledWith({ operationId: 10 });

    store.nextUndo = op({ id: 10 });
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".kbdhint").exists()).toBe(true);
  });
});

describe("ActionReceipt - placement", () => {
  it("lifts clear of the selection pill by the measured height it is given", async () => {
    const store = useOperationStore();
    const wrapper = mount(ActionReceipt, {
      ...globalOpts,
      props: { liftPx: 62 },
    });
    store.showReceipt(store.buildReceipt(op(), "did"));
    await wrapper.vm.$nextTick();

    // The lift is padding on the pointer-transparent wrapper, so the wrapper's
    // measured box is the FULL height this component occupies on the bottom
    // edge - which is what the anchor registry reports to the notice stack.
    expect(
      wrapper.find('[data-testid="action-receipt-slot"]').attributes("style"),
    ).toContain("padding-bottom: 62px");
  });

  it("sits flush on the bottom edge when nothing else is parked there", () => {
    const wrapper = mount(ActionReceipt, globalOpts);
    expect(
      wrapper.find('[data-testid="action-receipt-slot"]').attributes("style"),
    ).toContain("padding-bottom: 0px");
  });
});

describe("ActionReceipt - local receipts (#1573)", () => {
  function raiseLocal(store, undo = vi.fn().mockResolvedValue(true)) {
    store.showLocalReceipt({
      summary: 'Added 1 model to "Portrait kit".',
      icon: "mdi-playlist-plus",
      undo,
      redo: vi.fn().mockResolvedValue({}),
    });
    return undo;
  }

  it("draws a local receipt as the same pill and runs its own undo, then offers Redo", async () => {
    const store = useOperationStore();
    store.setLocalReceiptHost(true);
    const undoSpy = vi.spyOn(store, "undo");
    const wrapper = mount(ActionReceipt, globalOpts);
    const undo = raiseLocal(store);
    await wrapper.vm.$nextTick();

    expect(wrapper.find(".r-text").text()).toBe(
      'Added 1 model to "Portrait kit"',
    );
    expect(wrapper.find(".r-progress").exists()).toBe(true);
    await wrapper.find(".r-btn").trigger("click");
    await vi.waitFor(() => expect(undo).toHaveBeenCalledTimes(1));
    expect(undoSpy).not.toHaveBeenCalled();
    await wrapper.vm.$nextTick();
    expect(wrapper.find(".r-btn").text()).toContain("Redo");
  });

  it("raises nothing, and keeps nothing, without a host screen", () => {
    const store = useOperationStore();
    raiseLocal(store);
    expect(store.receipt).toBe(null);
    store.setLocalReceiptHost(true);
    raiseLocal(store);
    expect(store.receipt.local).toBeTruthy();
    store.setLocalReceiptHost(false);
    expect(store.receipt).toBe(null);
  });

  it("narrates an undo that outlasts the window, and never says Undone for a failed one", async () => {
    const store = useOperationStore();
    store.setLocalReceiptHost(true);
    let finish;
    const slow = vi.fn(() => new Promise((resolve) => (finish = resolve)));
    raiseLocal(store, slow);
    const pending = store.takeLocalReceiptAction();
    await vi.advanceTimersByTimeAsync(20_000);
    finish(true);
    await pending;
    expect(store.receipt.mode).toBe("undone");
    // The flipped pill drains on its own window; the hold was the call's only.
    await vi.advanceTimersByTimeAsync(8000);
    expect(store.receipt).toBe(null);

    raiseLocal(store, vi.fn().mockResolvedValue(false));
    await store.takeLocalReceiptAction();
    expect(store.receipt).toBe(null);
  });

  it("lets a receipt the undo raised drain on its own window", async () => {
    const store = useOperationStore();
    store.setLocalReceiptHost(true);
    // Undoing a create runs the delete verb, which raises its own pill.
    raiseLocal(
      store,
      vi.fn(async () => {
        store.showLocalReceipt({
          summary: "Deleted the set",
          icon: "mdi-layers-remove",
          undo: vi.fn(),
          redo: vi.fn(),
        });
        return true;
      }),
    );
    await store.takeLocalReceiptAction();
    expect(store.receipt.summary).toBe("Deleted the set");
    await vi.advanceTimersByTimeAsync(8000);
    expect(store.receipt).toBe(null);
  });
});
