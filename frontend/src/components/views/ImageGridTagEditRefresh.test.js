// A tag added or removed in the rail (or pasted with Ctrl+V) no longer reloads
// the whole grid (#3332). The grid hears of it through the backend's
// origin-stamped tags_changed event, and refetches only when a tag filter can
// change what it shows: the filter strip's tags, or the hidden-tag filter.
// A descriptions_changed event asks once for the cards on screen it names, never
// for a bulk batch.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { ref } from "vue";

import { useFilterStore } from "../../stores/useFilterStore.js";
import { useSortStore } from "../../stores/useSortStore.js";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore.js";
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
    push: vi.fn(),
    replace: vi.fn(),
    currentRoute: ref({ query: {} }),
  }),
}));

import ImageGrid from "./ImageGrid.vue";

function mountGrid() {
  return mount(ImageGrid, {
    shallow: true,
    global: {
      config: {
        compilerOptions: { isCustomElement: (tag) => tag.startsWith("v-") },
      },
    },
    props: {
      backendUrl: "/api/v1",
      allPicturesId: "ALL",
      unassignedPicturesId: "UNASSIGNED",
      scrapheapPicturesId: "SCRAPHEAP",
      selectedCharacter: "ALL",
      selectedSet: null,
      selectedSetIds: [],
      projectViewMode: "global",
      selectedProjectId: null,
      selectedSort: "DATE",
      selectedDescending: true,
    },
  });
}

const gridQueries = () =>
  apiGet.mock.calls.filter(([url]) => {
    const value = String(url ?? "");
    return (
      value.includes("/pictures/count") || value.includes("/pictures/stream")
    );
  }).length;

// Mount, let the first load finish, then land one tag edit from this tab and
// run out the grid's debounce. Fake timers throughout, so no timer of one
// test fires inside the next.
async function gridQueriesAfterOwnTagEdit() {
  const wrapper = mountGrid();
  await vi.advanceTimersByTimeAsync(3000);
  apiGet.mockClear();
  useWsStore().wsTagUpdate = { key: 1, pictureIds: [7], external: false };
  await vi.advanceTimersByTimeAsync(1500);
  const count = gridQueries();
  wrapper.unmount();
  return count;
}

beforeEach(() => {
  setActivePinia(createPinia());
  for (const mock of [apiGet, apiPost, apiPatch, apiPut, apiDelete]) {
    mock.mockReset();
  }
  apiGet.mockResolvedValue({ data: { pictures: [], count: 0, total: 0 } });
  apiPost.mockResolvedValue({ data: [] });
  apiPatch.mockResolvedValue({ data: {} });
  vi.useFakeTimers();
});

afterEach(() => {
  vi.clearAllTimers();
  vi.useRealTimers();
});

describe("a tag edit from this tab", () => {
  it("does not reload an unfiltered grid", async () => {
    expect(await gridQueriesAfterOwnTagEdit()).toBe(0);
  });

  it("reloads the grid while the hidden-tag filter is on", async () => {
    const prefs = useUserPrefsStore();
    prefs.hiddenTags = ["nsfw"];
    prefs.applyTagFilter = true;
    expect(await gridQueriesAfterOwnTagEdit()).toBeGreaterThan(0);
  });

  it("does not reload when hidden tags are listed but the filter is off", async () => {
    useUserPrefsStore().hiddenTags = ["nsfw"];
    expect(await gridQueriesAfterOwnTagEdit()).toBe(0);
  });

  it("reloads the grid under a filter-strip tag", async () => {
    useFilterStore().tagFilter = ["beach"];
    expect(await gridQueriesAfterOwnTagEdit()).toBeGreaterThan(0);
  });
});

// A re-read of the grid (here the one a tag edit sets off under a tag filter)
// can drop pictures. The selection kept them, so the toolbar went on saying
// "2 selected" over pictures the grid no longer showed, even an empty grid.
// And the New pictures pill went on offering pictures the re-read had shown.
describe("a re-read that changes what the grid shows", () => {
  function serve(ids) {
    apiGet.mockImplementation((url) => {
      const value = String(url ?? "");
      if (value.includes("/pictures/count")) {
        return Promise.resolve({ data: { count: ids.length } });
      }
      if (value.includes("/pictures/stream")) {
        return Promise.resolve({
          data: {
            pictures: ids.map((id) => ({
              id,
              created_at: "2026-01-01T00:00:00Z",
            })),
          },
        });
      }
      return Promise.resolve({ data: { pictures: [], count: 0, total: 0 } });
    });
  }

  async function reReadShowing(wrapper, ids) {
    serve(ids);
    useWsStore().wsTagUpdate = { key: 1, pictureIds: [7], external: false };
    await vi.advanceTimersByTimeAsync(1500);
  }

  it("drops the selected pictures it no longer shows", async () => {
    useFilterStore().tagFilter = ["beach"];
    serve([7, 8, 9]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.selectedImageIds = [7, 9];

    await reReadShowing(wrapper, [8, 9]);

    expect(wrapper.vm.selectedImageIds).toEqual([9]);
    wrapper.unmount();
  });

  it("drops the whole selection when the grid is left empty", async () => {
    useFilterStore().tagFilter = ["beach"];
    serve([7, 8]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.selectedImageIds = [7, 8];

    await reReadShowing(wrapper, []);

    expect(wrapper.vm.allGridImages).toEqual([]);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
    wrapper.unmount();
  });

  it("counts a full reload that comes back empty as a finished load", async () => {
    serve([7, 8]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.selectedImageIds = [7, 8];

    serve([]);
    const result = await wrapper.vm.fetchAllGridImages({ force: true });

    expect(result?.success).toBe(true);
    expect(wrapper.vm.selectedImageIds).toEqual([]);
    wrapper.unmount();
  });

  it("takes the pictures it shows off the New pictures pill", async () => {
    useFilterStore().tagFilter = ["beach"];
    serve([7]);
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    const ws = useWsStore();
    ws.addPendingExternalImportIds([9, 10]);

    await reReadShowing(wrapper, [7, 9]);

    expect(ws.pendingExternalImportIds).toEqual([10]);
    wrapper.unmount();
  });
});

describe("a descriptions_changed event", () => {
  // Cards show no caption, but in an import this event is the first news an
  // open grid gets of the faces, the crop and the problem mark found before it.
  // They come with the thumbnail request, one for the named cards on screen.
  const range = (from, to) =>
    Array.from({ length: to - from }, (_, i) => from + i);

  async function openGrid(cards) {
    apiPost.mockImplementation((url, body) =>
      Promise.resolve({
        data: Object.fromEntries(
          (body?.ids ?? []).map((id) => [
            id,
            { thumbnail: `/t/${id}.webp?v=1`, faces: [{ id: `face-${id}` }] },
          ]),
        ),
      }),
    );
    const wrapper = mountGrid();
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.allGridImages = cards;
    await showFrom(wrapper, 0);
    return wrapper;
  }

  // Scroll so that slot `start` is on screen, and let its cards load.
  async function showFrom(wrapper, start) {
    wrapper.vm.visibleStart = start;
    wrapper.vm.visibleEnd = start + 40;
    await wrapper.vm.$nextTick();
    wrapper.vm.updateVisibleThumbnails();
    await vi.advanceTimersByTimeAsync(400);
  }

  const cards = (n) => range(0, n).map((idx) => ({ id: idx + 1, idx }));

  // The metadata reads and the thumbnail requests that `act` sends.
  async function requestsDuring(act) {
    apiGet.mockClear();
    apiPost.mockClear();
    await act();
    await vi.advanceTimersByTimeAsync(400);
    return {
      metadata: apiGet.mock.calls
        .map(([url]) => /^\/pictures\/(\d+)\/metadata/.exec(String(url ?? "")))
        .filter(Boolean)
        .map((match) => Number(match[1])),
      thumbnails: apiPost.mock.calls
        .filter(([url]) => url === "/pictures/thumbnails")
        .map(([, body]) => body.ids.map(Number)),
    };
  }

  let eventKey = 0;
  const describeEvent = (pictureIds) => async () => {
    useWsStore().wsDescriptionUpdate = { key: ++eventKey, pictureIds };
  };

  it.each([
    ["one card", [5]],
    ["two cards", [5, 6]],
    ["two cards far apart", [3, 38]],
    ["ten scattered cards", [1, 4, 9, 13, 14, 20, 25, 29, 33, 40]],
    ["a batch of cards", range(1, 33)],
  ])("asks once for %s on screen, and for no other", async (_, named) => {
    const wrapper = await openGrid(cards(200));
    const sent = await requestsDuring(describeEvent(named));

    expect(sent).toEqual({ metadata: [], thumbnails: [named] });
    wrapper.unmount();
  });

  it("asks again for a card it names while an answer is on its way", async () => {
    const wrapper = await openGrid(cards(200));
    const sent = await requestsDuring(async () => {
      let answer;
      apiPost.mockImplementationOnce(
        () => new Promise((resolve) => (answer = resolve)),
      );
      await describeEvent([8, 9, 10])();
      await vi.advanceTimersByTimeAsync(10);
      await describeEvent([9])();
      await vi.advanceTimersByTimeAsync(10);
      // Read before the second event, so without the face it is about.
      answer({ data: { 9: { thumbnail: "/t/9.webp?v=1", faces: [] } } });
    });

    expect(sent.thumbnails).toEqual([[8, 9, 10], [9]]);
    expect(wrapper.vm.allGridImages[8].faces).toEqual([{ id: "face-9" }]);
    wrapper.unmount();
  });

  it("puts the faces found since the last read on the card", async () => {
    const wrapper = await openGrid(cards(200));
    wrapper.vm.allGridImages[2].faces = [];
    await requestsDuring(describeEvent([3]));

    expect(wrapper.vm.allGridImages[2].faces).toEqual([{ id: "face-3" }]);
    wrapper.unmount();
  });

  it("changes the named cards only, and none between them", async () => {
    const wrapper = await openGrid(cards(200));
    const facesAt = () =>
      [2, 19, 37].map((idx) => wrapper.vm.allGridImages[idx].faces);
    for (const idx of [2, 19, 37]) wrapper.vm.allGridImages[idx].faces = [];
    await requestsDuring(describeEvent([3, 38]));

    expect(facesAt()).toEqual([[{ id: "face-3" }], [], [{ id: "face-38" }]]);
    wrapper.unmount();
  });

  it("leaves a card off screen until it is scrolled to", async () => {
    const wrapper = await openGrid(cards(400));
    await showFrom(wrapper, 300);
    await showFrom(wrapper, 0);

    const sent = await requestsDuring(describeEvent([311]));
    expect(sent).toEqual({ metadata: [], thumbnails: [] });

    const back = await requestsDuring(() => showFrom(wrapper, 300));
    expect(back.thumbnails.flat()).toContain(311);
    wrapper.unmount();
  });

  // The value these sorts print on a card comes with the card's own read only.
  it.each([
    "SMART_SCORE",
    "TEXT_CONTENT",
    "TAG_UNCERTAINTY",
    "ANOMALY_TAG_UNCERTAINTY",
  ])("reads each card it names when sorted by %s", async (sort) => {
    const wrapper = await openGrid(cards(200));
    useSortStore().selectedSort = sort;
    await vi.advanceTimersByTimeAsync(3000);
    wrapper.vm.allGridImages = cards(200);
    const sent = await requestsDuring(describeEvent([1, 2, 3]));

    expect(sent.metadata).toEqual([1, 2, 3]);
    wrapper.unmount();
  });

  it("reads a card that holds a caption, so the old one does not stay", async () => {
    const [first, second, ...rest] = cards(200);
    const wrapper = await openGrid([
      first,
      { ...second, description: "an old caption" },
      ...rest,
    ]);
    const sent = await requestsDuring(describeEvent([1, 2, 3]));

    expect(sent.metadata).toEqual([2]);
    wrapper.unmount();
  });

  it("asks for no other card when it names that one again", async () => {
    const [first, second, ...rest] = cards(200);
    const held = { ...second, description: "a caption" };
    const wrapper = await openGrid([first, held, ...rest]);

    for (let event = 0; event < 3; event += 1) {
      const sent = await requestsDuring(describeEvent([2]));
      expect(sent).toEqual({ metadata: [2], thumbnails: [[2]] });
    }
    wrapper.unmount();
  });

  it("asks for nothing when it names more than fifty", async () => {
    const wrapper = await openGrid(cards(200));
    const sent = await requestsDuring(describeEvent(range(1, 52)));

    expect(sent).toEqual({ metadata: [], thumbnails: [] });
    wrapper.unmount();
  });
});
