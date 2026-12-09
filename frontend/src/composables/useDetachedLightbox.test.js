import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { defineComponent, nextTick, ref } from "vue";
import { mount } from "@vue/test-utils";
import { useDetachedLightbox } from "./useDetachedLightbox";
import { useLightboxWindowStore } from "../stores/useLightboxWindowStore";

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

function mountMain({ answered = true, picture = null } = {}) {
  const selectedImageIds = ref([]);
  const openOnDisplay = vi.fn();
  const deps = {
    route: { path: "/", query: {} },
    router: { resolve: () => ({ href: "/?window=lightbox" }), push: vi.fn() },
    lightboxOpen: ref(Boolean(picture)),
    lightboxRef: ref(
      picture
        ? {
            currentPicture: () => picture,
            handoffState: () => ({ tab: "info" }),
          }
        : null,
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
  vi.spyOn(store, "show").mockImplementation((location) => {
    openOnDisplay(location.query.overlay);
    return true;
  });
  const fromDisplay2 = (message) =>
    store.receive({ ...message, pair: store.pairId });
  if (answered) fromDisplay2({ type: "here", id: 10 });
  return { wrapper, api, store, selectedImageIds, openOnDisplay, fromDisplay2 };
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
