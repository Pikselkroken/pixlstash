// Closing the lightbox goes back where the picture was opened from.
//
// The workflow library replaces this grid, so its "Made with it" tiles open a
// picture by leaving for the picture-grid route with `?overlay=<id>` — and the
// close used to drop the reader on All Pictures, a view they never asked for.
// The tile now sends `?from=<path>` too and the close honours it.
//
// `utils/lightboxRoute.test.js` pins the decision itself. This pins that the
// grid ASKS it, with the right answer for each kind of close: invert either and
// the feature is dead while a helper-only suite stays green. So it mounts the
// real ImageGrid.vue, as ten of its siblings here already do.

import { afterEach, describe, it, expect, beforeEach, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { reactive, ref } from "vue";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useProjectStore } from "../../stores/useProjectStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useGridStore } from "../../stores/useGridStore.js";

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  return {
    onSessionReset: () => () => {},
    apiClient: {
      get: vi.fn().mockResolvedValue({ data: [] }),
      post: vi.fn().mockResolvedValue({ data: {} }),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
    activateShareToken: vi.fn(),
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated: makeRef(true),
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext: makeRef({ scope: "ALL" }),
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

// The query the grid reads on close. Written per test, which is the whole point:
// the lightbox was opened from somewhere, and that somewhere is in the URL.
// Reactive, so dropping `?overlay=` runs the grid's route watcher (#3321).
const routeQuery = reactive({});
const replace = vi.fn().mockResolvedValue(undefined);

// The real router's shape for the two answers that matter: a named record for a
// destination it has, an unnamed catch-all match for anything else (verified
// against `createRouter` with this app's table - `matched.length` is 1 either
// way, which is why the name is what decides).
const resolve = (path) =>
  ["/", "/workflows", "/workflows-next", "/models"].includes(path)
    ? { name: path === "/" ? "all-pictures" : path.slice(1), matched: [{}] }
    : { name: undefined, matched: [{}] };

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: routeQuery, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(),
    replace: (...args) => replace(...args),
    resolve,
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

function mountGrid(stubs = {}, { attachTo } = {}) {
  const selectionStore = useSelectionStore();
  const projectStore = useProjectStore();
  const sortStore = useSortStore();
  selectionStore.selectedCharacter = "ALL";
  selectionStore.selectedSet = null;
  selectionStore.selectedSetIds = [];
  projectStore.projectViewMode = "global";
  projectStore.selectedProjectId = null;
  sortStore.selectedSort = "DATE";
  sortStore.selectedDescending = true;

  return mount(ImageGrid, {
    shallow: true,
    global: {
      stubs,
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
        // `isCustomElement` above is a COMPILER option, and this component's
        // template was compiled by Vite long before the test ran, so it cannot
        // take effect: every Vuetify tag in the tree warns "Failed to resolve
        // component" instead, once per mount. That is a statement about the
        // mount being deliberately shallow, not about the code, so it is
        // dropped here - and only it. Every other Vue warning still prints,
        // because those are ones this file would want to see.
        //
        // Dropping it is also what keeps this file off the rpc that carries
        // console output to the main process: a write still in flight when a
        // fast file's worker tears down reds the whole run (see
        // `testing/setup.js`), and this file is fast.
        warnHandler(message, _instance, trace) {
          if (message.startsWith("Failed to resolve component")) return;
          console.warn(`[Vue warn]: ${message}${trace}`);
        },
      },
    },
    props: { backendUrl: "/api/v1" },
    attachTo,
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
  replace.mockClear();
  for (const key of Object.keys(routeQuery)) delete routeQuery[key];
  // `markEnd` logs every timed interaction in a dev build, and mounting with
  // `?overlay=` opens the lightbox - the reload path - so each mount here emits
  // one. Real behaviour, nothing asserts it, and the same rpc argument applies.
  vi.spyOn(console, "debug").mockImplementation(() => {});
});

describe("closing the lightbox opened from the workflow library", () => {
  it("returns to the shelf when the reader closes it", () => {
    // `close` is emitted by the X, by Escape and by the backdrop, and carries no
    // payload - so this is the default arm of `closeLightbox`.
    Object.assign(routeQuery, { overlay: "812", from: "/workflows" });
    const wrapper = mountGrid();

    wrapper.vm.closeLightbox();

    expect(replace).toHaveBeenCalledWith({ path: "/workflows", query: {} });
  });

  it("ignores whatever the close emit carries", async () => {
    // `@close` is bound as a CALL. Bound bare, the emit's payload would land in
    // `returnToOrigin`: the day someone emits `close(reason)`, a falsy one
    // silently stops the return and a truthy one silently forces it, with
    // nothing red anywhere. Today's three emit sites are argument-free, so this
    // fires one that is not.
    Object.assign(routeQuery, { overlay: "812", from: "/workflows" });
    const wrapper = mountGrid();

    const lightbox = wrapper.findComponent({ name: "Lightbox" });
    expect(lightbox.exists(), "the lightbox is mounted by this grid").toBe(true);
    lightbox.vm.$emit("close", false);
    await wrapper.vm.$nextTick();

    expect(replace).toHaveBeenCalledWith({ path: "/workflows", query: {} });
  });

  it("stays on the grid when the grid closes it to show its own result", () => {
    // The Run popup closes the lightbox so the popup is not opened behind it.
    // (This was "use as input" and the rail run panel until #1407.) Leaving for
    // the shelf would be worse here than on the other such paths: the popup is
    // App.vue's, but the progress runner and the view context are this grid's
    // and `onUnmounted` closes the popup with them - so the jump would shut the
    // popup the reader had just opened.
    Object.assign(routeQuery, { overlay: "812", from: "/workflows" });
    const wrapper = mountGrid();

    wrapper.vm.runWorkflowOnPicture(812);

    // Still here - and `?from=` is spent, so the reader's NEXT close does not
    // jump either.
    expect(replace).toHaveBeenCalledWith({ query: {} });
  });

  it("stays put when ?from= names nothing the router has", () => {
    // Hand-edited or stale. The catch-all would redirect it to the home view,
    // so honouring it would close the lightbox onto All Pictures - the landing
    // this whole change exists to prevent.
    Object.assign(routeQuery, { overlay: "812", from: "/nonsense" });
    const wrapper = mountGrid();

    wrapper.vm.closeLightbox();

    expect(replace).toHaveBeenCalledWith({ query: {} });
  });

  it("keeps the rest of the query when there is nowhere to go back to", () => {
    // The shipped close, unchanged: no `?from=`, so only `?overlay=` goes.
    Object.assign(routeQuery, { overlay: "812", review: "board" });
    const wrapper = mountGrid();

    wrapper.vm.closeLightbox();

    expect(replace).toHaveBeenCalledWith({ query: { review: "board" } });
  });
});

// #2163: the lightbox opens inside the frame, and closing it lands on the
// picture it ended on - selected, and scrolled into view.
describe("closing the lightbox selects the picture it ended on", () => {
  let shown = null;
  const lightboxStub = {
    Lightbox: {
      name: "Lightbox",
      template: "<div></div>",
      methods: { currentPicture: () => shown },
    },
  };
  const ROWS = [
    { id: 1, stack_id: null },
    { id: 2, stack_id: 9 },
    { id: 3, stack_id: null },
  ];

  function gridShowing(rows) {
    const wrapper = mountGrid(lightboxStub);
    wrapper.vm.allGridImages = rows;
    wrapper.vm.lightboxOpen = true;
    return wrapper;
  }

  it("selects the picture on screen, not the one it was opened on", () => {
    const wrapper = gridShowing(ROWS);
    shown = { id: 3, stack_id: null };
    wrapper.vm.closeLightbox();
    expect(wrapper.vm.selectedImageIds).toEqual([3]);
    expect(wrapper.vm.cursorIdx).toBe(2);
  });

  it("selects a folded stack's card for one of its members", () => {
    const wrapper = gridShowing(ROWS);
    // Walked to in the filmstrip, where the stack was opened.
    shown = { id: 22, stack_id: 9 };
    wrapper.vm.closeLightbox();
    expect(wrapper.vm.selectedImageIds).toEqual([2]);
    expect(wrapper.vm.cursorIdx).toBe(1);
  });

  it("leaves the selection alone when the grid closes it for its own reasons", () => {
    // A delete, a restore, a reverse search: the result is what to show.
    const wrapper = gridShowing(ROWS);
    wrapper.vm.selectedImageIds = [1];
    shown = { id: 3, stack_id: null };
    wrapper.vm.closeLightbox(false);
    expect(wrapper.vm.selectedImageIds).toEqual([1]);
  });
});

// Closing the lightbox removes the element that had focus, and the browser
// drops focus to <body>: the keyboard then starts again from the top of the
// page. It goes back to the grid instead, on the tile of the picture the
// lightbox ended on, or the grid's own tab stop when there is none.
describe("closing the lightbox gives focus back to the grid", () => {
  let shown = null;
  // The real lightbox's root is `v-if="open"`, so its controls go with it.
  const lightboxStub = {
    Lightbox: {
      name: "Lightbox",
      props: ["open"],
      template:
        '<div><button v-if="open" class="lightbox-close">Close</button></div>',
      methods: { currentPicture: () => shown },
    },
  };
  // `idx` is the slot the grid keys its tiles by.
  const ROWS = [
    { id: 1, idx: 0, stack_id: null },
    { id: 2, idx: 1, stack_id: null },
    { id: 3, idx: 2, stack_id: null },
  ];
  let wrapper = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  async function gridWithFocusInLightbox() {
    wrapper = mountGrid(lightboxStub, { attachTo: document.body });
    await flushPromises();
    wrapper.vm.allGridImages = ROWS.map((row) => ({ ...row }));
    // jsdom lays nothing out, so the render window is set by hand, and the
    // scroller gets a viewport height so revealing a tile, which recomputes
    // the window from it, keeps the tiles drawn as a browser would.
    Object.defineProperty(wrapper.vm.$refs.scrollWrapper, "clientHeight", {
      configurable: true,
      value: 2000,
    });
    wrapper.vm.visibleStart = 0;
    wrapper.vm.visibleEnd = ROWS.length;
    wrapper.vm.lightboxOpen = true;
    await flushPromises();
    expect(document.querySelectorAll(".image-card")).toHaveLength(ROWS.length);
    const close = wrapper.find(".lightbox-close");
    expect(close.exists(), "the stub draws a control while open").toBe(true);
    close.element.focus();
    expect(document.activeElement).toBe(close.element);
    return wrapper;
  }

  it("lands on the tile of the picture it ended on", async () => {
    await gridWithFocusInLightbox();
    shown = { id: 3, stack_id: null };
    wrapper.vm.closeLightbox();
    await flushPromises();
    const active = document.activeElement;
    expect(active.classList).toContain("image-card");
    expect(active.classList).toContain("image-card-cursor");
    expect(active.getAttribute("aria-selected")).toBe("true");
    expect(wrapper.vm.cursorIdx).toBe(2);
  });

  it("lands on the grid's tab stop when the grid closes it for its own reasons", async () => {
    await gridWithFocusInLightbox();
    shown = { id: 3, stack_id: null };
    wrapper.vm.closeLightbox(false);
    await flushPromises();
    const active = document.activeElement;
    expect(active.classList).toContain("image-card");
    expect(active.getAttribute("tabindex")).toBe("0");
  });

  it("lands on the tile of the picture it ended on when the route closes it", async () => {
    Object.assign(routeQuery, { overlay: "812" });
    await gridWithFocusInLightbox();
    shown = { id: 3, stack_id: null };
    delete routeQuery.overlay;
    await flushPromises();
    expect(wrapper.vm.lightboxOpen).toBe(false);
    const active = document.activeElement;
    expect(active.classList).toContain("image-card-cursor");
    expect(wrapper.vm.cursorIdx).toBe(2);
  });

  it("leaves focus where the reader put it outside the lightbox", async () => {
    // Re-clicking the view in the sidebar closes the lightbox through the
    // route: focus is on that sidebar entry, and stays there.
    Object.assign(routeQuery, { overlay: "812" });
    await gridWithFocusInLightbox();
    const sidebarEntry = document.createElement("button");
    document.body.append(sidebarEntry);
    try {
      sidebarEntry.focus();
      shown = { id: 3, stack_id: null };
      delete routeQuery.overlay;
      await flushPromises();
      expect(wrapper.vm.lightboxOpen).toBe(false);
      expect(document.activeElement).toBe(sidebarEntry);
    } finally {
      sidebarEntry.remove();
    }
  });
});

// The height of a row is worked out from the columns until a row has been
// measured. The first jump after opening has to measure before it scrolls: an
// error of a few pixels per row is whole screens at the end of a long list.
describe("the first jump after opening", () => {
  const ROW_HEIGHT = 230.5;
  const VIEWPORT = 900;
  let shown = null;
  const lightboxStub = {
    Lightbox: {
      name: "Lightbox",
      props: ["open"],
      template:
        '<div><button v-if="open" class="lightbox-close">Close</button></div>',
      methods: { currentPicture: () => shown },
    },
  };
  let wrapper, scroller, rows, columns;

  function drawnHeight() {
    const cards = wrapper.findAll(".image-card");
    const spacers = [...cards[0].element.parentElement.children].filter(
      (el) => el.style.gridColumn === "1 / -1",
    );
    return spacers.reduce(
      (sum, el) => sum + parseFloat(el.style.height),
      Math.ceil(cards.length / columns) * ROW_HEIGHT,
    );
  }

  beforeEach(async () => {
    wrapper = mountGrid(lightboxStub, { attachTo: document.body });
    await flushPromises();
    rows = Array.from({ length: 4000 }, (_, idx) => ({
      id: idx + 1,
      idx,
      stack_id: null,
    }));
    wrapper.vm.allGridImages = rows;
    scroller = wrapper.vm.$refs.scrollWrapper;
    Object.defineProperty(scroller, "clientHeight", {
      configurable: true,
      value: VIEWPORT,
    });
    wrapper.vm.visibleStart = 0;
    wrapper.vm.visibleEnd = 40;
    await flushPromises();
    columns = useGridStore().columns;
    // jsdom lays nothing out, so the cards are given the places a browser
    // would, in rows taller than the columns foretell, and the scroller stops
    // at the end of what is drawn.
    let scrollTop = 0;
    Object.defineProperty(scroller, "scrollTop", {
      configurable: true,
      get: () => scrollTop,
      set: (top) => {
        scrollTop = Math.max(0, Math.min(top, drawnHeight() - VIEWPORT));
      },
    });
    const box = (top, height) => ({
      top,
      height,
      bottom: top + height,
      left: 0,
      right: 190,
      width: 190,
    });
    const real = Element.prototype.getBoundingClientRect;
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
      function () {
        if (this === scroller) return box(0, VIEWPORT);
        if (!this.classList?.contains("image-card")) return real.call(this);
        const idx = wrapper.vm.allGridImages.findIndex(
          (row) => String(row.id) === this.dataset.pictureId,
        );
        const row = Math.floor(idx / columns);
        return box(row * ROW_HEIGHT - scroller.scrollTop, 190);
      },
    );
    expect(wrapper.vm.rowHeight).toBeLessThan(ROW_HEIGHT);
  });

  afterEach(() => {
    vi.mocked(Element.prototype.getBoundingClientRect).mockRestore();
    wrapper.unmount();
  });

  it("keeps the selected picture at its height when the sort changes", async () => {
    wrapper.vm.selectedImageIds = [1];
    wrapper.vm.lastSelectedImageId = 1;
    const middle = rows.length / 2;
    await wrapper.vm.swapInNewSort(() => {
      wrapper.vm.allGridImages = [
        ...rows.slice(middle),
        ...rows.slice(0, middle),
      ].map((row, idx) => ({ ...row, idx }));
    });
    expect(scroller.scrollTop).toBe(Math.floor(middle / columns) * ROW_HEIGHT);
  });

  it("reaches the last row with End", async () => {
    wrapper.vm.onGlobalKeyPress("End", {});
    await flushPromises();
    expect(scroller.scrollTop).toBe(
      Math.ceil(rows.length / columns) * ROW_HEIGHT - VIEWPORT,
    );
  });

  it("gives focus to a picture far down that the lightbox ended on", async () => {
    wrapper.vm.lightboxOpen = true;
    await flushPromises();
    wrapper.find(".lightbox-close").element.focus();
    shown = { id: rows.length, stack_id: null };
    wrapper.vm.closeLightbox();
    await flushPromises();
    expect(document.activeElement.dataset.pictureId).toBe(String(rows.length));
  });
});

// #3321: re-clicking the view already showing (All Pictures, with the lightbox
// open or not) used to reset and refetch the whole grid, because the sidebar
// writes a fresh but identical id array and the view watcher compared it by
// reference. It also closed the lightbox through the route, which skipped the
// reveal above, so the reader landed nowhere near the picture they were on.
describe("re-clicking the view already showing", () => {
  let shown = null;
  const lightboxStub = {
    Lightbox: {
      name: "Lightbox",
      template: "<div></div>",
      methods: { currentPicture: () => shown },
    },
  };
  const ROWS = [
    { id: 1, stack_id: null },
    { id: 2, stack_id: null },
    { id: 3, stack_id: null },
  ];

  async function settledGrid() {
    const wrapper = mountGrid(lightboxStub);
    await flushPromises();
    wrapper.vm.allGridImages = ROWS.slice();
    wrapper.vm.selectedImageIds = [2];
    return wrapper;
  }

  // The view watcher resets the grid and starts the refetch in one body, so
  // the rows and the selection surviving means neither ran.
  it("does not reset or refetch for a fresh but identical set list", async () => {
    const wrapper = await settledGrid();
    useSelectionStore().selectedSetIds = [];
    await flushPromises();
    expect(wrapper.vm.allGridImages.map((img) => img.id)).toEqual([1, 2, 3]);
    expect(wrapper.vm.selectedImageIds).toEqual([2]);
  });

  it("still resets and refetches when the set list really changes", async () => {
    const wrapper = await settledGrid();
    useSelectionStore().selectedSetIds = [5];
    await flushPromises();
    expect(wrapper.vm.allGridImages).toEqual([]);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
  });

  it("still refetches when the people of the view change", async () => {
    // Nothing else in the watcher moves for this: it was only the fresh set
    // list that used to make a change of people refetch.
    const wrapper = await settledGrid();
    useSelectionStore().selectedCharacterIds = [4, 7];
    await flushPromises();
    expect(wrapper.vm.allGridImages).toEqual([]);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
  });

  it("selects the picture it ended on when the route closes the lightbox", async () => {
    Object.assign(routeQuery, { overlay: "812" });
    const wrapper = await settledGrid();
    wrapper.vm.lightboxOpen = true;
    shown = { id: 3, stack_id: null };
    delete routeQuery.overlay;
    await flushPromises();
    expect(wrapper.vm.lightboxOpen).toBe(false);
    expect(wrapper.vm.selectedImageIds).toEqual([3]);
    expect(wrapper.vm.cursorIdx).toBe(2);
  });

  it("reveals nothing when the same flush also changes the view", async () => {
    // Back/forward: the route moves first, and the store writes it causes land
    // in the same flush as the overlay watcher, which runs before the view
    // reset. The old rows must not be revealed into the new view.
    Object.assign(routeQuery, { overlay: "812" });
    const wrapper = await settledGrid();
    wrapper.vm.lightboxOpen = true;
    shown = { id: 3, stack_id: null };
    delete routeQuery.overlay;
    useSelectionStore().selectedSetIds = [5];
    await flushPromises();
    expect(wrapper.vm.lightboxOpen).toBe(false);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
    expect(wrapper.vm.cursorIdx).not.toBe(2);
  });
});

// Firefox and Safari refuse an address rewritten too often in a few seconds,
// and the router answers that refusal by loading the page again.
describe("the address while the lightbox steps from picture to picture", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  /** A lightbox opened on 1, stepped to 30 by a held arrow key. */
  function steppedGrid() {
    vi.useFakeTimers();
    const wrapper = mountGrid();
    wrapper.vm.openLightbox({ id: 1 });
    replace.mockClear();
    const lightbox = wrapper.findComponent({ name: "Lightbox" });
    for (let id = 2; id <= 30; id += 1) {
      lightbox.vm.$emit("show-picture", id);
      vi.advanceTimersByTime(33);
    }
    return wrapper;
  }

  it("writes the picture the reader stops on, once", () => {
    const wrapper = steppedGrid();
    expect(wrapper.vm.lightboxImageId).toBe(30);

    vi.advanceTimersByTime(1000);

    expect(replace.mock.calls).toEqual([[{ query: { overlay: "30" } }]]);
  });

  it("does not put the picture back after the lightbox closes", () => {
    const wrapper = steppedGrid();
    wrapper.vm.closeLightbox();

    vi.advanceTimersByTime(1000);

    expect(replace.mock.calls).toEqual([[{ query: {} }]]);
  });
});
