// The library picture picker.
//
// What is worth guarding is what the plan's §3 fixtures name plus what a later
// caller would silently break: the facets are the vault's own groupings and
// really scope the read, the selection is single and a refused tile can never
// stand in for it, search is the escape hatch (a different endpoint, same
// scope) and is capped where the route imposes no ceiling of its own, and a
// picture imported while the picker is open becomes selectable without the
// reader's facet, search or choice being thrown away.
//
// The picker deliberately says NOTHING about a paste - `ImageImporter`
// announces the import from inside it, which is the only place that knows
// whether it happened. See the Paste note in the component.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

vi.mock("vuetify/components", () => ({
  VIcon: { name: "v-icon", template: "<i><slot /></i>" },
  VDialog: { name: "v-dialog", template: "<div><slot /></div>" },
  // Tooltip.vue wraps VTooltip: render the activator only, as a closed tip does.
  VTooltip: {
    name: "VTooltip",
    setup: (_p, { slots }) => () => slots.activator?.({ props: {} }),
  },
}));

const streamPictures = vi.fn();
const searchPictures = vi.fn();
const getPictureCount = vi.fn();

vi.mock("../../api/pictures", () => ({
  streamPictures: (...a) => streamPictures(...a),
  searchPictures: (...a) => searchPictures(...a),
  getPictureCount: (...a) => getPictureCount(...a),
  pictureThumbnailUrl: (id) => `/api/v1/pictures/thumbnails/${id}.webp`,
}));

// The picker reads the shared entity lists rather than inventing its own
// grouping, so the doubles go in at the api layer the store fetches from.
const listCharacters = vi.fn();
const listPictureSets = vi.fn();
const listProjects = vi.fn();
const getFaceClusters = vi.fn();
vi.mock("../../api/characters", () => ({
  listCharacters: (...a) => listCharacters(...a),
  getFaceClusters: (...a) => getFaceClusters(...a),
}));
vi.mock("../../api/pictureSets", () => ({
  listPictureSets: (...a) => listPictureSets(...a),
}));
vi.mock("../../api/projects", () => ({
  listProjects: (...a) => listProjects(...a),
}));

import PicturePicker from "./PicturePicker.vue";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useTasksStore } from "../../stores/useTasksStore";

function batch(ids, { done = true } = {}) {
  return {
    pictures: ids.map((id) => ({ id, file_path: `/pics/p${id}.png` })),
    done,
    next_offset: ids.length,
  };
}

/** The query string the last stream call was made with. */
function lastStreamQuery() {
  return new URLSearchParams(streamPictures.mock.calls.at(-1)[0]);
}

async function mountPicker() {
  const w = mount(PicturePicker, { props: { open: true, subtitle: "for Cyanwood" } });
  // The open watcher fires the list read, the count and the three entity
  // refreshes; let all of them settle before asserting on what is drawn.
  await flush(w);
  return w;
}

async function flush(w) {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
    await w.vm.$nextTick();
  }
}

beforeEach(() => {
  setActivePinia(createPinia());
  streamPictures.mockReset().mockResolvedValue(batch([1, 2, 3]));
  searchPictures.mockReset().mockResolvedValue([{ id: 9, file_path: "/p/p9.png" }]);
  getPictureCount.mockReset().mockResolvedValue({ count: 28172 });
  listCharacters.mockReset().mockResolvedValue([
    { id: 7, name: "Clementine", image_count: 1029 },
    { id: 8, name: "Sarah", image_count: 160 },
  ]);
  listPictureSets.mockReset().mockResolvedValue([
    { id: 3, name: "Good detail", picture_count: 97 },
    // A reference set is machinery, not a grouping anyone chose: the sidebar
    // hides it and so does this.
    { id: 4, name: "ref", picture_count: 5, reference_character: 7 },
  ]);
  listProjects
    .mockReset()
    .mockResolvedValue([{ id: 2, name: "Personal", image_count: 9118 }]);
  // No faces grouped: a person lands on all of their pictures.
  getFaceClusters.mockReset().mockResolvedValue(groups([], { reference: false }));
});

function member(id, format = "PNG") {
  return { picture_id: id, centrality: 0.9, score: null, format };
}

/** A `GET /face-clusters` answer; the first cluster is the reference one. */
function groups(clusters, { reference = true, unclustered = [] } = {}) {
  return {
    threshold: 0.45,
    faces: 0,
    reference_cluster: reference ? clusters[0].map((m) => m.picture_id) : null,
    clusters: clusters.map((members, i) => ({
      members,
      size: members.length,
      cohesion: 0.6,
      reference_share: reference && i === 0 ? 1 : 0,
      is_reference: reference && i === 0,
      similarity_to_reference: 0.5,
      from_sheets: false,
    })),
    unclustered: unclustered.map((m) => ({ ...m, similarity_to_reference: 0.2 })),
  };
}

function facetRow(w, text) {
  return w.findAll(".pp-facet").find((b) => b.text().includes(text));
}

const tileIds = (w) =>
  w.findAll(".pp-cell img").map((img) => Number(img.attributes("src").match(/(\d+)\.webp/)[1]));

describe("the facets", () => {
  it("are the vault's own groupings, and the reference set is not one", async () => {
    const w = await mountPicker();
    const labels = w.findAll(".pp-facet__label").map((n) => n.text());
    expect(labels).toContain("Everything");
    expect(labels).toContain("Personal");
    expect(labels).toContain("Clementine");
    expect(labels).toContain("Good detail");
    expect(labels).not.toContain("ref");
    // A character is a person to whoever is choosing a picture.
    const headings = w.findAll(".pp-sec").map((n) => n.text());
    expect(headings).toEqual(["Project", "Person", "Picture set"]);
  });

  it("scopes the read to the one that was picked", async () => {
    const w = await mountPicker();
    expect(lastStreamQuery().get("character_id")).toBe(null);

    const clementine = w
      .findAll(".pp-facet")
      .find((b) => b.text().includes("Clementine"));
    await clementine.trigger("click");
    await flush(w);

    expect(lastStreamQuery().get("character_id")).toBe("7");
    // One facet at a time: the previous scope is replaced, never added to.
    expect(lastStreamQuery().get("project_id")).toBe(null);
  });
});

describe("opening on a project", () => {
  it("starts on the project it is given, and on Everything without one", async () => {
    const w = mount(PicturePicker, { props: { open: true, project: 2 } });
    await flush(w);
    expect(lastStreamQuery().get("project_id")).toBe("2");
    const unscoped = await mountPicker();
    expect(unscoped.exists()).toBe(true);
    expect(lastStreamQuery().get("project_id")).toBe(null);
  });
});

describe("choosing", () => {
  it("keeps exactly one picture chosen", async () => {
    const w = await mountPicker();
    const cells = () => w.findAll(".pp-cell");
    await cells()[0].trigger("click");
    await cells()[2].trigger("click");
    expect(w.findAll(".pp-cell--on")).toHaveLength(1);
    expect(cells()[2].classes()).toContain("pp-cell--on");
  });

  it("emits the picture itself, once, and only when one is chosen", async () => {
    const w = await mountPicker();
    const use = () =>
      w.findAll("button").find((b) => b.text().includes("Use this picture"));
    expect(use().attributes("disabled")).toBeDefined();

    await w.findAll(".pp-cell")[1].trigger("click");
    await use().trigger("click");
    expect(w.emitted("pick")).toHaveLength(1);
    expect(w.emitted("pick")[0][0].id).toBe(2);
  });
});

describe("search", () => {
  it("is the escape hatch: a different endpoint, the same scope", async () => {
    const w = await mountPicker();
    const clementine = w
      .findAll(".pp-facet")
      .find((b) => b.text().includes("Clementine"));
    await clementine.trigger("click");
    await flush(w);

    await w.find(".pp-search input").setValue("red dress");
    await w.find(".pp-search input").trigger("keydown", { key: "Enter" });
    await flush(w);

    const [text, { query }] = searchPictures.mock.calls.at(-1);
    expect(text).toBe("red dress");
    expect(new URLSearchParams(query).get("character_id")).toBe("7");
    expect(w.findAll(".pp-cell")).toHaveLength(1);
  });
});

describe("a search before the models are loaded", () => {
  it("says so", async () => {
    const w = await mountPicker();
    searchPictures.mockImplementationOnce(async (_text, { onWithoutModels }) => {
      onWithoutModels("loading");
      return [];
    });
    await w.find(".pp-search input").setValue("red dress");
    await w.find(".pp-search input").trigger("keydown", { key: "Enter" });
    await flush(w);
    expect(useNoticeStore().notices.map((n) => n.key)).toEqual([
      "search-models",
    ]);
  });

  it("stays quiet about a search a newer one replaced", async () => {
    const w = await mountPicker();
    let answerOld;
    searchPictures.mockImplementationOnce(
      (_text, { onWithoutModels }) =>
        new Promise((resolve) => {
          answerOld = () => {
            onWithoutModels("loading");
            resolve([]);
          };
        }),
    );
    const input = w.find(".pp-search input");
    await input.setValue("red dress");
    await input.trigger("keydown", { key: "Enter" });
    searchPictures.mockResolvedValueOnce([]);
    await input.setValue("blue dress");
    await input.trigger("keydown", { key: "Enter" });
    answerOld();
    await flush(w);
    expect(searchPictures).toHaveBeenCalledTimes(2);
    expect(useNoticeStore().notices).toEqual([]);
  });
});

describe("the keyboard", () => {
  it("drops the previous choice when the list changes under it", async () => {
    // AppDialog accepts on plain Enter from a single-line input, and a search
    // field is one - so Enter in the search box both searches and reaches the
    // dialog's accept. What stops that confirming a tile the reader has stopped
    // looking at is the reload dropping the choice, not the key.
    const w = await mountPicker();
    await w.findAll(".pp-cell")[0].trigger("click");
    expect(w.findAll(".pp-cell--on")).toHaveLength(1);

    await w.find(".pp-search input").setValue("red dress");
    await w.find(".pp-search input").trigger("keydown", { key: "Enter" });
    await flush(w);

    expect(searchPictures).toHaveBeenCalled();
    expect(w.findAll(".pp-cell--on")).toHaveLength(0);
    expect(w.emitted("pick")).toBeFalsy();
  });
});

describe("an import finishing while the picker is open", () => {
  it("re-reads the list, so what was just pasted is selectable", async () => {
    // The picker does not handle the paste and says nothing about it - the
    // window importer and `ImageImporter` own that, and announce it from
    // inside the import where the truth is. What IS this component's business
    // is that the result becomes selectable without reopening the dialog.
    const w = await mountPicker();
    const tasks = useTasksStore();
    const before = streamPictures.mock.calls.length;

    tasks.setImportRun("run-1", { status: "running" });
    await flush(w);
    expect(streamPictures.mock.calls.length).toBe(before);

    streamPictures.mockResolvedValue(batch([42, 1, 2, 3]));
    tasks.clearImportRun("run-1");
    await flush(w);
    expect(streamPictures.mock.calls.length).toBeGreaterThan(before);
    expect(w.findAll(".pp-cell")).toHaveLength(4);
    w.unmount();
  });

  it("does not throw away the facet, the search or the choice", async () => {
    // An import finishing is not a reason to undo what the reader has been
    // doing while they waited - and any import may be one they never started.
    const w = await mountPicker();
    const tasks = useTasksStore();
    const clementine = w
      .findAll(".pp-facet")
      .find((b) => b.text().includes("Clementine"));
    await clementine.trigger("click");
    await flush(w);
    await w.findAll(".pp-cell")[0].trigger("click");

    tasks.setImportRun("run-1", { status: "running" });
    await flush(w);
    tasks.clearImportRun("run-1");
    await flush(w);

    expect(lastStreamQuery().get("character_id")).toBe("7");
    expect(w.findAll(".pp-cell--on")).toHaveLength(1);
    w.unmount();
  });
});

describe("the ceilings, and saying so", () => {
  it("cuts a runaway search and says it cut it", async () => {
    // `/pictures/search` ignores `top_n` and defaults its limit to
    // `sys.maxsize`, and this grid is not virtualised - so the cap is applied
    // here, and a silent one would read as "that is all there is".
    searchPictures.mockResolvedValue(
      Array.from({ length: 500 }, (_, i) => ({ id: 1000 + i })),
    );
    const w = await mountPicker();
    await w.find(".pp-search input").setValue("a");
    await w.find(".pp-search input").trigger("keydown", { key: "Enter" });
    await flush(w);

    expect(w.findAll(".pp-cell")).toHaveLength(120);
    expect(w.text()).toContain("Showing the first 120 matches");
  });

  it("appends the next batch rather than replacing the list", async () => {
    streamPictures.mockResolvedValue(batch([1, 2, 3], { done: false }));
    const w = await mountPicker();
    expect(w.findAll(".pp-cell")).toHaveLength(3);

    streamPictures.mockResolvedValue(batch([4, 5], { done: true }));
    const more = w.findAll("button").find((b) => b.text().includes("Show more"));
    await more.trigger("click");
    await flush(w);

    expect(w.findAll(".pp-cell")).toHaveLength(5);
    expect(streamPictures.mock.calls.at(-1)[1].offset).toBe(3);
    // Gone once the stream says there is nothing left.
    expect(w.findAll("button").find((b) => b.text().includes("Show more"))).toBe(
      undefined,
    );
  });

  it("does not let a stale read overwrite the list the reader is on", async () => {
    // The facet changed while the first read was still in flight. Its answer
    // belongs to a scope nobody is looking at any more.
    let releaseFirst;
    streamPictures.mockImplementationOnce(
      () => new Promise((r) => (releaseFirst = () => r(batch([1, 2, 3])))),
    );
    const w = mount(PicturePicker, { props: { open: true, subtitle: "x" } });
    await flush(w);

    streamPictures.mockResolvedValue(batch([9]));
    const clementine = w
      .findAll(".pp-facet")
      .find((b) => b.text().includes("Clementine"));
    await clementine.trigger("click");
    await flush(w);
    expect(w.findAll(".pp-cell")).toHaveLength(1);

    releaseFirst();
    await flush(w);
    expect(w.findAll(".pp-cell")).toHaveLength(1);
  });
});

describe("the media type", () => {
  // A workflow's LoadImage cannot read a video file, so by default the picker
  // offers still images only, and says so in every read - the grid, the
  // search and the Everything count.
  const VCheckbox = {
    name: "v-checkbox",
    props: ["modelValue"],
    emits: ["update:modelValue"],
    template: `<input type="checkbox" class="pp-videos" :checked="modelValue"
      @change="$emit('update:modelValue', $event.target.checked)" />`,
  };

  async function mountWith(props) {
    const w = mount(PicturePicker, {
      props: { open: true, ...props },
      global: { stubs: { "v-checkbox": VCheckbox } },
    });
    await flush(w);
    return w;
  }

  it("is still images only, with no way to add videos, by default", async () => {
    const w = await mountWith({});
    const formats = lastStreamQuery().getAll("format");
    expect(formats).toContain("PNG");
    expect(formats).not.toContain("MP4");
    const counted = new URLSearchParams(getPictureCount.mock.calls.at(-1)[0]);
    expect(counted.getAll("format")).toContain("PNG");
    expect(w.find(".pp-videos").exists()).toBe(false);

    await w.find(".pp-search input").setValue("cat");
    await w.find(".pp-search input").trigger("keydown", { key: "Enter" });
    await flush(w);
    const { query } = searchPictures.mock.calls.at(-1)[1];
    const searched = new URLSearchParams(query);
    expect(searched.getAll("format")).toContain("PNG");
  });

  it("lets a caller that can use a video offer them, unticked", async () => {
    const w = await mountWith({ offerVideos: true });
    expect(lastStreamQuery().getAll("format")).toContain("PNG");

    await w.find(".pp-videos").setValue(true);
    await flush(w);
    expect(lastStreamQuery().getAll("format")).toEqual([]);
    expect(getPictureCount.mock.calls.at(-1)[0]).toBe("");

    // An empty grid names the checkbox only where there is one.
    streamPictures.mockResolvedValue(batch([]));
    await w.find(".pp-videos").setValue(false);
    await flush(w);
    expect(w.find(".pp-note").text()).toContain("Tick Include videos");
    await w.setProps({ offerVideos: false });
    expect(w.find(".pp-note").text()).toContain("Videos are not offered");

    await w.setProps({ offerVideos: true });
    await w.find(".pp-videos").setValue(true);
    await flush(w);
    expect(w.find(".pp-videos").element.checked).toBe(true);

    // Not remembered: the next open is images only again.
    await w.setProps({ open: false });
    await w.setProps({ open: true });
    await flush(w);
    expect(w.find(".pp-videos").element.checked).toBe(false);
    expect(lastStreamQuery().getAll("format")).toContain("PNG");
  });
});

describe("the facet rail's truncation", () => {
  it("shows the top few and opens the rest on All N", async () => {
    listCharacters.mockResolvedValue(
      Array.from({ length: 17 }, (_, i) => ({
        id: i + 1,
        name: `Someone ${i + 1}`,
        image_count: 100 - i,
      })),
    );
    const w = await mountPicker();
    const people = () =>
      w.findAll(".pp-facet__label").filter((n) => n.text().startsWith("Someone"));
    expect(people()).toHaveLength(3);

    const all = w.findAll(".pp-more").find((b) => b.text().includes("All 17"));
    expect(all).toBeDefined();
    await all.trigger("click");
    expect(people()).toHaveLength(17);
  });
});

describe("a picture whose file cannot be reached", () => {
  it("never stands in for the choice that was already made", async () => {
    // The refusal has to reach the gestures that mean "choose this one AND
    // take it". If it only reaches the choosing half, a double-click or Enter
    // on a refused tile falls through and accepts whatever was chosen BEFORE
    // it - silent, and a picture the reader did not point at.
    const w = await mountPicker();
    await w.findAll(".pp-cell")[0].trigger("click");
    expect(w.findAll(".pp-cell--on")).toHaveLength(1);

    await w.findAll(".pp-cell img")[1].trigger("error");
    await flush(w);
    const gone = w.findAll(".pp-cell")[1];

    await gone.trigger("dblclick");
    expect(w.emitted("pick")).toBeFalsy();
    await gone.trigger("keydown", { key: "Enter" });
    expect(w.emitted("pick")).toBeFalsy();
  });

  it("says so and refuses to be chosen", async () => {
    // A thumbnail is generated FROM the file, so an unplugged drive 404s. An
    // empty box that can still be clicked reads as one that has not loaded yet.
    const w = await mountPicker();
    await w.findAll(".pp-cell img")[0].trigger("error");
    await flush(w);

    const cell = w.findAll(".pp-cell")[0];
    expect(cell.classes()).toContain("pp-cell--gone");
    expect(cell.findComponent({ name: "Tooltip" }).props("text")).toContain("not available");
    await cell.trigger("click");
    expect(w.findAll(".pp-cell--on")).toHaveLength(0);
  });
});

describe("the grid's keyboard", () => {
  it("is one tab stop, and Enter on a tile uses it", async () => {
    // AppDialog exempts buttons from its Enter contract so native activation
    // wins, so without the tile handling Enter itself the badge on
    // `Use this picture` promises something the keyboard cannot do.
    const w = await mountPicker();
    const cells = () => w.findAll(".pp-cell");
    expect(cells().map((c) => c.attributes("tabindex"))).toEqual([
      "0",
      "-1",
      "-1",
    ]);

    await cells()[1].trigger("keydown", { key: "ArrowRight" });
    await flush(w);
    expect(cells()[2].classes()).toContain("pp-cell--on");
    // The tab stop follows the choice, so Tab returns to where the reader was.
    expect(cells().map((c) => c.attributes("tabindex"))).toEqual([
      "-1",
      "-1",
      "0",
    ]);

    await cells()[2].trigger("keydown", { key: "Enter" });
    expect(w.emitted("pick")).toHaveLength(1);
    expect(w.emitted("pick")[0][0].id).toBe(3);
  });
});

describe("a person's face clusters", () => {
  it("unfold under the person and land on the reference cluster, most typical first", async () => {
    getFaceClusters.mockResolvedValue(
      groups([[member(31), member(32), member(33)], [member(41), member(42)]], {
        unclustered: [member(51)],
      }),
    );
    const w = await mountPicker();
    const reads = streamPictures.mock.calls.length;

    await facetRow(w, "Clementine").trigger("click");
    await flush(w);

    expect(getFaceClusters).toHaveBeenCalledWith(7, 0.45);
    expect(facetRow(w, "Clementine").attributes("aria-expanded")).toBe("true");
    const subRows = w
      .findAll(".pp-facet--sub")
      .map((b) => b.text().replace(/\s+/g, " "));
    expect(subRows).toEqual([
      "Reference3",
      "Cluster 22",
      "Matched no one1",
      "All of Clementine1 029",
    ]);
    // The reference cluster is the one on, and its tiles are its members in
    // the answer's order - no listing read for a cluster already in hand.
    expect(w.find(".pp-facet--sub.pp-facet--on").text()).toContain("Reference");
    expect(tileIds(w)).toEqual([31, 32, 33]);
    expect(streamPictures.mock.calls.length).toBe(reads);
    expect(w.find(".pp-scope").text()).toContain("Clementine · Reference");

    await w.findAll(".pp-cell")[0].trigger("click");
    expect(w.find(".pp-chosen").text()).toBe(
      "1 chosen · from Clementine's reference cluster",
    );

    await facetRow(w, "Cluster 2").trigger("click");
    await flush(w);
    expect(tileIds(w)).toEqual([41, 42]);
    expect(w.find(".pp-scope").text()).not.toContain("Reference cluster");

    await facetRow(w, "Matched no one").trigger("click");
    await flush(w);
    expect(tileIds(w)).toEqual([51]);
  });

  it("lands on all of the person when no reference cluster is picked", async () => {
    getFaceClusters.mockResolvedValue(
      groups([[member(31), member(32)]], { reference: false }),
    );
    const w = await mountPicker();
    await facetRow(w, "Clementine").trigger("click");
    await flush(w);

    expect(facetRow(w, "All of Clementine").classes()).toContain("pp-facet--on");
    expect(facetRow(w, "Cluster 1")).toBeTruthy();
    expect(lastStreamQuery().get("character_id")).toBe("7");
  });

  it("keeps videos out of a cluster unless they were asked for", async () => {
    getFaceClusters.mockResolvedValue(
      groups([[member(31), member(32, "MP4")]], { unclustered: [member(51, "MP4")] }),
    );
    const w = await mountPicker();
    await facetRow(w, "Clementine").trigger("click");
    await flush(w);
    expect(tileIds(w)).toEqual([31]);

    await facetRow(w, "Matched no one").trigger("click");
    await flush(w);
    expect(tileIds(w)).toEqual([]);
  });

  it("folds when another grouping is chosen, and a late answer moves no one", async () => {
    let answer;
    getFaceClusters.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const w = await mountPicker();
    await facetRow(w, "Clementine").trigger("click");
    await flush(w);
    expect(w.find(".pp-rail-note").text()).toBe("Grouping faces…");

    await facetRow(w, "Personal").trigger("click");
    await flush(w);
    answer(groups([[member(31)]]));
    await flush(w);

    expect(w.findAll(".pp-facet--sub")).toHaveLength(0);
    expect(facetRow(w, "Personal").classes()).toContain("pp-facet--on");
    expect(lastStreamQuery().get("project_id")).toBe("2");
  });

  it("unfolds one person at a time, and a late answer for the last one is dropped", async () => {
    let clementine;
    getFaceClusters.mockImplementation((id) =>
      id === 7
        ? new Promise((resolve) => (clementine = resolve))
        : Promise.resolve(groups([[member(81), member(82)]])),
    );
    const w = await mountPicker();
    await facetRow(w, "Clementine").trigger("click");
    await flush(w);
    await facetRow(w, "Sarah").trigger("click");
    await flush(w);
    clementine(groups([[member(31)], [member(41)]]));
    await flush(w);

    expect(facetRow(w, "Clementine").attributes("aria-expanded")).toBe("false");
    expect(w.findAll(".pp-facet--sub")).toHaveLength(2);
    expect(w.find(".pp-scope").text()).toContain("Sarah · Reference");
    expect(tileIds(w)).toEqual([81, 82]);
  });

  it("says so when the faces cannot be grouped, and lands on all of the person", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    getFaceClusters.mockRejectedValue(new Error("403"));
    const w = await mountPicker();
    await facetRow(w, "Clementine").trigger("click");
    await flush(w);

    expect(w.find(".pp-rail-note").text()).toBe("Could not group the faces.");
    expect(facetRow(w, "All of Clementine").classes()).toContain("pp-facet--on");
    expect(lastStreamQuery().get("character_id")).toBe("7");
    console.warn.mockRestore();
  });

  it("cuts a search inside a cluster to its members", async () => {
    getFaceClusters.mockResolvedValue(groups([[member(31), member(32)]]));
    searchPictures.mockResolvedValue([{ id: 32 }, { id: 99 }, { id: 31 }]);
    const w = await mountPicker();
    await facetRow(w, "Clementine").trigger("click");
    await flush(w);
    expect(w.find(".pp-search input").attributes("placeholder")).toBe(
      "Search Clementine's reference faces",
    );

    await w.find(".pp-search input").setValue("smile");
    await w.find(".pp-search input").trigger("keydown", { key: "Enter" });
    await flush(w);

    const [, { query }] = searchPictures.mock.calls.at(-1);
    expect(new URLSearchParams(query).get("character_id")).toBe("7");
    expect(tileIds(w)).toEqual([32, 31]);
  });
});
