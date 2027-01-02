// The grid's rail as the selection's inspector (#2161): one head row that
// names the view, the one picture or the count; the tile's own rating strip;
// and sections whose collapsed state outlives the selection.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref, watch } from "vue";

const getPictureStats = vi.fn();
const getPictureMetadata = vi.fn();
const listPictureFaces = vi.fn();
const openPictureLocation = vi.fn();
vi.mock("../../api/pictures", () => ({
  getPictureStats: (...args) => getPictureStats(...args),
  getPictureMetadata: (...args) => getPictureMetadata(...args),
  listPictureFaces: (...args) => listPictureFaces(...args),
  openPictureLocation: (...args) => openPictureLocation(...args),
  pictureThumbnailUrl: (id) => `/thumbs/${id}.webp`,
  resetPicturesTags: vi.fn(async () => ({})),
}));
// A picture with no recipe unless a test says otherwise: the read answers 200
// with `no_prompt_chunk` for a picture that was not generated.
const getPictureRecipe = vi.fn();
vi.mock("../../api/comfyui", () => ({
  getPictureRecipe: (...args) => getPictureRecipe(...args),
}));
vi.mock("../../api/config", () => ({ getUserConfig: vi.fn(async () => ({})) }));
vi.mock("../../api/users", () => ({ getPenalisedTags: vi.fn(async () => ({})) }));
vi.mock("../../api/taggers", () => ({ listTaggers: vi.fn(async () => ({})) }));
const bulkFetchTags = vi.fn(async () => []);
// As the server answers when every listed picture lacked the tag.
const bulkAddTag = vi.fn(async (ids) => ({
  count: ids.length,
  picture_ids: ids,
  skipped_locked: [],
}));
vi.mock("../../api/tags", () => ({
  bulkFetchTags: (...args) => bulkFetchTags(...args),
  bulkAddTag: (...args) => bulkAddTag(...args),
  listTags: vi.fn(async () => []),
  listTagPredictions: vi.fn(async () => ({ tag_predictions: [], meta: {} })),
  addPictureTag: vi.fn(),
  removePictureTag: vi.fn(),
  confirmTagPrediction: vi.fn(),
  rejectTagPrediction: vi.fn(),
  bulkRemoveTag: vi.fn(),
  fetchTagSummary: vi.fn(),
}));
// As the server answers for a library with no tag groups.
vi.mock("../../api/tagGroups", () => ({
  getTagGroups: vi.fn(async () => ({
    groups: [],
    tags: {},
    ungrouped_count: 0,
    all_count: 0,
  })),
}));

import FoldList from "../widgets/FoldList.vue";
import RailPicture from "./RailPicture.vue";
import RailTags from "./RailTags.vue";
import StatsSidebar from "./StatsSidebar.vue";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useFilterStore } from "../../stores/useFilterStore";
import { useTagGroupsStore } from "../../stores/useTagGroupsStore";
import { useEntityNamesStore } from "../../stores/useEntityNamesStore";
import { SCRAPHEAP_PICTURES_ID } from "../../stores/useViewStore";
import { useSelectionTags } from "../../composables/useSelectionTags";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useRunDialogStore } from "../../stores/useRunDialogStore";
import { useWsStore } from "../../stores/useWsStore";
import { foldSection, resetFoldSections } from "../../composables/useFoldSections";
import { useSectionCollapse } from "../../composables/useSectionCollapse";
import { sessionContext } from "../../utils/apiClient";
import { fitWords, pictureTitle } from "../../composables/useRailPicture";
import {
  bulkRemoveTag,
  confirmTagPrediction,
  fetchTagSummary,
  listTagPredictions,
} from "../../api/tags";

enableAutoUnmount(afterEach);

// The lightbox's panels and the face picker are their own suites' business;
// here they only have to be there.
const STUBS = {
  "v-icon": true,
  "v-progress-circular": true,
  Tooltip: { props: ["text"], template: '<span class="tip" :data-text="text" />' },
  StatsHistogram: true,
  LightboxDescriptionPanel: true,
  AddToEntityControl: true,
  TasksPanel: true,
  LightboxRecipePanel: {
    props: ["recipe", "pictureId", "canGenerateVariants", "comfyuiConfigured"],
    emits: ["run", "use-as-input"],
    template: '<div class="recipe-stub" :data-summary="recipe?.summary" />',
  },
};

const CARDS = {
  7: { id: 7, score: 3, favourite: false, width: 800, height: 600 },
  8: { id: 8, score: 3, favourite: true, width: 800, height: 600 },
  9: { id: 9, score: 1, favourite: false, width: 800, height: 600 },
};

const DETAILS = {
  7: {
    id: 7,
    description: "A woman with red hair walking in the rain, neon behind her.",
    original_file_name: "IMG_2291.jpg",
    file_path: "2026/10/a1.jpg",
    created_at: "2026-10-12T21:14:00Z",
    tags: [],
  },
  8: {
    id: 8,
    description: null,
    original_file_name: "a8f3c1e9.png",
    created_at: "2026-10-12T21:14:00Z",
    tags: [],
  },
};

async function flush() {
  for (let i = 0; i < 4; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

function mountRail(props = {}, options = {}) {
  return mount(StatsSidebar, {
    props: {
      viewName: "All Pictures",
      pictures: [],
      ...props,
    },
    global: { stubs: STUBS },
    ...options,
  });
}

/** Select these pictures as the grid would, with their cards handed in. */
async function select(wrapper, ids) {
  useSelectionStore().selectedImageIds = ids;
  await wrapper.setProps({ pictures: ids.map((id) => CARDS[id]) });
  await flush();
}

/** Select several, then wait out RailTags' 250 ms settle and the read. */
async function selectAndRead(wrapper, ids) {
  await select(wrapper, ids);
  await new Promise((resolve) => setTimeout(resolve, 260));
  await flush();
}

const title = (wrapper) => wrapper.find('[data-testid="rail-title"]').text();

beforeEach(() => {
  setActivePinia(createPinia());
  window.localStorage.clear();
  resetFoldSections();
  useSidebarStore().statsOpen = true;
  getPictureStats.mockReset().mockResolvedValue({
    total: 111,
    tagged: 109,
    untagged: 2,
    total_tags: 1987,
    avg_tags_per_image: 17.9,
    top_tags: [],
  });
  getPictureMetadata
    .mockReset()
    .mockImplementation(async (id) => DETAILS[id] ?? { id, tags: [] });
  listPictureFaces.mockReset().mockResolvedValue([]);
  getPictureRecipe
    .mockReset()
    .mockResolvedValue({ reason: "no_prompt_chunk", available: false });
});

describe("the rail's head row", () => {
  it("names the view and shows its stats while nothing is selected", async () => {
    const wrapper = mountRail();
    await flush();
    expect(title(wrapper)).toBe("All Pictures");
    expect(wrapper.find(".rail-clear").exists()).toBe(false);
    const tiles = wrapper.findAll(".stats-tile").map((t) => t.text());
    expect(tiles).toEqual(["111Pictures", "1,987Tags", "17.9Tags / picture"]);
    expect(
      wrapper.findAll("button.inspector-tab").map((t) => t.text()),
    ).toEqual(["Tags", "Pictures"]);
  });

  it("names one picture by its description, never by its file name", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    // The first sentence, without its article; the whole is the tip.
    expect(title(wrapper)).toBe(
      "Woman with red hair walking in the rain, neon behind her",
    );
    expect(
      wrapper.find('[data-testid="rail-title"] .tip').attributes("data-text"),
    ).toBe(DETAILS[7].description);
    // The file name is in the File section instead.
    expect(wrapper.find(".rail-picture__props").text()).toContain(
      "IMG_2291.jpg",
    );
    expect(wrapper.findAll("button.inspector-tab")).toHaveLength(0);
  });

  // The server rates no deleted picture: its stars show the rating only.
  it("offers no rating on one picture in the Scrapheap", async () => {
    const ratingTips = (w) =>
      w
        .findAll(".rail-picture__strip .tip")
        .filter((t) => t.attributes("data-text")?.startsWith("Set rating"));
    const library = mountRail();
    await select(library, [7]);
    expect(ratingTips(library)).toHaveLength(5);
    library.unmount();

    useSelectionStore().selectedCharacter = String(SCRAPHEAP_PICTURES_ID);
    const heap = mountRail();
    await select(heap, [7]);
    expect(heap.find(".rail-picture__strip").exists()).toBe(true);
    expect(ratingTips(heap)).toHaveLength(0);
  });

  it("falls back to who and when, not the file name, without a description", async () => {
    listPictureFaces.mockResolvedValue([
      { id: 1, frame_index: 0, bbox: [0, 0, 10, 10], character_id: 4 },
    ]);
    useEntityNamesStore().mergeCharacterNames([{ id: 4, name: "Aria" }]);
    const wrapper = mountRail();
    await select(wrapper, [8]);
    expect(title(wrapper)).toMatch(/^Aria · \S/);
    expect(title(wrapper)).not.toContain("a8f3c1e9");
  });

  it("shows no file name while the picture's details are still being read", async () => {
    let answer;
    getPictureMetadata.mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const wrapper = mountRail();
    await select(wrapper, [8]);
    expect(title(wrapper)).toBe("");
    answer(DETAILS[8]);
    await flush();
    expect(title(wrapper)).not.toBe("");
    expect(title(wrapper)).not.toContain("a8f3c1e9");
  });

  it("counts several and clears them", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7, 8, 9]);
    expect(title(wrapper)).toBe("3 pictures selected");
    await wrapper.find(".rail-clear").trigger("click");
    expect(useSelectionStore().selectedImageIds).toEqual([]);
    await flush();
    expect(title(wrapper)).toBe("All Pictures");
  });

  it("ends in a close button, with or without a selection", async () => {
    const wrapper = mountRail();
    await flush();
    let buttons = wrapper.findAll(".inspector-head button");
    expect(buttons.map((b) => b.classes("rail-close"))).toEqual([false, true]);
    expect(buttons.at(0).classes()).toContain("rail-refresh");
    await select(wrapper, [7, 8, 9]);
    buttons = wrapper.findAll(".inspector-head button");
    expect(buttons.at(-1).classes()).toContain("rail-close");
    expect(buttons.at(-2).classes()).toContain("rail-clear");
    // The refresh button reads the view's stats, which a selection replaces.
    expect(wrapper.find(".rail-refresh").exists()).toBe(false);
  });

  it("reads the view's stats again from the refresh button after a failed read", async () => {
    getPictureStats.mockRejectedValueOnce(
      new Error("timeout of 60000ms exceeded"),
    );
    const wrapper = mountRail();
    await flush();
    expect(wrapper.find(".stats-error__message").text()).toBe(
      "Failed to load stats",
    );
    await wrapper.find(".rail-refresh").trigger("click");
    await flush();
    expect(wrapper.find(".stats-error").exists()).toBe(false);
    expect(wrapper.findAll(".stats-tile").map((tile) => tile.text())).toEqual([
      "111Pictures",
      "1,987Tags",
      "17.9Tags / picture",
    ]);
  });

  it("reads the view's stats again from the failed read's own Look again", async () => {
    getPictureStats.mockRejectedValueOnce(
      new Error("timeout of 60000ms exceeded"),
    );
    const wrapper = mountRail();
    await flush();
    await wrapper.find(".stats-error button").trigger("click");
    await flush();
    expect(wrapper.find(".stats-error").exists()).toBe(false);
    expect(wrapper.findAll(".stats-tile")).toHaveLength(3);
  });

  it("hands focus to the head's refresh button from the failed read's Look again", async () => {
    getPictureStats.mockRejectedValueOnce(
      new Error("timeout of 60000ms exceeded"),
    );
    const wrapper = mountRail({}, { attachTo: document.body });
    await flush();
    const lookAgain = wrapper.find(".stats-error button");
    lookAgain.element.focus();
    await lookAgain.trigger("click");
    await flush();
    expect(document.activeElement).toBe(wrapper.find(".rail-refresh").element);
  });

  it("reads no open section when the refresh button's stats read fails", async () => {
    const wrapper = mountRail();
    await flush();
    await wrapper
      .findAll(".inspector-tab")
      .find((tab) => tab.text() === "Pictures")
      .trigger("click");
    await flush();
    getPictureStats
      .mockClear()
      .mockRejectedValueOnce(new Error("timeout of 60000ms exceeded"));
    await wrapper.find(".rail-refresh").trigger("click");
    await flush();
    expect(wrapper.find(".stats-error").exists()).toBe(true);
    // The stats read alone: the Pictures tab's read waits for one that answers.
    expect(getPictureStats.mock.calls.map(([, options]) => options)).toEqual([
      undefined,
    ]);
  });

  it("reads the open sections once when a view change supersedes a refresh", async () => {
    const wrapper = mountRail();
    await flush();
    await wrapper
      .findAll(".inspector-tab")
      .find((tab) => tab.text() === "Pictures")
      .trigger("click");
    await flush();
    const statsAnswers = [];
    const answer = await getPictureStats.getMockImplementation()();
    getPictureStats
      .mockClear()
      .mockImplementation((qs, options) =>
        options
          ? Promise.resolve({})
          : new Promise((resolve) => statsAnswers.push(resolve)),
      );
    await wrapper.find(".rail-refresh").trigger("click");
    useFilterStore().favouriteOnlyFilter = true;
    await flush();
    // The refresh's read answers after the view's has begun, while the panel
    // still shows the earlier stats: the view's read owns what comes next.
    statsAnswers[0](answer);
    await flush();
    statsAnswers[1](answer);
    await flush();
    expect(getPictureStats.mock.calls.map(([, options]) => options)).toEqual([
      undefined,
      undefined,
      { include: "picture" },
    ]);
  });

  it("closes the rail, keeps the selection and focuses the grid's toggle", async () => {
    // The lightbox's toggle comes first, so a first-match query would win it.
    document.body.innerHTML = `
      <span class="lightbox-topbar-sidebar-toggle">
        <button class="tb-stats-btn" id="lightbox-toggle"></button>
      </span>
      <button class="tb-stats-btn" id="grid-toggle"></button>
      <div id="rail"></div>`;
    const wrapper = mountRail({}, { attachTo: "#rail" });
    await select(wrapper, [7, 8, 9]);
    await wrapper.find(".rail-close").trigger("click");
    await flush();
    expect(useSidebarStore().statsOpen).toBe(false);
    expect(useSelectionStore().selectedImageIds).toEqual([7, 8, 9]);
    expect(document.activeElement?.id).toBe("grid-toggle");
    wrapper.unmount();
    document.body.innerHTML = "";
  });
});

describe("the view's stats", () => {
  const tiles = (wrapper) =>
    wrapper.findAll(".stats-tile").map((t) => t.text());

  it("are read only while the rail is open, once for the view it opens on", async () => {
    const sidebar = useSidebarStore();
    sidebar.statsOpen = false;
    mountRail();
    await flush();
    useFilterStore().favouriteOnlyFilter = true;
    await flush();
    expect(getPictureStats).not.toHaveBeenCalled();
    sidebar.statsOpen = true;
    await flush();
    expect(getPictureStats.mock.calls.map(([qs]) => qs)).toEqual([
      "favourite=1",
    ]);
  });

  it("count one face cluster of the person, as the grid shows", async () => {
    useSelectionStore().selectedCharacter = "5";
    useFilterStore().faceClusterFilter = {
      cluster: 2,
      threshold: 0.6,
      label: "Cluster 2",
    };
    mountRail();
    await flush();
    expect(getPictureStats.mock.calls.map(([qs]) => qs)).toEqual([
      "character_id=5&face_cluster=2&face_cluster_threshold=0.6",
    ]);
  });

  it("keep a newer answer when an older read fails after it started", async () => {
    let failOlder;
    let answerNewer;
    getPictureStats
      .mockImplementationOnce(
        () => new Promise((_, reject) => (failOlder = reject)),
      )
      .mockImplementationOnce(
        () => new Promise((resolve) => (answerNewer = resolve)),
      );
    const wrapper = mountRail();
    await flush();
    // A view change while the first read is out: a second read starts.
    useFilterStore().favouriteOnlyFilter = true;
    await flush();
    failOlder(new Error("timeout of 60000ms exceeded"));
    await flush();
    answerNewer({
      total: 111,
      tagged: 109,
      untagged: 2,
      total_tags: 1987,
      avg_tags_per_image: 17.9,
      top_tags: [],
    });
    await flush();
    expect(wrapper.find(".stats-error").exists()).toBe(false);
    expect(tiles(wrapper)).toEqual([
      "111Pictures",
      "1,987Tags",
      "17.9Tags / picture",
    ]);
  });
});

describe("a refresh's section read", () => {
  const coocSection = () =>
    useSectionCollapse("cooccurrences", { scope: "rail" });
  beforeEach(() => {
    coocSection().value = false;
  });
  afterEach(() => {
    coocSection().value = true;
  });

  it("is dropped when it answers after a newer view's", async () => {
    const statsRead = getPictureStats.getMockImplementation();
    const coocAnswers = [];
    getPictureStats.mockImplementation((qs, options) =>
      options
        ? new Promise((resolve) => coocAnswers.push(resolve))
        : statsRead(),
    );
    const pairs = (a, b) => ({
      top_cooccurrences: [{ tags: [a, b], count: 2 }],
    });
    const wrapper = mountRail();
    await flush();
    coocAnswers[0](pairs("hat", "coat"));
    await flush();
    await wrapper.find(".rail-refresh").trigger("click");
    await flush();
    useFilterStore().favouriteOnlyFilter = true;
    await flush();
    expect(coocAnswers).toHaveLength(3);
    coocAnswers[2](pairs("new", "view"));
    await flush();
    coocAnswers[1](pairs("old", "view"));
    await flush();
    expect(wrapper.findAll(".cooc-tags").map((t) => t.text())).toEqual([
      "new + view",
    ]);
  });
});

describe("a chosen confidence tag", () => {
  const confSection = () =>
    useSectionCollapse("tagConfidence", { scope: "rail" });
  const HAT = [{ label: "80%", count: 4 }];
  const confHistogram = (wrapper) =>
    wrapper
      .findAllComponents({ name: "StatsHistogram" })
      .find((h) => h.props("ariaLabel") === "Tag confidence distribution")
      .props("buckets");
  let statsRead;
  // The stats read answers through `stats`; the section reads at once.
  function answerReads(stats) {
    getPictureStats.mockImplementation((qs, options) => {
      if (!options) return stats();
      if (options.confidence_tag === "hat") {
        return Promise.resolve({ confidence_histogram: HAT });
      }
      if (options.include === "conf") {
        return Promise.resolve({
          confidence_histogram: [],
          regular_tags: ["hat"],
        });
      }
      return Promise.resolve({});
    });
  }

  // The tag select is the activator of its Tooltip.
  const TOOLTIP_WITH_ACTIVATOR = {
    props: ["text"],
    template: '<span><slot name="activator" :props="{}" /></span>',
  };

  async function mountWithHatChosen() {
    const wrapper = mountRail(
      {},
      { global: { stubs: { ...STUBS, Tooltip: TOOLTIP_WITH_ACTIVATOR } } },
    );
    await flush();
    await wrapper.find(".conf-tag-select").setValue("hat");
    await flush();
    expect(confHistogram(wrapper)).toEqual(HAT);
    return wrapper;
  }

  beforeEach(() => {
    confSection().value = false;
    statsRead = getPictureStats.getMockImplementation();
    answerReads(statsRead);
  });
  afterEach(() => {
    confSection().value = true;
  });

  it("charts the tag picked last when an earlier tag's read answers after it", async () => {
    const tagAnswers = {};
    getPictureStats.mockImplementation((qs, options) => {
      if (!options) return statsRead();
      if (options.confidence_tag) {
        return new Promise((resolve) => {
          tagAnswers[options.confidence_tag] = resolve;
        });
      }
      if (options.include === "conf") {
        return Promise.resolve({
          confidence_histogram: [],
          regular_tags: ["cat", "dog"],
        });
      }
      return Promise.resolve({});
    });
    const wrapper = mountRail(
      {},
      { global: { stubs: { ...STUBS, Tooltip: TOOLTIP_WITH_ACTIVATOR } } },
    );
    await flush();
    const picker = wrapper.find(".conf-tag-select");
    await picker.setValue("dog");
    await picker.setValue("cat");
    const CAT = [{ label: "80%", count: 4 }];
    tagAnswers.cat({ confidence_histogram: CAT });
    await flush();
    tagAnswers.dog({ confidence_histogram: [{ label: "80%", count: 9 }] });
    await flush();
    expect(confHistogram(wrapper)).toEqual(CAT);
  });

  it("keeps its spinner until the tag picked last has answered", async () => {
    const tagAnswers = {};
    getPictureStats.mockImplementation((qs, options) => {
      if (!options) return statsRead();
      if (options.confidence_tag) {
        return new Promise((resolve) => {
          tagAnswers[options.confidence_tag] = resolve;
        });
      }
      return Promise.resolve({
        confidence_histogram: [],
        regular_tags: ["cat", "dog"],
      });
    });
    const wrapper = mountRail(
      {},
      { global: { stubs: { ...STUBS, Tooltip: TOOLTIP_WITH_ACTIVATOR } } },
    );
    await flush();
    const picker = wrapper.find(".conf-tag-select");
    await picker.setValue("dog");
    await picker.setValue("cat");
    tagAnswers.dog({ confidence_histogram: [] });
    await flush();
    expect(wrapper.find(".conf-tag-spinner").exists()).toBe(true);
    tagAnswers.cat({ confidence_histogram: [] });
    await flush();
    expect(wrapper.find(".conf-tag-spinner").exists()).toBe(false);

    await picker.setValue("dog");
    await picker.findAll("option")[0].setSelected();
    tagAnswers.dog({ confidence_histogram: [] });
    await flush();
    expect(wrapper.find(".conf-tag-spinner").exists()).toBe(false);
  });

  it("is read again by Look again after the view's read failed", async () => {
    const wrapper = await mountWithHatChosen();
    getPictureStats.mockRejectedValueOnce(
      new Error("timeout of 60000ms exceeded"),
    );
    useFilterStore().favouriteOnlyFilter = true;
    await flush();
    await wrapper.find(".stats-error button").trigger("click");
    await flush();
    expect(wrapper.find(".conf-tag-select").element.value).toBe("hat");
    expect(confHistogram(wrapper)).toEqual(HAT);
  });

  it("is read again when a tag change's refresh supersedes the view's read", async () => {
    const wrapper = await mountWithHatChosen();
    const answer = await statsRead();
    const statsAnswers = [];
    answerReads(() => new Promise((resolve) => statsAnswers.push(resolve)));
    useFilterStore().favouriteOnlyFilter = true;
    await flush();
    vi.useFakeTimers();
    try {
      useWsStore().wsTagUpdate = { key: 1, pictureIds: [7] };
      await vi.advanceTimersByTimeAsync(2000);
    } finally {
      vi.useRealTimers();
    }
    expect(statsAnswers).toHaveLength(2);
    statsAnswers[0](answer);
    await flush();
    statsAnswers[1](answer);
    await flush();
    expect(wrapper.find(".conf-tag-select").element.value).toBe("hat");
    expect(confHistogram(wrapper)).toEqual(HAT);
  });
});

describe("the head's title and the description", () => {
  const selectText = vi.fn();
  const DescriptionStub = {
    props: ["highlight"],
    template: '<div class="desc-stub" :data-highlight="highlight" />',
    methods: { selectText },
  };
  const mountWithDescription = () =>
    mountRail({}, { global: { stubs: { ...STUBS, LightboxDescriptionPanel: DescriptionStub } } });
  const highlight = (wrapper) =>
    wrapper.find(".desc-stub").attributes("data-highlight");

  it("pointing at the title marks its words, and a click selects them", async () => {
    selectText.mockReset();
    const wrapper = mountWithDescription();
    await select(wrapper, [7]);
    const quote = wrapper.find(".rail-title__quote");
    expect(highlight(wrapper)).toBe("");
    await quote.trigger("mouseenter");
    expect(highlight(wrapper)).toBe(
      "Woman with red hair walking in the rain, neon behind her",
    );
    await quote.trigger("mouseleave");
    expect(highlight(wrapper)).toBe("");
    await quote.trigger("click");
    expect(selectText).toHaveBeenCalledWith(
      "Woman with red hair walking in the rain, neon behind her",
    );
  });

  it("a title that is not the description's words is plain text", async () => {
    const wrapper = mountWithDescription();
    await select(wrapper, [8]);
    expect(wrapper.find(".rail-title__quote").exists()).toBe(false);
  });

  it("keeping the stored description reads the picture again", async () => {
    const wrapper = mountWithDescription();
    await select(wrapper, [7]);
    const reads = getPictureMetadata.mock.calls.length;
    getPictureMetadata.mockImplementationOnce(async () => ({
      ...DETAILS[7],
      description: "Newest text from another tab.",
    }));

    wrapper.findComponent(DescriptionStub).vm.$emit("reread-description", 7);
    await flush();

    expect(getPictureMetadata.mock.calls.length).toBe(reads + 1);
    expect(title(wrapper)).toBe("Newest text from another tab");
  });
});

describe("a picture whose details cannot be read", () => {
  const DescriptionStub = {
    props: ["image", "readFailed"],
    emits: ["retry-read"],
    template: '<div class="desc-stub" />',
  };
  const mountWithDescription = () =>
    mountRail({}, { global: { stubs: { ...STUBS, LightboxDescriptionPanel: DescriptionStub } } });
  const panel = (wrapper) => wrapper.findComponent(DescriptionStub);
  let warn;
  beforeEach(() => {
    warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  });
  afterEach(() => warn.mockRestore());

  it("tells the description panel, and Try again reads them again", async () => {
    getPictureMetadata.mockRejectedValueOnce(new Error("503"));
    const wrapper = mountWithDescription();
    await select(wrapper, [7]);
    expect(panel(wrapper).props("readFailed")).toBe(true);

    // The panel ends its retry when the state it is told changes, so a second
    // failure has to pass through "not failed" first.
    let fail;
    getPictureMetadata.mockImplementationOnce(
      () => new Promise((_, reject) => (fail = reject)),
    );
    panel(wrapper).vm.$emit("retry-read");
    await flush();
    expect(panel(wrapper).props("readFailed")).toBe(false);
    fail(new Error("503"));
    await flush();
    expect(panel(wrapper).props("readFailed")).toBe(true);

    panel(wrapper).vm.$emit("retry-read");
    await flush();
    expect(panel(wrapper).props("readFailed")).toBe(false);
    expect(panel(wrapper).props("image").description).toBe(DETAILS[7].description);
  });

  it("keeps the keyboard in the section once Try again has read them", async () => {
    getPictureMetadata.mockRejectedValueOnce(new Error("503"));
    // The panel itself: the button it takes away is the point.
    const wrapper = mountRail(
      {},
      {
        attachTo: document.body,
        global: { stubs: { ...STUBS, LightboxDescriptionPanel: false } },
      },
    );
    await select(wrapper, [7]);
    const retry = wrapper.find(".description-retry");
    retry.element.focus();
    expect(document.activeElement).toBe(retry.element);
    await retry.trigger("click");
    await flush();
    expect(wrapper.find(".description-retry").exists()).toBe(false);
    expect(document.activeElement.getAttribute("aria-label")).toBe(
      "Collapse Description",
    );
  });

  it("does not carry the failure to the next picture", async () => {
    getPictureMetadata.mockRejectedValueOnce(new Error("503"));
    const wrapper = mountWithDescription();
    await select(wrapper, [7]);
    getPictureMetadata.mockImplementationOnce(() => new Promise(() => {}));
    await select(wrapper, [8]);
    expect(panel(wrapper).props("readFailed")).toBe(false);
  });

  it("keeps the details on screen when a refresh of them fails", async () => {
    const wrapper = mountWithDescription();
    await select(wrapper, [7]);
    getPictureMetadata.mockRejectedValueOnce(new Error("503"));
    useWsStore().wsResync = { key: 1 };
    await flush();
    expect(getPictureMetadata).toHaveBeenCalledTimes(2);
    expect(panel(wrapper).props("image").description).toBe(DETAILS[7].description);
  });

  it("keeps the faces on screen when a refresh of them fails, not on the next picture", async () => {
    listPictureFaces.mockResolvedValueOnce([
      { id: 1, frame_index: 0, bbox: [0, 0, 10, 10] },
    ]);
    const wrapper = mountWithDescription();
    const shownFaces = () =>
      wrapper.findComponent({ name: "RailPicture" }).props("faces");
    await select(wrapper, [7]);
    expect(shownFaces()).toHaveLength(1);

    listPictureFaces.mockRejectedValueOnce(new Error("503"));
    useWsStore().wsResync = { key: 1 };
    await flush();
    expect(listPictureFaces).toHaveBeenCalledTimes(2);
    expect(shownFaces()).toHaveLength(1);

    listPictureFaces.mockRejectedValueOnce(new Error("503"));
    await select(wrapper, [8]);
    expect(shownFaces()).toHaveLength(0);
  });
});

describe("the rail's rating strip", () => {
  it("rates and favourites through the grid, and shows what the tile shows", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    const stars = () => wrapper.findAll(".rail-picture__strip .star-slot v-icon-stub");

    await stars()[3].trigger("click");
    expect(wrapper.emitted("set-score")).toEqual([[CARDS[7], 4]]);

    await wrapper.find(".star-overlay__heart").trigger("click");
    expect(wrapper.emitted("toggle-favourite")).toEqual([[[7]]]);

    // The grid answers by replacing the card; the strip follows the new one,
    // as the tile does (the H key lands here the same way).
    const after = { ...CARDS[7], favourite: true };
    await wrapper.setProps({ pictures: [after], scoreOf: () => 4 });
    expect(
      wrapper.find(".star-overlay__heart-button").attributes("aria-pressed"),
    ).toBe("true");
    const lit = stars().filter((s) =>
      String(s.attributes("color")).includes("accent"),
    );
    expect(lit).toHaveLength(4);
  });

  it("draws no heart in the Scrapheap, as the tile does not", async () => {
    const wrapper = mountRail();
    useSelectionStore().selectedCharacter = String(SCRAPHEAP_PICTURES_ID);
    await select(wrapper, [7]);
    expect(wrapper.find(".star-overlay__heart").exists()).toBe(false);
  });
});

describe("the rail's sections", () => {
  it("stay as they were left across a change of selection", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    const file = () => wrapper.find('section[aria-label="File"]');
    const toggle = () => file().find(".section-head__chevron");
    const folded = () => file().find(".fold-section__clip").attributes("inert") !== undefined;
    expect(folded()).toBe(false);
    await toggle().trigger("click");
    expect(folded()).toBe(true);

    // Another picture, then several, then one again: each remounts the body.
    await select(wrapper, [8]);
    expect(folded()).toBe(true);
    await select(wrapper, [7, 8]);
    await select(wrapper, [7]);
    expect(toggle().attributes("aria-expanded")).toBe("false");

    await toggle().trigger("click");
    expect(folded()).toBe(false);
  });
});

describe("the File property's Show in folder", () => {
  afterEach(() => {
    sessionContext.value = null;
  });

  it("opens the selected picture's folder", async () => {
    openPictureLocation.mockReset().mockResolvedValue({ status: "ok" });
    const wrapper = mountRail();
    await select(wrapper, [7]);
    const button = wrapper.find('.rail-picture__file button[aria-label="Show in folder"]');
    expect(button.find(".tip").attributes("data-text")).toBe("Show in folder");
    await button.trigger("click");
    expect(openPictureLocation).toHaveBeenCalledWith(7);
  });

  it("is not offered in a read-only session", async () => {
    sessionContext.value = { is_owner: false, scope: "READ" };
    const wrapper = mountRail();
    await select(wrapper, [7]);
    expect(wrapper.find(".rail-picture__props").text()).toContain(
      "IMG_2291.jpg",
    );
    expect(wrapper.find('[aria-label="Show in folder"]').exists()).toBe(false);
  });
});

describe("several pictures' ratings", () => {
  it("claim nothing on the folded head until a card is loaded", async () => {
    foldSection("ratings");
    const wrapper = mountRail();
    const head = () =>
      wrapper.find('section[aria-label="Ratings"] .section-head').text();
    useSelectionStore().selectedImageIds = [7, 8];
    await wrapper.setProps({ pictures: [] });
    await flush();
    expect(head()).toBe("Ratings");
    await wrapper.setProps({ pictures: [{ ...CARDS[7], score: 0 }] });
    expect(head()).toContain("None rated");
    await wrapper.setProps({ pictures: [CARDS[7], CARDS[9]] });
    expect(head()).toContain("2 of 2 rated, average 2.0");
  });

  it("count each rating among the loaded cards", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7, 8, 9]);
    expect(wrapper.find(".rail-hist").attributes("aria-label")).toBe(
      "unrated: 0, ★1: 1, ★2: 0, ★3: 2, ★4: 0, ★5: 0",
    );
    // The tallest column is the most common rating.
    const bars = wrapper.findAll(".rail-hist__bar");
    expect(bars[3].attributes("style")).toContain("height: 28px");
    expect(bars[1].attributes("style")).toContain("height: 14px");
  });
});

describe("under the lightbox", () => {
  it("drops its copies of the lightbox's panels until the lightbox closes", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    expect(wrapper.find(".rail-picture").exists()).toBe(true);
    await wrapper.setProps({ covered: true });
    expect(wrapper.find(".rail-picture").exists()).toBe(false);
    await select(wrapper, [7, 8]);
    expect(wrapper.find(".rail-pictures").exists()).toBe(false);
    await wrapper.setProps({ covered: false });
    expect(wrapper.find(".rail-pictures").exists()).toBe(true);
  });
});

describe("a step to another picture", () => {
  // As axios answers: a read stays out until it is aborted, then rejects.
  const outUntilAborted = (signal) =>
    new Promise((_, reject) =>
      signal?.addEventListener("abort", () =>
        reject(new DOMException("canceled", "AbortError")),
      ),
    );
  const reads = () => [
    getPictureMetadata,
    listPictureFaces,
    getPictureRecipe,
    bulkFetchTags,
    listTagPredictions,
  ];

  afterEach(() => {
    bulkFetchTags.mockReset().mockResolvedValue([]);
    listTagPredictions.mockReset().mockImplementation(async () => ({
      tag_predictions: [],
      meta: {},
    }));
    vi.restoreAllMocks();
  });

  it("aborts the last picture's reads, quietly", async () => {
    const warn = vi.spyOn(console, "warn");
    const error = vi.spyOn(console, "error");
    for (const read of reads()) {
      read
        .mockReset()
        .mockImplementation((_, options) => outUntilAborted(options?.signal));
    }
    const wrapper = mountRail();
    await select(wrapper, [7]);
    await select(wrapper, [8]);
    for (const read of reads()) {
      const signals = read.mock.calls.map(([, options]) => options?.signal);
      expect(read.mock.calls.map(([id]) => id).flat()).toEqual([7, 8]);
      expect(signals.map((s) => s?.aborted)).toEqual([true, false]);
    }
    // Vue's own warnings (the stubbed menus) are not the rail's.
    const said = [...warn.mock.calls, ...error.mock.calls]
      .map(([message]) => String(message))
      .filter((message) => !message.startsWith("[Vue warn]"));
    expect(said).toEqual([]);
  });

  // #3341: the next picture's details and tags are cleared while they are
  // read; the sections must not shrink meanwhile and pull the rest up.
  it("holds the sections until the next picture's details and tags land", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    const held = () => wrapper.findComponent(FoldList).props("hold");
    expect(held()).toBe(false);

    let landDetails;
    getPictureMetadata.mockImplementationOnce(
      () => new Promise((resolve) => (landDetails = resolve)),
    );
    let landTags;
    bulkFetchTags.mockImplementationOnce(
      () => new Promise((resolve) => (landTags = resolve)),
    );
    await select(wrapper, [8]);
    expect(held()).toBe(true);

    landDetails(DETAILS[8]);
    await flush();
    expect(held()).toBe(true);

    landTags([]);
    await flush();
    expect(held()).toBe(false);
  });

  it("adds and removes no section until the step is over", async () => {
    const wrapper = mountRail();
    await select(wrapper, [8]);
    const names = () =>
      wrapper.findAll(".fold-section").map((s) => s.attributes("aria-label"));
    const before = names();
    expect(before).not.toContain("Rejected");
    expect(before).not.toContain("Colours");

    getPictureMetadata.mockResolvedValueOnce({
      ...DETAILS[7],
      colour_shares: [60, 40, ...Array(10).fill(0)],
    });
    listTagPredictions.mockResolvedValueOnce([
      { tag: "umbrella", status: "REJECTED", confidence: 0.4 },
    ]);
    let landTags;
    bulkFetchTags.mockImplementationOnce(
      () => new Promise((resolve) => (landTags = resolve)),
    );
    await select(wrapper, [7]);
    expect(names()).toEqual(before);
    landTags([]);
    await flush();
    expect(names()).toContain("Rejected");
    expect(names()).toContain("Colours");

    // And back, to a picture with neither: they stay until the tags land.
    listTagPredictions.mockResolvedValueOnce([]);
    bulkFetchTags.mockImplementationOnce(
      () => new Promise((resolve) => (landTags = resolve)),
    );
    await select(wrapper, [8]);
    expect(names()).toContain("Rejected");
    expect(names()).toContain("Colours");
    landTags([]);
    await flush();
    expect(names()).toEqual(before);
  });

  it("lets go when the next picture's details cannot be read", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    getPictureMetadata.mockRejectedValueOnce(new Error("gone"));
    await select(wrapper, [8]);
    expect(wrapper.findComponent(FoldList).props("hold")).toBe(false);
  });

  // The old details go in the same tick as the id changes, so the hold can
  // never be let go by the last picture's.
  it("never shows the pane the next id with the last picture's details", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    const pane = wrapper.findComponent(RailPicture);
    const seen = [];
    const stop = watch(
      () => [pane.props("pictureId"), pane.props("image")?.id],
      (pair) => seen.push(pair),
    );
    await select(wrapper, [8]);
    stop();
    expect(pane.props("image").id).toBe(8);
    expect(wrapper.findComponent(FoldList).props("hold")).toBe(false);
    expect(seen).not.toContainEqual([8, 7]);
  });

  it("aborts the picture's reads when the rail goes instead", async () => {
    for (const read of reads()) {
      read
        .mockReset()
        .mockImplementation((_, options) => outUntilAborted(options?.signal));
    }
    const wrapper = mountRail();
    await select(wrapper, [7]);
    wrapper.unmount();
    for (const read of reads()) {
      const signals = read.mock.calls.map(([, options]) => options?.signal);
      expect(signals.map((s) => s?.aborted)).toEqual([true]);
    }
  });
});

// The task list is the title bar's pill: a notice's *Show* opens that, and
// neither opens this rail nor takes it off the selection.
describe("the Tasks deep link", () => {
  it("leaves a shut rail shut", async () => {
    const sidebar = useSidebarStore();
    sidebar.statsOpen = false;
    mountRail();
    sidebar.showTasksTab();
    await flush();
    expect(sidebar.statsOpen).toBe(false);
    expect(sidebar.tasksPillRequest).toBe(1);
  });

  it("leaves the selection on screen", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    useSidebarStore().showTasksTab();
    await flush();
    expect(wrapper.find(".rail-picture").exists()).toBe(true);
    expect(wrapper.text()).not.toContain("No active tasks");
  });
});

describe("the selection's tag reads", () => {
  it("drop an answer for a selection that has since changed", async () => {
    const answers = [];
    bulkFetchTags.mockImplementation(
      () => new Promise((resolve) => answers.push(resolve)),
    );
    let ids = [1, 2];
    const tags = useSelectionTags(() => ids);
    const first = tags.fetchSelectedImageTags();
    ids = [3, 4];
    const second = tags.fetchSelectedImageTags();
    answers[1]([{ id: 3, tags: [{ id: 9, tag: "new" }] }, { id: 4, tags: [] }]);
    await second;
    answers[0]([{ id: 1, tags: [{ id: 8, tag: "old" }] }, { id: 2, tags: [] }]);
    await first;
    expect(tags.fetchedTagData.value.map((row) => row.id)).toEqual([3, 4]);
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });

  it("do not stay loading when the selection empties mid-read", async () => {
    bulkFetchTags.mockImplementation(() => new Promise(() => {}));
    let ids = [1, 2];
    const tags = useSelectionTags(() => ids);
    void tags.fetchSelectedImageTags();
    expect(tags.tagDataLoading.value).toBe(true);
    ids = [];
    await tags.fetchSelectedImageTags();
    expect(tags.tagDataLoading.value).toBe(false);
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });

  it("read as loading, not as the new selection's tags, until it is read", async () => {
    bulkFetchTags.mockResolvedValue([
      { id: 1, tags: [{ id: 9, tag: "old" }] },
      { id: 2, tags: [] },
    ]);
    const ids = ref([1, 2]);
    const tags = useSelectionTags(() => ids.value);
    await tags.fetchSelectedImageTags();
    expect(tags.tagDataLoading.value).toBe(false);
    // Before any read goes out (the rail waits for the selection to settle).
    ids.value = [3, 4];
    expect(tags.tagDataLoading.value).toBe(true);
    bulkFetchTags.mockImplementation(() => new Promise(() => {}));
    void tags.fetchSelectedImageTags();
    expect(tags.fetchedTagData.value).toEqual([]);
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });

  it("report a partial failure and still refresh for what changed", async () => {
    bulkFetchTags.mockResolvedValue([
      { id: 1, tags: [] },
      { id: 2, tags: [] },
    ]);
    confirmTagPrediction
      .mockReset()
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(new Error("refused"));
    const applied = vi.fn();
    const tags = useSelectionTags(() => [1, 2], { onApplied: applied });
    bulkFetchTags.mockClear();
    await tags.confirmPredictionOnAll({ tag: "rain", ids: [1, 2] });
    expect(applied).toHaveBeenCalledWith({
      tag: "rain",
      pictureIds: [1],
      action: "add",
    });
    expect(bulkFetchTags).toHaveBeenCalled();
    expect(tags.tagError.value).toMatch(/^1 of 2 pictures were not changed/);
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });

  it("count a picture that took one tag of several as changed", async () => {
    bulkAddTag.mockImplementation(async (ids, tag) => {
      if (tag === "sea") throw new Error("refused");
      return { count: 2, picture_ids: [1, 2], skipped_locked: [] };
    });
    const applied = vi.fn();
    const tags = useSelectionTags(() => [1, 2, 3], { onApplied: applied });
    expect(await tags.addTagsToAll(["sun", "sea"])).toBe(false);
    expect(applied).toHaveBeenCalledWith({
      tag: "sun, sea",
      pictureIds: [1, 2],
      action: "add",
    });
    expect(tags.tagError.value).toMatch(/^sea was not added: refused/);
    bulkAddTag.mockReset();
  });

  it("skip a locked set's picture in a transient warning, not the rail's error", async () => {
    bulkAddTag.mockResolvedValue({
      count: 2,
      picture_ids: [2, 3],
      skipped_locked: [1],
    });
    const applied = vi.fn();
    const tags = useSelectionTags(() => [1, 2, 3], { onApplied: applied });
    expect(await tags.addTagsToAll(["sun"])).toBe(true);
    expect(applied).toHaveBeenCalledWith({
      tag: "sun",
      pictureIds: [2, 3],
      action: "add",
    });
    expect(tags.tagError.value).toBe("");
    const notices = useNoticeStore();
    expect(notices.notices).toHaveLength(1);
    expect(notices.notices[0]).toMatchObject({
      level: "warning",
      text: "Tagged 2 pictures; 1 is in a locked set and was skipped.",
      action: null,
    });
    expect(notices.notices[0].timeout).toBeGreaterThan(0);
    // A second partial refusal collapses onto the same card.
    await tags.addTagsToAll(["sea"]);
    expect(notices.notices).toHaveLength(1);
    expect(notices.notices[0].count).toBe(2);
    expect(notices.notices[0].text).toBe(
      "Tagged 2 pictures; 1 is in a locked set and was skipped.",
    );
    bulkAddTag.mockReset();
  });

  it("say nothing was tagged when every picture is locked", async () => {
    bulkAddTag.mockResolvedValue({
      count: 0,
      picture_ids: [],
      skipped_locked: [1, 2],
    });
    const tags = useSelectionTags(() => [1, 2]);
    expect(await tags.addTagsToAll(["sun", "sea"])).toBe(true);
    const notices = useNoticeStore();
    expect(notices.notices.map((n) => n.text)).toEqual([
      "Nothing was tagged; 2 pictures are in a locked set.",
    ]);
    bulkAddTag.mockReset();
  });

  it("say a failed rejected-tag read failed, rather than show none", async () => {
    listTagPredictions.mockImplementation(async (id) => {
      if (id === 2) throw new Error("offline");
      return { tag_predictions: [], meta: {} };
    });
    const tags = useSelectionTags(() => [1, 2]);
    await tags.fetchSelectedImagePredictions();
    expect(tags.predictionReadFailed.value).toBe(true);
    listTagPredictions.mockImplementation(async () => ({
      tag_predictions: [],
      meta: {},
    }));
    await tags.fetchSelectedImagePredictions();
    expect(tags.predictionReadFailed.value).toBe(false);
  });

  it("say a failed read failed, rather than show no tags", async () => {
    bulkFetchTags.mockRejectedValueOnce(new Error("offline"));
    const tags = useSelectionTags(() => [1, 2]);
    await tags.fetchSelectedImageTags();
    expect(tags.tagDataLoading.value).toBe(false);
    expect(tags.tagReadFailed.value).toBe(true);
    bulkFetchTags.mockResolvedValueOnce([{ id: 1, tags: [] }, { id: 2, tags: [] }]);
    await tags.fetchSelectedImageTags();
    expect(tags.tagReadFailed.value).toBe(false);
  });

  it("add a tag to the rest past the read cap too", async () => {
    const ids = Array.from({ length: 105 }, (_, i) => i + 1);
    bulkFetchTags.mockResolvedValue(
      ids.slice(0, 100).map((id) => ({
        id,
        tags: id === 1 ? [{ id: 900, tag: "rain" }] : [],
      })),
    );
    const tags = useSelectionTags(() => ids);
    await tags.fetchSelectedImageTags();
    bulkAddTag.mockClear();
    await tags.addTagToRemaining(tags.tagsOnSome.value[0]);
    expect(bulkAddTag).toHaveBeenCalledTimes(1);
    const [tagged] = bulkAddTag.mock.calls[0];
    expect(tagged).toHaveLength(104);
    expect(tagged).toContain(105);
    expect(tagged).not.toContain(1);
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });

  it("count coverage over the whole selection past the read cap", async () => {
    const ids = Array.from({ length: 40000 }, (_, i) => i + 1);
    bulkFetchTags.mockResolvedValue(
      ids.slice(0, 100).map((id) => ({ id, tags: [{ id: id + 1e6, tag: "output" }] })),
    );
    fetchTagSummary.mockReset().mockResolvedValue({
      total: 40000,
      tags: [
        { tag: "output", count: 40000, locked: 38 },
        { tag: "night", count: 2140, locked: 0 },
      ],
    });
    const tags = useSelectionTags(() => ids);
    await tags.fetchSelectedImageTags();
    expect(fetchTagSummary).toHaveBeenCalledWith(ids, expect.anything());
    expect(tags.totalWithTagData.value).toBe(40000);
    expect(tags.tagsOnAll.value.map((t) => [t.name, t.count, t.locked])).toEqual(
      [["output", 40000, 38]],
    );
    // A tag the first 100 do not carry still shows, with its true count.
    expect(tags.tagsOnSome.value.map((t) => [t.name, t.count])).toEqual([
      ["night", 2140],
    ]);
    bulkFetchTags.mockReset().mockResolvedValue([]);
    fetchTagSummary.mockReset();
  });

  it("keep a tag the summary missed, counted from the pictures read", async () => {
    const ids = Array.from({ length: 150 }, (_, i) => i + 1);
    bulkFetchTags.mockResolvedValue(
      ids.slice(0, 100).map((id) => ({
        id,
        tags: id <= 3 ? [{ id: id + 1e6, tag: "fresh" }] : [],
      })),
    );
    fetchTagSummary.mockReset().mockResolvedValue({ total: 150, tags: [] });
    const tags = useSelectionTags(() => ids);
    await tags.fetchSelectedImageTags();
    expect(tags.tagsOnSome.value.map((t) => [t.name, t.count])).toEqual([
      ["fresh", 3],
    ]);
    bulkFetchTags.mockReset().mockResolvedValue([]);
    fetchTagSummary.mockReset();
  });

  it("do not read the summary under the cap", async () => {
    fetchTagSummary.mockReset();
    bulkFetchTags.mockResolvedValue([{ id: 1, tags: [] }]);
    const tags = useSelectionTags(() => [1]);
    await tags.fetchSelectedImageTags();
    expect(fetchTagSummary).not.toHaveBeenCalled();
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });

  it("remove a tag from every selected picture in one request", async () => {
    const ids = Array.from({ length: 150 }, (_, i) => i + 1);
    bulkRemoveTag.mockReset().mockResolvedValue({
      count: 148,
      picture_ids: ids.slice(0, 148),
      skipped_locked: [149, 150],
    });
    const applied = vi.fn();
    const tags = useSelectionTags(() => ids, { onApplied: applied });
    await tags.removeTagFromAll({ name: "output" }, { batchId: "cli-g" });
    expect(bulkRemoveTag).toHaveBeenCalledTimes(1);
    expect(bulkRemoveTag).toHaveBeenCalledWith(ids, "output", {
      batchId: "cli-g",
    });
    expect(applied).toHaveBeenCalledWith({
      tag: "output",
      pictureIds: ids.slice(0, 148),
      action: "remove",
    });
    expect(useNoticeStore().notices.map((n) => n.text)).toEqual([
      "Untagged 148 pictures; 2 are in a locked set and were skipped.",
    ]);
    expect(tags.tagError.value).toBe("");
    bulkRemoveTag.mockReset();
  });

  it("say a failed bulk remove failed", async () => {
    bulkRemoveTag.mockReset().mockRejectedValue(new Error("offline"));
    const applied = vi.fn();
    const tags = useSelectionTags(() => [1, 2], { onApplied: applied });
    await tags.removeTagFromAll({ name: "output" });
    expect(applied).not.toHaveBeenCalled();
    expect(tags.tagError.value).toMatch(/^output was not removed/);
    bulkRemoveTag.mockReset();
  });

  it("add in one request per tag, as one undo step", async () => {
    bulkFetchTags.mockResolvedValue([
      { id: 1, tags: [{ id: 900, tag: "rain" }] },
      { id: 2, tags: [] },
      { id: 3, tags: [] },
    ]);
    const tags = useSelectionTags(() => [1, 2, 3]);
    await tags.fetchSelectedImageTags();
    const batchesOf = () =>
      new Set(bulkAddTag.mock.calls.map(([, , opts]) => opts?.batchId));
    bulkAddTag.mockClear();
    await tags.addTagToRemaining(tags.tagsOnSome.value[0]);
    expect(bulkAddTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[2, 3], "rain"],
    ]);
    bulkAddTag.mockClear();
    await tags.addTagsToAll(["sun", "sea"]);
    expect(bulkAddTag.mock.calls.map(([ids, tag]) => [ids, tag])).toEqual([
      [[1, 2, 3], "sun"],
      [[1, 2, 3], "sea"],
    ]);
    expect([...batchesOf()]).toEqual([expect.any(String)]);
    bulkFetchTags.mockReset().mockResolvedValue([]);
  });
});

describe("the faces", () => {
  it("crop fills its square from a wide face box", async () => {
    listPictureFaces.mockResolvedValue([
      // 200 wide, 100 tall, in an 800 x 600 picture.
      { id: 1, frame_index: 0, bbox: [100, 100, 300, 200], character_id: null },
    ]);
    const wrapper = mountRail();
    await select(wrapper, [7]);
    const style = wrapper.find(".rail-face__crop").attributes("style");
    // Scaled by the shorter side (48 / 100): the picture is 384 x 288 px and
    // the face's 96 px width is centred in the 48 px box.
    expect(style).toContain("background-size: 384px 288px");
    expect(style).toContain("background-position: -72px -48px");
    // The name is on the pencil beside it.
    expect(wrapper.find(".rail-face-edit").text()).toBe("Unknown");
  });

  it("drop their names past three and end in a +N tile", async () => {
    listPictureFaces.mockResolvedValue(
      [1, 2, 3, 4, 5].map((id) => ({
        id,
        frame_index: 0,
        bbox: [id * 10, 0, id * 10 + 50, 50],
        character_id: null,
      })),
    );
    const wrapper = mountRail();
    await select(wrapper, [7]);
    expect(wrapper.findAll(".rail-face")).toHaveLength(4);
    expect(wrapper.find(".rail-face__name").exists()).toBe(false);
    expect(wrapper.find(".rail-face__more").text()).toBe("+2");
    // The panel has a row, and a picker, for every one of them.
    await wrapper.find('[aria-label="Edit faces"]').trigger("click");
    expect(wrapper.findAll(".faces-panel__row")).toHaveLength(5);
    expect(wrapper.find(".faces-panel__count").text()).toBe("5");
    // The pencil shuts it again.
    await wrapper.find('[aria-label="Edit faces"]').trigger("click");
    expect(wrapper.find(".faces-panel").exists()).toBe(false);
  });
});

describe("adding a tag to several", () => {
  it("sends it once for a double Enter, as an add", async () => {
    const wrapper = mountRail();
    await selectAndRead(wrapper, [7, 8, 9]);
    const input = wrapper.find(".rail-tags__input");
    await input.setValue("rain");
    bulkAddTag.mockClear();
    input.trigger("keydown", { key: "Enter" });
    input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(bulkAddTag).toHaveBeenCalledTimes(1);
    // The tag panel reports one add; the grid no longer listens (#3332).
    expect(wrapper.findComponent(RailTags).emitted("tags-applied")).toEqual([
      [{ tag: "rain", pictureIds: [7, 8, 9], action: "add" }],
    ]);
    // The field empties for the next tag.
    expect(input.element.value).toBe("");
  });

  it("re-reads the rejected tags too: an add confirms a rejected one", async () => {
    const wrapper = mountRail();
    await selectAndRead(wrapper, [7, 8, 9]);
    const input = wrapper.find(".rail-tags__input");
    await input.setValue("rain");
    listTagPredictions.mockClear();
    await input.trigger("keydown", { key: "Enter" });
    await flush();
    expect(listTagPredictions.mock.calls.map(([id]) => id)).toEqual([7, 8, 9]);
  });
});

describe("T", () => {
  it("opens a shut rail and puts the caret in its tag field", async () => {
    const sidebar = useSidebarStore();
    sidebar.statsOpen = false;
    const wrapper = mountRail({}, { attachTo: document.body });
    await select(wrapper, [7, 8, 9]);
    expect(wrapper.find(".rail-tags__input").exists()).toBe(false);
    sidebar.requestTagField();
    await flush();
    const input = wrapper.find(".rail-tags__input");
    expect(input.exists()).toBe(true);
    expect(document.activeElement).toBe(input.element);
    expect(sidebar.tagFieldPending).toBe(false);
  });
});

describe("the head's title", () => {
  const measure = (text) => text.length * 10;

  it("cuts after the last whole word that fits", () => {
    expect(fitWords("Elderly man with white hair at a desk", 300, measure)).toBe(
      "Elderly man with white hair…",
    );
    expect(fitWords("Short", 300, measure)).toBe("Short");
    // Unmeasured (no layout yet): whole, for CSS to clip.
    expect(fitWords("Elderly man with white hair", 0, measure)).toBe(
      "Elderly man with white hair",
    );
  });

  it("drops a trailing comma before the ellipsis", () => {
    expect(fitWords("Woman with red hair, neon behind", 210, measure)).toBe(
      "Woman with red hair…",
    );
  });

  it("names a picture by its first sentence, without its article", () => {
    const image = { description: "An old man. He smiles." };
    expect(pictureTitle(image, [], String).title).toBe("Old man");
    expect(pictureTitle({ description: "Theatre seats" }, [], String).title).toBe(
      "Theatre seats",
    );
  });
});

describe("stats narrowed by a tag group (#2469)", () => {
  it("re-read when a move changes the group, and only when a group term is in the query", async () => {
    const filters = useFilterStore();
    const tagGroups = useTagGroupsStore();
    const wrapper = mountRail();
    await flush();

    filters.tagFilter = ["hat"];
    await flush();
    const plain = getPictureStats.mock.calls.length;
    tagGroups.refilterGroupTerms();
    await flush();
    expect(getPictureStats.mock.calls.length).toBe(plain);

    filters.tagFilter = ["__group:3"];
    await flush();
    const grouped = getPictureStats.mock.calls.length;
    tagGroups.refilterGroupTerms();
    await flush();
    expect(getPictureStats.mock.calls.length).toBeGreaterThan(grouped);
    wrapper.unmount();
  });
});

// The lightbox's Info | Recipe band on the grid's inspector, for one picture.
describe("one picture's Recipe tab", () => {
  const RECIPES = {
    7: { available: true, summary: "API Workflow · 7 nodes", workflow_id: "w7" },
    9: { available: true, summary: "API Workflow · 9 nodes", workflow_id: "w9" },
  };
  const tabNames = (wrapper) =>
    wrapper.findAll("button.inspector-tab").map((t) => t.text());
  const tab = (wrapper, label) =>
    wrapper.findAll("button.inspector-tab").find((t) => t.text() === label);
  const infoShown = (wrapper) =>
    wrapper.find(".rail-picture").isVisible();

  beforeEach(() => {
    getPictureRecipe.mockImplementation(
      async (id) => RECIPES[id] ?? { reason: "no_prompt_chunk" },
    );
  });

  it("offers Info | Recipe and shows the picture's recipe in its panel", async () => {
    const wrapper = mountRail({}, { attachTo: document.body });
    await select(wrapper, [7]);
    expect(getPictureRecipe).toHaveBeenCalledWith(7, {
      preflight: false,
      signal: expect.any(AbortSignal),
    });
    expect(tabNames(wrapper)).toEqual(["Info", "Recipe"]);
    expect(wrapper.find(".recipe-stub").exists()).toBe(false);
    expect(infoShown(wrapper)).toBe(true);
    // Info inks the lightbox's dark-surface parts in this theme's colours.
    expect(wrapper.find(".rail-picture").classes()).toContain(
      "dark-inks-on-theme",
    );

    await tab(wrapper, "Recipe").trigger("click");
    const panel = wrapper.find(".recipe-stub");
    expect(panel.attributes("data-summary")).toBe(RECIPES[7].summary);
    expect(panel.element.parentElement.classList).toContain(
      "dark-inks-on-theme",
    );
    expect(infoShown(wrapper)).toBe(false);
  });

  it("runs the recipe and opens Use as input through the Run popup", async () => {
    const wrapper = mountRail();
    await select(wrapper, [7]);
    await tab(wrapper, "Recipe").trigger("click");
    const runs = useRunDialogStore();
    const panel = wrapper.findComponent(".recipe-stub");
    panel.vm.$emit("run");
    expect(runs.source).toEqual({ kind: "picture", pictureIds: [7] });
    panel.vm.$emit("use-as-input");
    expect(runs.source).toEqual({
      kind: "selection",
      pictureIds: [7],
      pickWorkflow: true,
    });
  });

  it("offers no Use as input in a read-only session", async () => {
    sessionContext.value = { is_owner: false, scope: "READ" };
    try {
      const wrapper = mountRail();
      await select(wrapper, [7]);
      await tab(wrapper, "Recipe").trigger("click");
      wrapper.findComponent(".recipe-stub").vm.$emit("use-as-input");
      expect(useRunDialogStore().source).toBe(null);
    } finally {
      sessionContext.value = null;
    }
  });

  it("shows nothing, not the last recipe or a false empty state, during the next read", async () => {
    let answerNine;
    getPictureRecipe.mockImplementation((id) =>
      id === 9
        ? new Promise((resolve) => (answerNine = resolve))
        : Promise.resolve(RECIPES[id]),
    );
    const wrapper = mountRail();
    await select(wrapper, [7]);
    await tab(wrapper, "Recipe").trigger("click");
    await select(wrapper, [9]);
    expect(tabNames(wrapper)).toEqual(["Info", "Recipe"]);
    expect(wrapper.find(".recipe-stub").exists()).toBe(false);
    answerNine(RECIPES[9]);
    await flush();
    expect(wrapper.find(".recipe-stub").attributes("data-summary")).toBe(
      RECIPES[9].summary,
    );
  });

  it("hands focus to the head when the band goes from under it", async () => {
    const wrapper = mountRail({}, { attachTo: document.body });
    await select(wrapper, [7]);
    tab(wrapper, "Recipe").element.focus();
    await tab(wrapper, "Recipe").trigger("click");
    expect(document.activeElement.textContent).toContain("Recipe");
    await select(wrapper, [8]);
    expect(document.activeElement).toBe(wrapper.find(".rail-clear").element);
  });

  it("is absent on a picture with no recipe, and the choice comes back", async () => {
    const wrapper = mountRail({}, { attachTo: document.body });
    await select(wrapper, [7]);
    await tab(wrapper, "Recipe").trigger("click");
    await select(wrapper, [8]);
    expect(tabNames(wrapper)).toEqual([]);
    expect(wrapper.find(".recipe-stub").exists()).toBe(false);
    expect(infoShown(wrapper)).toBe(true);
    await select(wrapper, [9]);
    expect(wrapper.find(".recipe-stub").attributes("data-summary")).toBe(
      RECIPES[9].summary,
    );
  });

  it("never shows a slower read's recipe under the next picture", async () => {
    let answerSeven;
    getPictureRecipe.mockImplementation((id) =>
      id === 7
        ? new Promise((resolve) => (answerSeven = resolve))
        : Promise.resolve(RECIPES[id]),
    );
    const wrapper = mountRail();
    await select(wrapper, [7]);
    await select(wrapper, [9]);
    await tab(wrapper, "Recipe").trigger("click");
    answerSeven(RECIPES[7]);
    await flush();
    expect(wrapper.find(".recipe-stub").attributes("data-summary")).toBe(
      RECIPES[9].summary,
    );
  });

  it("goes back to Info for T, so the caret lands in a field on screen", async () => {
    const wrapper = mountRail({}, { attachTo: document.body });
    await select(wrapper, [7]);
    await tab(wrapper, "Recipe").trigger("click");
    useSidebarStore().requestTagField();
    await flush();
    expect(infoShown(wrapper)).toBe(true);
    expect(document.activeElement).toBe(
      wrapper.find(".rail-tags__input").element,
    );
  });

  it("reads nothing while the rail is shut or under the lightbox", async () => {
    const sidebar = useSidebarStore();
    sidebar.statsOpen = false;
    const wrapper = mountRail();
    await select(wrapper, [7]);
    await wrapper.setProps({ covered: true });
    sidebar.statsOpen = true;
    await flush();
    expect(getPictureRecipe).not.toHaveBeenCalled();
    await wrapper.setProps({ covered: false });
    await flush();
    expect(getPictureRecipe).toHaveBeenCalledTimes(1);
  });
});
