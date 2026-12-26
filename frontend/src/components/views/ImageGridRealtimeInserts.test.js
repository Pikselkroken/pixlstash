// Pictures the realtime path slots into the grid (`insertGridImagesById`, the
// add events of other tabs and the "New pictures" pill) or reads again in
// place, checked on the wire.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";

import { useFilterStore } from "../../stores/useFilterStore.js";
import { useGridStore } from "../../stores/useGridStore.js";
import { useSearchStore } from "../../stores/useSearchStore.js";
import { useSelectionStore } from "../../stores/useSelectionStore.js";
import { useWsStore } from "../../stores/useWsStore.js";

const { dedupStoreMock } = vi.hoisted(() => ({
  dedupStoreMock: { scan: { status: "idle" } },
}));
vi.mock("../../stores/useDedupStore.js", () => ({
  useDedupStore: () => dedupStoreMock,
}));

// One seam for every network call: all `src/api/*` modules go through this
// axios instance, so reading its GETs reads the grid's actual queries.
const apiGet = vi.fn();
const apiPost = vi.fn();
const apiPatch = vi.fn();
const apiPut = vi.fn();
const apiDelete = vi.fn();

vi.mock("../../utils/apiClient", async () => {
  const { ref: makeRef, computed: makeComputed } = await import("vue");
  const isAuthenticated = makeRef(true);
  const sessionContext = makeRef({ scope: "ALL" });
  return {
    apiClient: {
      get: (...args) => apiGet(...args),
      post: (...args) => apiPost(...args),
      patch: (...args) => apiPatch(...args),
      put: (...args) => apiPut(...args),
      delete: (...args) => apiDelete(...args),
    },
    activateShareToken: vi.fn(),
    onSessionReset: () => () => {},
    appendShareToken: (url) => url,
    checkLoginStatus: vi.fn(),
    checkSession: vi.fn(),
    isAuthenticated,
    isReadOnly: makeComputed(() => false),
    login: vi.fn(),
    logout: vi.fn(),
    sessionContext,
    setRequestClientId: vi.fn(),
    API_BASE_URL: "/api/v1",
  };
});

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

vi.mock("vue-router", () => ({
  useRoute: () => ({ query: {}, params: {}, path: "/", name: "grid" }),
  useRouter: () => ({
    push: vi.fn(() => Promise.resolve()),
    replace: vi.fn(() => Promise.resolve()),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

const ALL_PICTURES_ID = "ALL";

function mountGrid({ stubs = {} } = {}) {
  return mount(ImageGrid, {
    shallow: true,
    global: {
      stubs,
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: {
      backendUrl: "/api/v1",
      allPicturesId: ALL_PICTURES_ID,
      unassignedPicturesId: "UNASSIGNED",
      scrapheapPicturesId: "SCRAPHEAP",
      selectedCharacter: ALL_PICTURES_ID,
      selectedSet: null,
      selectedSetIds: [],
      projectViewMode: "global",
      selectedProjectId: null,
      selectedSort: "DATE",
      selectedDescending: true,
    },
  });
}

const settle = async (wrapper) => {
  await wrapper.vm.$nextTick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await wrapper.vm.$nextTick();
};

beforeEach(() => {
  setActivePinia(createPinia());
  for (const mock of [apiGet, apiPost, apiPatch, apiPut, apiDelete]) {
    mock.mockReset();
  }
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: [] });
  apiPatch.mockResolvedValue({ data: {} });
});

describe("a picture the realtime path inserts", () => {
  it("is not slotted into a text search's results: the search runs again", async () => {
    const wrapper = mountGrid();
    useSearchStore().searchQuery = "beach";
    await settle(wrapper);
    apiGet.mockClear();

    vi.useFakeTimers();
    try {
      // The pill's click comes later than the grid's 1.2 s window in which a
      // read of the same view is skipped.
      vi.setSystemTime(Date.now() + 2000);
      await wrapper.vm.insertGridImagesById([300]);
      await vi.advanceTimersByTimeAsync(1000);
    } finally {
      vi.useRealTimers();
    }
    await settle(wrapper);

    const urls = apiGet.mock.calls.map(([url]) => String(url ?? ""));
    expect(urls.some((url) => url.includes("id=300"))).toBe(false);
    expect(
      urls.some((url) => url.startsWith("/pictures/search?query=beach")),
    ).toBe(true);
    wrapper.unmount();
  });

  it("is dropped when a search starts while its row is read", async () => {
    let answerRow;
    apiGet.mockImplementation((url) =>
      String(url).includes("id=300")
        ? new Promise((resolve) => {
            answerRow = resolve;
          })
        : Promise.resolve({ data: { pictures: [], count: 0, total: 0 } }),
    );
    const wrapper = mountGrid();
    await settle(wrapper);

    const inserting = wrapper.vm.insertGridImagesById([300]);
    await settle(wrapper);
    useSearchStore().searchQuery = "beach";
    await settle(wrapper);
    answerRow({ data: [{ id: 300, created_at: "2026-01-01T00:00:00Z" }] });
    await inserting;
    await settle(wrapper);

    expect(wrapper.vm.allGridImages.map((img) => String(img?.id))).not.toContain(
      "300",
    );
    wrapper.unmount();
  });

  it("is dropped when it is removed while its row is read", async () => {
    // A picture comes back to the Scrapheap and is restored before the
    // Scrapheap view's read of it answers: the restore's removal ran first,
    // so the late row must not put the card back.
    let answerRow;
    apiGet.mockImplementation((url) =>
      String(url).includes("id=300")
        ? new Promise((resolve) => {
            answerRow = resolve;
          })
        : Promise.resolve({ data: { pictures: [], count: 0, total: 0 } }),
    );
    const wrapper = mountGrid();
    await settle(wrapper);

    const inserting = wrapper.vm.insertGridImagesById([300], {
      highlight: false,
    });
    await settle(wrapper);
    wrapper.vm.removeImagesById([300]);
    answerRow({ data: [{ id: 300, created_at: "2026-01-01T00:00:00Z" }] });
    await inserting;
    await settle(wrapper);

    expect(wrapper.vm.allGridImages.map((img) => String(img?.id))).not.toContain(
      "300",
    );
    wrapper.unmount();
  });
});

describe("a card the realtime path reads again", () => {
  // A caption run sends a description event per picture, and the grid's rows
  // can move while that picture's metadata read is out.
  const shown = (wrapper) =>
    wrapper.vm.allGridImages.map((img) => String(img?.id));

  async function describeWhileRemoving(removedId) {
    let answerMetadata;
    apiGet.mockImplementation((url) => {
      const u = String(url ?? "");
      if (u.startsWith("/pictures/102/metadata")) {
        return new Promise((resolve) => {
          answerMetadata = resolve;
        });
      }
      if (u.includes("id=101")) {
        return Promise.resolve({
          data: [{ id: 101 }, { id: 102 }, { id: 103 }],
        });
      }
      return Promise.resolve({ data: { pictures: [], count: 0, total: 0 } });
    });
    const wrapper = mountGrid();
    await settle(wrapper);
    await wrapper.vm.insertGridImagesById([101, 102, 103]);
    await settle(wrapper);
    // With no sort chosen the grid is newest id first.
    expect(shown(wrapper)).toEqual(["103", "102", "101"]);

    useWsStore().wsDescriptionUpdate = { key: 1, pictureIds: [102] };
    await settle(wrapper);
    wrapper.vm.removeImagesById([removedId]);
    answerMetadata({ data: { id: 102, description: "a beach" } });
    await settle(wrapper);
    return wrapper;
  }

  it("lands on its own card when a card above it leaves during the read", async () => {
    const wrapper = await describeWhileRemoving(103);
    expect(shown(wrapper)).toEqual(["102", "101"]);
    expect(wrapper.vm.allGridImages[0].description).toBe("a beach");
    wrapper.unmount();
  });

  it("is dropped when its own card leaves during the read", async () => {
    const wrapper = await describeWhileRemoving(102);
    expect(shown(wrapper)).toEqual(["103", "101"]);
    wrapper.unmount();
  });
});

describe("a picture the realtime path inserts into a filtered view", () => {
  // The id read goes through the view's own listing, which applies `id=`
  // alongside every filter, so a picture the view does not show comes back
  // empty and is not inserted (#3010).
  function answerIdRead(rows) {
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("id=300")
          ? { data: rows }
          : { data: { pictures: [], count: 0, total: 0 } },
      ),
    );
  }
  const idRead = () =>
    new URLSearchParams(
      String(
        apiGet.mock.calls
          .map(([url]) => String(url ?? ""))
          .find((url) => url.includes("id=300")),
      ).split("?")[1],
    );
  const shown = (wrapper) =>
    wrapper.vm.allGridImages.map((img) => String(img?.id));

  it("asks the view's listing, with the person and the filter strip", async () => {
    answerIdRead([]);
    useSelectionStore().selectedCharacter = "7";
    useFilterStore().tagFilter = ["beach"];
    const wrapper = mountGrid();
    await settle(wrapper);

    await wrapper.vm.insertGridImagesById([300]);
    await settle(wrapper);

    const read = idRead();
    expect(read.get("character_id")).toBe("7");
    expect(read.getAll("tag")).toEqual(["beach"]);
    expect(read.getAll("id")).toEqual(["300"]);
    expect(read.getAll("fields")).toEqual(["grid"]);
    expect(shown(wrapper)).not.toContain("300");
    wrapper.unmount();
  });

  it("asks the Scrapheap's listing in the Scrapheap", async () => {
    answerIdRead([]);
    useSelectionStore().selectedCharacter = "SCRAPHEAP";
    const wrapper = mountGrid();
    await settle(wrapper);

    await wrapper.vm.insertGridImagesById([300]);
    await settle(wrapper);

    expect(idRead().get("only_deleted")).toBe("true");
    wrapper.unmount();
  });

  it("still inserts a picture the view's listing returns", async () => {
    answerIdRead([{ id: 300, created_at: "2026-01-01T00:00:00Z" }]);
    useSelectionStore().selectedCharacter = "7";
    const wrapper = mountGrid();
    await settle(wrapper);

    await wrapper.vm.insertGridImagesById([300]);
    await settle(wrapper);

    expect(shown(wrapper)).toContain("300");
    wrapper.unmount();
  });
});

describe("the New pictures pill", () => {
  it("offers to refresh a search's results rather than promise the pictures", async () => {
    // Its click runs the search again, which may not match them.
    const wrapper = mountGrid({
      stubs: { AppButton: { template: "<button><slot /></button>" } },
    });
    useSearchStore().searchQuery = "beach";
    useWsStore().addPendingExternalImportIds([300, 301]);
    await settle(wrapper);

    const pill = wrapper.find('[data-testid="pending-imports-pill"]');
    expect(pill.text().replace(/\s+/g, " ")).toBe(
      "2 pictures added - Refresh results",
    );
    wrapper.unmount();
  });

  it("reloads the view when the grid already shows a picture it holds", async () => {
    // A load running when the import arrived can show it while the pill still
    // holds it, and the insert skips a picture the grid shows: only a reload
    // places it after a later change, such as the smart score it is sorted by.
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("id=300")
          ? { data: [{ id: 300, created_at: "2026-01-01T00:00:00Z" }] }
          : { data: { pictures: [], count: 0, total: 0 } },
      ),
    );
    const wrapper = mountGrid({
      stubs: { AppButton: { template: "<button><slot /></button>" } },
    });
    await settle(wrapper);
    await wrapper.vm.insertGridImagesById([300]);
    useWsStore().addPendingExternalImportIds([300, 301]);
    await settle(wrapper);

    await wrapper.find('[data-testid="pending-imports-pill"]').trigger("click");

    expect(wrapper.emitted("load-sort-changed")).toHaveLength(1);
    expect(wrapper.emitted("load-pending-imports")).toBeUndefined();
    wrapper.unmount();
  });

  it("loads the new pictures when the grid shows none of them", async () => {
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).includes("id=200")
          ? { data: [{ id: 200, created_at: "2026-01-01T00:00:00Z" }] }
          : { data: { pictures: [], count: 0, total: 0 } },
      ),
    );
    const wrapper = mountGrid({
      stubs: { AppButton: { template: "<button><slot /></button>" } },
    });
    await settle(wrapper);
    await wrapper.vm.insertGridImagesById([200]);
    useWsStore().addPendingExternalImportIds([300, 301]);
    await settle(wrapper);

    await wrapper.find('[data-testid="pending-imports-pill"]').trigger("click");

    expect(wrapper.emitted("load-pending-imports")).toHaveLength(1);
    expect(wrapper.emitted("load-sort-changed")).toBeUndefined();
    wrapper.unmount();
  });
});

describe("the View changed externally pill", () => {
  it("does not flash a picture it brings back as new", async () => {
    // A picture restored from the Scrapheap in another tab raises this pill;
    // one that is new to the results (an import) still flashes, including an
    // import that is in both pills.
    let rows = [{ id: 1 }, { id: 2 }];
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).startsWith("/pictures/search")
          ? { data: rows }
          : { data: { pictures: [], count: 0, total: 0 } },
      ),
    );
    const wrapper = mountGrid({
      stubs: { AppButton: { template: "<button><slot /></button>" } },
    });
    useSearchStore().searchQuery = "beach";
    await settle(wrapper);
    rows = [{ id: 1 }, { id: 2 }, { id: 3 }, { id: 4 }, { id: 5 }];
    useWsStore().addSortChangedExternalIds([3, 5]);
    useWsStore().addPendingExternalImportIds([5]);
    await settle(wrapper);

    vi.useFakeTimers();
    try {
      vi.setSystemTime(Date.now() + 2000);
      await wrapper.find('[data-testid="sort-changed-pill"]').trigger("click");
      expect(wrapper.emitted("load-sort-changed")).toHaveLength(1);
      // What the click's handler, `loadSortChangedExternal`, then does.
      useWsStore().clearSortChangedExternalIds();
      useGridStore().wsUpdateKey = Date.now();
      useGridStore().refreshGridVersion();
      await vi.advanceTimersByTimeAsync(1000);
    } finally {
      vi.useRealTimers();
    }
    await settle(wrapper);

    const flashing = wrapper
      .findAll(".thumbnail-card")
      .map((card) => card.classes().includes("thumbnail-card-new"));
    expect(flashing).toEqual([false, false, false, true, true]);
    wrapper.unmount();
  });
});

describe("the re-read after missed updates", () => {
  it("reads a scrolled grid's view again", async () => {
    const wrapper = mountGrid();
    await settle(wrapper);
    // Past half a row, where a live update's reload is skipped.
    wrapper.vm.gridEl.scrollTop = 5000;
    apiGet.mockClear();

    vi.useFakeTimers();
    try {
      vi.setSystemTime(Date.now() + 2000);
      wrapper.vm.refetchInPlace();
      await vi.advanceTimersByTimeAsync(1000);
    } finally {
      vi.useRealTimers();
    }
    await settle(wrapper);

    // The listing's first request is its count of stack leaders.
    const urls = apiGet.mock.calls.map(([url]) => String(url ?? ""));
    expect(
      urls.some((url) => url.startsWith("/pictures/count?stack_leaders_only")),
    ).toBe(true);
    wrapper.unmount();
  });
});

describe("the end of an upload", () => {
  // A server that lists `pictures`; an upload adds to them.
  let pictures;
  const range = (from, to) =>
    Array.from({ length: to - from + 1 }, (_, i) => ({ id: from + i }));

  async function mountWith(initial) {
    pictures = initial;
    apiGet.mockImplementation(async (url) => {
      const path = String(url ?? "");
      if (path.startsWith("/pictures/count")) {
        return { data: { count: pictures.length } };
      }
      if (path.startsWith("/pictures/stream")) {
        const offset = Number(/offset=(\d+)/.exec(path)[1]);
        return { data: { pictures: pictures.slice(offset) } };
      }
      return { data: { pictures: [], count: 0, total: 0 } };
    });
    const wrapper = mountGrid();
    await vi.waitFor(() =>
      expect(wrapper.findAll(".thumbnail-card")).toHaveLength(initial.length),
    );
    return wrapper;
  }

  async function finishUpload(wrapper, added) {
    const importer = wrapper.findComponent({ name: "ImageImporter" });
    importer.vm.$emit("import-started");
    pictures = [...added, ...pictures];
    importer.vm.$emit("import-finished", {
      importedCount: added.length,
      results: [],
    });
    await vi.waitFor(() =>
      expect(wrapper.vm.allGridImages).toHaveLength(pictures.length),
    );
    await settle(wrapper);
  }

  it("keeps the selection and shows the new pictures", async () => {
    const wrapper = await mountWith(range(1, 3));
    const cards = wrapper.findAll(".thumbnail-card");
    await cards[0].trigger("click");
    await cards[2].trigger("click", { ctrlKey: true });
    expect(wrapper.vm.$.setupState.selectedImageIds).toEqual([1, 3]);

    await finishUpload(wrapper, range(10, 11));

    expect(wrapper.vm.$.setupState.selectedImageIds).toEqual([1, 3]);
    expect(wrapper.vm.$.setupState.lastSelectedImageId).toBe(3);
    expect(wrapper.vm.allGridImages.map((img) => img.id)).toEqual([
      10, 11, 1, 2, 3,
    ]);
    wrapper.unmount();
  });

  it("fills the screen when a few pictures become many", async () => {
    const wrapper = await mountWith(range(1, 3));
    useGridStore().columns = 40;
    Object.defineProperty(wrapper.vm.gridEl, "clientHeight", { value: 4000 });

    await finishUpload(wrapper, range(10, 500));

    // More than the hundred or so kept ready past the three on screen.
    expect(wrapper.findAll(".thumbnail-card").length).toBeGreaterThan(200);
    wrapper.unmount();
  });
});

describe("a refresh the open lightbox holds back", () => {
  it("reads the Scrapheap's listing once the lightbox closes, not before", async () => {
    const picture = { id: 101, created_at: "2026-01-01T00:00:00Z" };
    useSelectionStore().selectedCharacter = "SCRAPHEAP";
    const wrapper = mountGrid();
    await settle(wrapper);
    wrapper.vm.openLightbox(picture);
    await settle(wrapper);
    expect(wrapper.vm.isLightboxOpen()).toBe(true);
    apiGet.mockClear();
    const listingReads = () =>
      apiGet.mock.calls
        .map(([url]) => String(url ?? ""))
        .filter((url) => url.includes("only_deleted=true"));

    vi.useFakeTimers();
    try {
      vi.setSystemTime(Date.now() + 2000);
      wrapper.vm.markLightboxDeferredRefresh();
      await vi.advanceTimersByTimeAsync(1000);
      expect(listingReads()).toEqual([]);

      wrapper.vm.closeLightbox();
      await vi.advanceTimersByTimeAsync(1000);
    } finally {
      vi.useRealTimers();
    }
    await settle(wrapper);

    expect(wrapper.vm.isLightboxOpen()).toBe(false);
    expect(listingReads()).not.toEqual([]);
    wrapper.unmount();
  });
});

describe("a closed stack's deck edges", () => {
  it("sit beside the picture's box and before it, never inside it", async () => {
    // Inside the picture's box the edges are clipped by a cropped cover, so
    // they can only paint over the cover (the reported bug) or vanish behind
    // it. Before it, in the card's padding, DOM order puts them behind the
    // cover and the padding gives them room to peek out.
    apiGet.mockImplementation((url) =>
      Promise.resolve(
        String(url).startsWith("/pictures/search")
          ? {
              data: [
                { id: 1, stack_id: 7, stack_position: 0, stack_count: 5 },
                { id: 2 },
              ],
            }
          : { data: { pictures: [], count: 0, total: 0 } },
      ),
    );
    const wrapper = mountGrid();
    useSearchStore().searchQuery = "beach";
    await settle(wrapper);

    expect(wrapper.findAll(".thumbnail-card")).toHaveLength(2);
    const edges = wrapper.findAll(".thumbnail-stack-edges");
    expect(edges, "only the stack's cover draws deck edges").toHaveLength(1);
    const holder = edges[0].element;
    expect(holder.parentElement.classList.contains("thumbnail-card")).toBe(
      true,
    );
    expect(
      holder.nextElementSibling?.classList.contains("thumbnail-container"),
    ).toBe(true);
    expect(
      wrapper.find(".thumbnail-container .thumbnail-stack-edges").exists(),
    ).toBe(false);
    wrapper.unmount();
  });
});
