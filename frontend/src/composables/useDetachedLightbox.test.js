import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, effectScope, nextTick, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { useDetachedLightbox } from "./useDetachedLightbox";
import { usePaintSelection } from "./usePaintSelection";
import { useFilterStore } from "../stores/useFilterStore";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";
import { useSearchStore } from "../stores/useSearchStore";
import { useSelectionStore } from "../stores/useSelectionStore";
import { useSortStore } from "../stores/useSortStore";

// The main window's grid side: the shared cursor between the grid and the
// Lightbox window on display 2.

class QuietChannel {
  constructor() {
    this.posted = [];
  }
  postMessage(message) {
    this.posted.push(message);
  }
}

// Cards in the grid. 30 is a folded stack's cover; 31 is a member of it.
const COVER = 30;
const MEMBER = 31;

function mountMain({ answered = true, picture = null, lightbox = null } = {}) {
  const selectedImageIds = ref([]);
  const openOnDisplay = vi.fn();
  const deps = {
    route: { path: "/", query: {} },
    router: {
      resolve: vi.fn(() => ({ href: "/?window=lightbox" })),
      push: vi.fn(),
      beforeEach: vi.fn(() => () => {}),
    },
    lightboxOpen: ref(Boolean(picture || lightbox)),
    lightboxRef: ref(
      lightbox ??
        (picture
          ? {
              currentPicture: () => picture,
              handoffState: () => ({ tab: "info" }),
            }
          : null),
    ),
    selectedImageIds,
    sidebarStore: { lightboxRailOpen: true },
    noticeStore: { error: vi.fn() },
    openLightbox: vi.fn(),
    closeLightbox: vi.fn(),
    // The grid's own: a stack member selects its cover; a picture the grid
    // does not hold selects nothing.
    selectAndRevealPicture: ({ id }) => {
      const card = Number(id) === MEMBER ? COVER : Number(id);
      if (![10, 20, COVER].includes(card)) return;
      selectedImageIds.value = [card];
    },
    runGridAction: vi.fn(),
  };
  let api = null;
  const wrapper = mount(
    defineComponent({
      setup() {
        api = useDetachedLightbox(deps);
        return () => null;
      },
    }),
  );
  const store = useLightboxWindowStore();
  const show = vi.spyOn(store, "show").mockImplementation((location) => {
    openOnDisplay(location.query.overlay);
    return true;
  });
  const fromDisplay2 = (message) =>
    store.receive({ ...message, pair: store.pairId });
  if (answered) fromDisplay2({ type: "here", id: 10 });
  return {
    wrapper,
    api,
    store,
    deps,
    show,
    selectedImageIds,
    openOnDisplay,
    fromDisplay2,
  };
}

/** The `?listing=` a display-2 location carries, read back. */
function carriedListing(show) {
  const [location] = show.mock.lastCall;
  return location.query.listing ? JSON.parse(location.query.listing) : {};
}

beforeEach(() => {
  vi.stubGlobal("BroadcastChannel", QuietChannel);
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "/");
  setActivePinia(createPinia());
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the shared cursor, main window", () => {
  it("selects what display 2 shows, without sending it back", async () => {
    const { selectedImageIds, openOnDisplay, fromDisplay2 } = mountMain();
    fromDisplay2({ type: "here", id: 20 });
    await nextTick();
    expect(selectedImageIds.value).toEqual([20]);
    expect(openOnDisplay).not.toHaveBeenCalled();
  });

  it("selects a stack member's cover and keeps display 2 on the member", async () => {
    const { store, selectedImageIds, openOnDisplay, fromDisplay2 } =
      mountMain();
    fromDisplay2({ type: "here", id: MEMBER });
    await nextTick();
    expect(selectedImageIds.value).toEqual([COVER]);
    expect(store.shownId).toBe(MEMBER);
    expect(openOnDisplay).not.toHaveBeenCalled();
  });

  it("sends a later click on that cover to display 2", async () => {
    const { selectedImageIds, openOnDisplay, fromDisplay2 } = mountMain();
    fromDisplay2({ type: "here", id: MEMBER });
    await nextTick();
    selectedImageIds.value = [20];
    await nextTick();
    selectedImageIds.value = [COVER];
    await nextTick();
    expect(openOnDisplay).toHaveBeenLastCalledWith(String(COVER));
  });

  it("swallows no click when display 2 shows a picture this grid lacks", async () => {
    const { selectedImageIds, openOnDisplay, fromDisplay2 } = mountMain();
    selectedImageIds.value = [20];
    await nextTick();
    openOnDisplay.mockClear();
    // Not in this grid: nothing is selected, so nothing is recorded.
    fromDisplay2({ type: "here", id: 99 });
    await nextTick();
    expect(openOnDisplay).not.toHaveBeenCalled();
    // The reader clicks the card that was already selected.
    selectedImageIds.value = [20];
    await nextTick();
    expect(openOnDisplay).toHaveBeenLastCalledWith("20");
  });

  it("detaching a stack member leaves display 2 on the member", async () => {
    vi.spyOn(window, "open").mockReturnValue({ closed: false });
    const { api, store, selectedImageIds, openOnDisplay, fromDisplay2 } =
      mountMain({ answered: false, picture: { id: MEMBER } });
    api.detach();
    await nextTick();
    // The grid selects the stack's cover; the new window has not answered.
    expect(selectedImageIds.value).toEqual([COVER]);
    expect(store.detached).toBe(true);
    // It answers on the member, and nothing sends the cover after it.
    fromDisplay2({ type: "here", id: MEMBER });
    await nextTick();
    expect(store.shownId).toBe(MEMBER);
    expect(openOnDisplay).not.toHaveBeenCalled();
  });
});

describe("the filmstrip lists what the main grid lists (#3886)", () => {
  it("opening display 2 carries the grid's filters, search and sort", async () => {
    const { deps, show, selectedImageIds } = mountMain();
    useFilterStore().unscoredOnlyFilter = true;
    useSearchStore().searchQuery = "harbour";
    useSortStore().selectedSort = "DATE";
    useSortStore().selectedDescending = false;
    selectedImageIds.value = [20];
    await nextTick();
    expect(carriedListing(show)).toEqual({
      searchQuery: "harbour",
      selectedSort: "DATE",
      selectedDescending: false,
      unscoredOnlyFilter: true,
    });
    // The detached window's URL carries it too: that window starts from it.
    const resolved = deps.router.resolve.mock.lastCall[0];
    expect(JSON.parse(resolved.query.listing).unscoredOnlyFilter).toBe(true);
  });

  it("carries nothing extra while every filter is off", async () => {
    const { show, selectedImageIds } = mountMain();
    selectedImageIds.value = [20];
    await nextTick();
    expect(show.mock.lastCall[0].query).toEqual({ overlay: "20" });
  });

  it("sends display 2's picture again when a filter changes", async () => {
    const { show } = mountMain();
    useFilterStore().tagFilter = ["boat"];
    await nextTick();
    expect(show.mock.lastCall[0].query.overlay).toBe("10");
    expect(carriedListing(show)).toEqual({ tagFilter: ["boat"] });
  });

  it.each([
    ["find similar", { imageSearchPictureIds: [10, 20] }],
    ["find this person", { faceSearchFaceId: 7 }],
    [
      "suggest for a person",
      { suggestPerson: { id: 9, name: "Ada", threshold: 0.4, min: 2 } },
    ],
    ["suggest for a set", { suggestSet: { id: 5, name: "Beach" } }],
  ])("%s on the main grid reaches display 2", async (_name, search) => {
    const { show } = mountMain();
    Object.assign(useSearchStore(), search);
    await nextTick();
    expect(show.mock.lastCall[0].query.overlay).toBe("10");
    expect(carriedListing(show)).toEqual(search);

    // Display 2 starts on it.
    const { listing } = show.mock.lastCall[0].query;
    setActivePinia(createPinia());
    window.history.replaceState(
      null,
      "",
      `/?overlay=10&window=lightbox&pair=p&listing=${encodeURIComponent(listing)}`,
    );
    mountMain({ answered: false });
    expect(useSearchStore()).toMatchObject(search);
  });

  it("ending a picture search sends display 2 the plain listing", async () => {
    const { show } = mountMain();
    useSearchStore().suggestSet = { id: 5, name: "Beach" };
    await nextTick();
    useSearchStore().clearPictureSearches();
    await nextTick();
    expect(show).toHaveBeenCalledTimes(2);
    expect(carriedListing(show)).toEqual({});
  });

  it("sends a change made while display 2 reloads once it answers", async () => {
    const { show, fromDisplay2 } = mountMain();
    // Display 2 is loading the last listing: it is gone until it answers.
    fromDisplay2({ type: "gone", reload: true });
    useFilterStore().tagFilter = ["boat"];
    await nextTick();
    expect(show).not.toHaveBeenCalled();
    fromDisplay2({ type: "here", id: 10 });
    await nextTick();
    expect(show.mock.lastCall[0].query.overlay).toBe("10");
    expect(carriedListing(show)).toEqual({ tagFilter: ["boat"] });
  });

  it("sends a filter set on another workspace once the grid is back", async () => {
    const first = mountMain();
    // Models or Workflows opens: the grid is unmounted, display 2 stays up.
    first.wrapper.unmount();
    useFilterStore().comfyuiLoraFilter = ["boat-lora"];
    const { show } = mountMain({ answered: false });
    await nextTick();
    expect(show).toHaveBeenCalledTimes(1);
    expect(show.mock.lastCall[0].query.overlay).toBe("10");
    expect(carriedListing(show)).toEqual({ comfyuiLoraFilter: ["boat-lora"] });
  });

  it("sends nothing when no Lightbox window is up", async () => {
    const { store, show } = mountMain({ answered: false });
    useFilterStore().tagFilter = ["boat"];
    await nextTick();
    expect(store.live).toBe(false);
    expect(show).not.toHaveBeenCalled();
  });

  it("the detached window starts on the listing its URL carries", async () => {
    const listing = {
      searchQuery: "harbour",
      textMatchesOnly: true,
      selectedSort: "DATE",
      unscoredOnlyFilter: true,
      faceClusterFilter: { cluster: 2, threshold: 0.5, label: "Cluster 2" },
    };
    window.history.replaceState(
      null,
      "",
      `/character/7?overlay=10&window=lightbox&pair=p&listing=${encodeURIComponent(JSON.stringify(listing))}`,
    );
    // App.vue's route sync has set the person before the grid sets up.
    useSelectionStore().selectedCharacter = "7";
    mountMain({ answered: false });
    await nextTick();
    const filters = useFilterStore();
    expect(filters.unscoredOnlyFilter).toBe(true);
    expect(filters.faceClusterFilter).toEqual(listing.faceClusterFilter);
    expect(useSearchStore().searchQuery).toBe("harbour");
    expect(useSearchStore().textMatchesOnly).toBe(true);
    expect(useSortStore().selectedSort).toBe("DATE");
  });

  it("both windows sort Random with the same seed", async () => {
    const main = mountMain();
    const sort = useSortStore();
    sort.selectedSort = "RANDOM";
    sort.randomSeed = 4242;
    await nextTick();
    const listing = main.show.mock.lastCall[0].query.listing;
    expect(JSON.parse(listing)).toEqual({
      selectedSort: "RANDOM",
      randomSeed: 4242,
    });
    main.wrapper.unmount();

    // The detached window, on the URL it was sent. Picking Random there
    // draws a seed of its own first.
    window.history.replaceState(
      null,
      "",
      `/?overlay=10&window=lightbox&pair=p&listing=${encodeURIComponent(listing)}`,
    );
    setActivePinia(createPinia());
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    mountMain({ answered: false });
    await nextTick();
    expect(useSortStore().selectedSort).toBe("RANDOM");
    expect(useSortStore().randomSeed).toBe(4242);
  });

  it("Shuffle in the main window reaches display 2", async () => {
    const { show } = mountMain();
    useSortStore().selectedSort = "RANDOM";
    await nextTick();
    const before = carriedListing(show).randomSeed;
    vi.spyOn(Math, "random").mockReturnValueOnce(0.25);
    useSortStore().reshuffleRandom();
    await nextTick();
    expect(show.mock.lastCall[0].query.overlay).toBe("10");
    expect(carriedListing(show).randomSeed).toBe(2 ** 29);
    expect(carriedListing(show).randomSeed).not.toBe(before);
  });

  it("a new listing keeps display 2's tab and typed Edit instruction", async () => {
    window.history.replaceState(
      null,
      "",
      "/?overlay=10&window=lightbox&pair=p",
    );
    const before = mountMain({
      answered: false,
      lightbox: {
        currentPicture: () => ({ id: 10 }),
        handoffState: () => ({ tab: "edit", instruction: "make it blue" }),
      },
    });
    const reloadTo = vi
      .spyOn(before.store, "reloadTo")
      .mockImplementation(() => {});
    const listing = JSON.stringify({ tagFilter: ["boat"] });
    before.fromDisplay2({
      type: "show",
      location: { path: "/", query: { overlay: "10", listing } },
      href: `/?overlay=10&listing=${encodeURIComponent(listing)}`,
    });
    expect(reloadTo).toHaveBeenCalled();
    before.wrapper.unmount();

    // The reloaded window: its Lightbox comes up on the same picture.
    setActivePinia(createPinia());
    const restoreHandoff = vi.fn();
    const after = mountMain({ answered: false });
    after.deps.lightboxRef.value = {
      currentPicture: () => ({ id: 10 }),
      restoreHandoff,
    };
    await flushPromises();
    expect(restoreHandoff).toHaveBeenCalledWith(
      expect.objectContaining({ tab: "edit", instruction: "make it blue" }),
    );
  });

  it("a new listing keeps display 2's unapplied selection and crop frame", async () => {
    window.history.replaceState(
      null,
      "",
      "/?overlay=10&window=lightbox&pair=p",
    );
    // No picture id: the mask preview, which is not under test, is not asked for.
    const paintFor = () =>
      effectScope().run(() =>
        usePaintSelection({
          pictureId: ref(null),
          dims: ref({ naturalWidth: 2000, naturalHeight: 1000 }),
        }),
      );
    const drawn = paintFor();
    drawn.setTool("rect");
    drawn.begin({ x: 0.2, y: 0.1 });
    drawn.move({ x: 0.6, y: 0.5 });
    drawn.end();
    drawn.setTool("crop");
    drawn.setCropBox([0.1, 0.1, 0.5, 0.5]);
    const before = mountMain({
      answered: false,
      lightbox: {
        currentPicture: () => ({ id: 10 }),
        handoffState: () => ({ tab: "edit", instruction: "" }),
        editDraft: () => drawn.draftState(),
      },
    });
    vi.spyOn(before.store, "reloadTo").mockImplementation(() => {});
    const listing = JSON.stringify({ tagFilter: ["boat"] });
    before.fromDisplay2({
      type: "show",
      location: { path: "/", query: { overlay: "10", listing } },
      href: `/?overlay=10&listing=${encodeURIComponent(listing)}`,
    });
    before.wrapper.unmount();

    setActivePinia(createPinia());
    const restoreHandoff = vi.fn();
    const after = mountMain({ answered: false });
    after.deps.lightboxRef.value = {
      currentPicture: () => ({ id: 10 }),
      restoreHandoff,
    };
    await flushPromises();
    const shown = paintFor();
    shown.restoreDraft(restoreHandoff.mock.lastCall[0].editDraft);
    expect(shown.steps.value).toEqual([
      { tool: "rect", mode: "new", box: [0.2, 0.1, 0.4, 0.4] },
    ]);
    expect(shown.cropBox.value).toEqual([0.1, 0.1, 0.5, 0.5]);
    expect(shown.tool.value).toBe("crop");
  });
});
