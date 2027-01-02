// "Faces and reference cluster…": the rail picks a cluster to inspect, the
// slider trims its rim, and saving sends exactly the faces that count. The
// saved reference has a row of its own; the automatic clusters never move.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  getFaceClusters: vi.fn(),
  setReferenceCluster: vi.fn(),
  addCharacterFacesByFaceId: vi.fn(),
}));
vi.mock("../../api/characters", () => api);
vi.mock("../../api/pictures", () => ({
  pictureThumbnailUrl: (id) => `/thumb/${id}.webp`,
}));

import FaceClustersDialog from "./FaceClustersDialog.vue";

const member = (picture_id, centrality, score = null) => ({
  picture_id,
  centrality,
  score,
  format: "png",
});

function clusters({ reference }) {
  const one = {
    members: [member(1, 0.88, 2), member(2, 0.8), member(3, 0.7), member(4, 0.52, 5)],
    size: 4,
    cohesion: 0.61,
    reference_share: reference ? 0.75 : 0,
    is_reference: reference,
    similarity_to_reference: 1,
    from_sheets: false,
  };
  const two = {
    members: [member(11, 0.84), member(12, 0.7), member(13, 0.6)],
    size: 3,
    cohesion: 0.57,
    reference_share: 0,
    is_reference: false,
    similarity_to_reference: 0.41,
    from_sheets: true,
  };
  // The saved reference, ranked round its own centre: no face was chosen.
  const saved = {
    members: [member(1, 0.9, 2), member(2, 0.85), member(3, 0.8)],
    size: 3,
    cohesion: 0.7,
    reference_share: 1,
    is_reference: false,
    similarity_to_reference: 1,
    from_sheets: false,
  };
  return {
    threshold: 0.45,
    faces: 8,
    reference_cluster: reference ? [1, 2, 3] : null,
    reference: reference ? saved : null,
    reference_centre: null,
    clusters: [one, two],
    unclustered: [{ picture_id: 99, score: null, similarity_to_reference: 0.1 }],
  };
}

// Every face of Wren against face 12 (Cluster 2): face 2 of Cluster 1 sits
// above the 0.45 cut, face 3 below it.
const CENTRED_ON_12 = [
  member(12, 1),
  member(11, 0.8),
  member(2, 0.6),
  member(13, 0.5),
  member(3, 0.4),
  member(1, 0.35, 2),
  member(4, 0.2, 5),
  member(99, 0.1),
];

/** The clusters, plus `centred` when a centre is asked for. */
function answer(reference, centre) {
  const body = clusters({ reference });
  body.centred = centre == null ? null : CENTRED_ON_12;
  return body;
}

/** The rail row whose accessible name starts with *label*. */
function row(wrapper, label) {
  return wrapper
    .findAll('[data-testid="fc-row"]')
    .find((r) => r.attributes("aria-label").startsWith(`${label},`));
}

/** Cluster 2, face 12 picked in the field, then "Centre on this face". */
async function centreOn12(wrapper) {
  await row(wrapper, "Cluster 2").trigger("click");
  await wrapper.findAll('[data-testid="fc-face"]')[1].trigger("click");
  expect(wrapper.find('[data-testid="fc-picked"]').text()).toContain("0.70 to the centre");
  await wrapper.find('[data-testid="fc-centre"]').trigger("click");
  await flushPromises();
}

function mountDialog() {
  return mount(FaceClustersDialog, {
    props: { open: true, character: { id: 7, name: "Wren" } },
    global: { stubs: { teleport: true } },
    attachTo: document.body,
  });
}

// #2738: seeded from pictures 1, 2, 11 and 77 (77 has no face of Wren). The
// farthest pick is 11 (0.50); 50 and 51 are unassigned look-alikes.
const SEEDS = [1, 2, 11, 77];
const pin = (id, c) => ({ ...member(id, c), pinned: true, probable: false });
const probable = (id, c, faceId) => ({ ...member(id, c), probable: true, face_id: faceId });
function seededAnswer() {
  const body = clusters({ reference: true });
  body.seeded = {
    members: [
      pin(1, 0.9),
      pin(2, 0.86),
      member(3, 0.8),
      probable(50, 0.75, 500),
      member(12, 0.7),
      pin(11, 0.5),
      probable(51, 0.45, 510),
      member(4, 0.4),
      member(13, 0.3),
    ],
    size: 7,
    cohesion: 0.62,
    reference_share: 0.43,
    is_reference: false,
    similarity_to_reference: 0.7,
    from_sheets: false,
  };
  body.seeds_ignored = [77];
  return body;
}

function mountSeeded() {
  return mount(FaceClustersDialog, {
    props: { open: true, character: { id: 7, name: "Wren" }, seeds: SEEDS },
    global: { stubs: { teleport: true } },
    attachTo: document.body,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  api.setReferenceCluster.mockResolvedValue({ picture_ids: [] });
});

describe("FaceClustersDialog", () => {
  it("opens on the saved reference, its own row ahead of the untouched clusters", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    const rows = wrapper.findAll('[data-testid="fc-row"]');
    expect(rows.map((r) => r.attributes("aria-label"))).toEqual([
      "Reference, 3 pictures",
      "Cluster 1, 4 pictures",
      "Cluster 2, 3 pictures, new, from sheets",
    ]);
    expect(rows.map((r) => r.attributes("aria-selected"))).toEqual(["true", "false", "false"]);
    // Cluster 1 holds most of the reference, but is shown as found.
    expect(rows[1].text()).not.toContain("Saved");
    expect(wrapper.find(".fc-title").text()).toContain("Reference");
    // Exactly the saved faces, all counting: nothing to save.
    expect(wrapper.find('[data-testid="fc-count"]').text()).toContain("3 of 3");
    expect(wrapper.find('[data-testid="fc-save"]').attributes("disabled")).toBeDefined();
    const faces = wrapper.findAll('[data-testid="fc-face"]');
    expect(faces.map((f) => f.classes().includes("fc-face--out"))).toEqual([false, false, false]);
    expect(faces[0].attributes("aria-label")).toBe(
      "Face 1 of 3 · 0.90 to the centre · 2★",
    );
    wrapper.unmount();
  });

  it("saves only the faces above the cut, and Clear sends none", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    await wrapper.find('[data-testid="fc-cut"]').setValue("0.83");
    await wrapper.find('[data-testid="fc-save"]').trigger("click");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [1, 2], null);
    expect(wrapper.emitted("changed")).toHaveLength(1);
    // Cleared, the reference row goes and the reload lands on Cluster 1.
    api.getFaceClusters.mockResolvedValue(clusters({ reference: false }));
    await row(wrapper, "Cluster 2").trigger("click");
    await row(wrapper, "Reference").trigger("click");
    await wrapper.find('[data-testid="fc-clear"]').trigger("click");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [], null);
    expect(row(wrapper, "Reference")).toBeUndefined();
    expect(row(wrapper, "Cluster 1").attributes("aria-selected")).toBe("true");
    expect(wrapper.find(".fc-title").text()).toBe("Cluster 1");
    expect(wrapper.find('[data-testid="fc-count"]').text()).toContain("4 of 4");
    wrapper.unmount();
  });

  it("picks another cluster with all of its faces, saying what that does", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    await row(wrapper, "Cluster 2").trigger("click");
    const compare = wrapper.find('[data-testid="fc-compare"]');
    expect(compare.text()).toContain("Below Normal (0.45), so this counts as someone else.");
    expect(compare.text()).toContain("It would join the reference at Loose.");
    expect(compare.text()).toContain("The 3 in the current reference then rank as low likeness.");
    await wrapper.find('[data-testid="fc-pick"]').trigger("click");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [11, 12, 13], null);
    // Saved: the dialog shows the reference's own row.
    expect(wrapper.find(".fc-title").text()).toContain("Reference");
    wrapper.unmount();
  });

  it("selects a face on a click, zooms on a double-click, and Escape closes the zoom", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    const faces = () => wrapper.findAll('[data-testid="fc-face"]');
    await faces()[2].trigger("click");
    expect(faces()[2].attributes("aria-pressed")).toBe("true");
    expect(wrapper.find('[data-testid="fc-picked"]').text()).toContain("Face 3 of 3");
    expect(document.querySelector('[data-testid="zoom-popout"]')).toBeNull();
    await faces()[2].trigger("dblclick");
    await flushPromises();
    expect(document.querySelector('[data-testid="zoom-popout"]')).not.toBeNull();
    // Focus left on the face: Escape still closes the zoom, not the dialog.
    faces()[2].element.focus();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    expect(document.querySelector('[data-testid="zoom-popout"]')).toBeNull();
    expect(wrapper.emitted("close")).toBeUndefined();
    wrapper.unmount();
  });

  it("zooms the sidebar thumbnails, stepping through the list each sits in", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    const popout = () => document.querySelector('[data-testid="zoom-popout"]');
    const caption = () => popout()?.querySelector(".zp-cap")?.textContent.trim();
    const key = async (k) => {
      popout().dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true }));
      await flushPromises();
    };

    // The rail: the reference's and the clusters' centres, in rail order.
    await wrapper.findAll('[data-testid="fc-row-face"]')[0].trigger("dblclick");
    await flushPromises();
    expect(caption()).toBe("Reference · face 1 of 3, most typical · 0.90 to the centre · 2★");
    // Cluster 1's centre is the same picture: the zoom shows it once.
    await key("ArrowRight");
    expect(caption()).toBe("Cluster 2 · face 1 of 3, most typical · 0.84 to the centre · unrated");
    await key("Escape");
    expect(popout()).toBeNull();

    // Matched no one. A plain wheel scrolls; Ctrl+wheel up zooms.
    const strip = wrapper.find('[data-testid="fc-strip-face"]');
    const wheel = async (init) => {
      strip.element.dispatchEvent(
        new WheelEvent("wheel", { deltaY: -100, bubbles: true, cancelable: true, ...init }),
      );
      await flushPromises();
    };
    await wheel({});
    expect(popout()).toBeNull();
    await wheel({ ctrlKey: true });
    expect(caption()).toBe("Matched no one · face 1 of 1 · unrated");
    // The picture takes no focus, so closing lands on the field, not <body>.
    await key("Escape");
    expect(document.activeElement.dataset.testid).toBe("fc-face");

    // Left out: face 4 of Cluster 1 sits under the cut.
    await row(wrapper, "Cluster 1").trigger("click");
    await wrapper.find('[data-testid="fc-cut"]').setValue("0.6");
    await wrapper.find('[data-testid="fc-rim-face"]').trigger("dblclick");
    await flushPromises();
    expect(caption()).toBe(
      "Cluster 1 · face 4 of 4, least typical · 0.52 to the centre · 5★",
    );
    await key("Escape");

    // Z on Cluster 1 names Cluster 1, though the reference shares its centre.
    await wrapper.find('[data-testid="fc-rail"]').trigger("keydown", { key: "z" });
    await flushPromises();
    expect(caption()).toMatch(/^Cluster 1 · face 1 of 4, most typical/);
    await key("Escape");

    // Z on the rail zooms the selected cluster's centre.
    await row(wrapper, "Cluster 2").trigger("click");
    await wrapper.find('[data-testid="fc-rail"]').trigger("keydown", { key: "z" });
    await flushPromises();
    expect(caption()).toBe("Cluster 2 · face 1 of 3, most typical · 0.84 to the centre · unrated");
    await key("Escape");
    expect(wrapper.emitted("close")).toBeUndefined();
    wrapper.unmount();
  });

  it("leaves Alt+Z on the rail alone", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    const rail = wrapper.find('[data-testid="fc-rail"]');
    try {
      await rail.trigger("keydown", { key: "z", altKey: true });
      await flushPromises();
      expect(document.querySelector('[data-testid="zoom-popout"]')).toBeNull();
      await rail.trigger("keydown", { key: "z" });
      await flushPromises();
      expect(
        document.querySelector('[data-testid="zoom-popout"]'),
      ).not.toBeNull();
    } finally {
      wrapper.unmount();
    }
  });

  it("leaves Alt+Z on a face alone", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: true }));
    const wrapper = mountDialog();
    await flushPromises();
    const face = wrapper.findAll('[data-testid="fc-face"]')[1];
    try {
      await face.trigger("keydown", { key: "z", altKey: true });
      await flushPromises();
      expect(document.querySelector('[data-testid="zoom-popout"]')).toBeNull();
      await face.trigger("keydown", { key: "z" });
      await flushPromises();
      expect(
        document.querySelector('[data-testid="zoom-popout"]'),
      ).not.toBeNull();
    } finally {
      wrapper.unmount();
    }
  });

  it("zooms the left-out faces behind +n, from the fifth one", async () => {
    const many = clusters({ reference: false });
    many.clusters[0].members = Array.from({ length: 10 }, (_, i) =>
      member(100 + i, Number((0.9 - i * 0.02).toFixed(2))),
    );
    many.clusters[0].size = 10;
    api.getFaceClusters.mockResolvedValue(many);
    const wrapper = mountDialog();
    await flushPromises();
    // Below 0.85, faces 4-10 are left out: four shown, +3.
    await wrapper.find('[data-testid="fc-cut"]').setValue("0.85");
    const more = wrapper.find('[data-testid="fc-more"]');
    expect(more.text()).toBe("+3");
    await more.trigger("click");
    await flushPromises();
    const caption = () =>
      document.querySelector('[data-testid="zoom-popout"] .zp-cap').textContent.trim();
    expect(caption()).toBe("Cluster 1 · face 8 of 10 · 0.76 to the centre · unrated");
    // Stepping back stops at the first face left out, not the field's faces.
    const popout = document.querySelector('[data-testid="zoom-popout"]');
    for (let i = 0; i < 6; i++) {
      popout.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
      await flushPromises();
    }
    expect(caption()).toBe("Cluster 1 · face 4 of 10 · 0.84 to the centre · unrated");
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    wrapper.unmount();
  });

  it("lets the slider reach every face of a cluster longer than the field shows", async () => {
    const many = clusters({ reference: false });
    // 70 faces, 0.90 down to 0.21: only 60 are drawn, the last ten below them.
    many.clusters[0].members = Array.from({ length: 70 }, (_, i) =>
      member(100 + i, Number((0.9 - i * 0.01).toFixed(2))),
    );
    many.clusters[0].size = 70;
    api.getFaceClusters.mockResolvedValue(many);
    const wrapper = mountDialog();
    await flushPromises();
    const slider = wrapper.find('[data-testid="fc-cut"]');
    expect(Number(slider.attributes("min"))).toBeLessThanOrEqual(0.21);
    expect(wrapper.find('[data-testid="fc-count"]').text()).toContain("70 of 70");
    wrapper.unmount();
  });

  it("asks again at another strictness", async () => {
    api.getFaceClusters.mockResolvedValue(clusters({ reference: false }));
    const wrapper = mountDialog();
    await flushPromises();
    expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.45);
    expect(wrapper.find('[data-testid="fc-compare"]').exists()).toBe(false);
    const strict = wrapper
      .find('[data-testid="fc-strictness"]')
      .findAll("button")
      .find((b) => b.text() === "Strict");
    await strict.trigger("click");
    await flushPromises();
    expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.55);
    wrapper.unmount();
  });

  it("centres on a face: every face of the person, ranked against it", async () => {
    api.getFaceClusters.mockImplementation(async (_id, _t, centre) => answer(true, centre));
    const wrapper = mountDialog();
    await flushPromises();
    await centreOn12(wrapper);
    expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.45, 12);
    const faces = wrapper.findAll('[data-testid="fc-face"]');
    expect(faces).toHaveLength(8);
    expect(faces[0].attributes("aria-label")).toBe("Face 1 of 8 · 1.00 to the chosen face");
    expect(wrapper.find('[data-testid="fc-centred-title"]').text()).toContain("Centred on face");
    expect(wrapper.find('[data-testid="fc-uncentre"]').text()).toBe("Back to Cluster 2's centre");
    expect(wrapper.find('[data-testid="fc-compare"]').exists()).toBe(false);
    // The chosen face offers no centring on itself; the others do.
    expect(wrapper.find('[data-testid="fc-centre"]').exists()).toBe(false);
    await faces[2].trigger("click");
    expect(wrapper.find('[data-testid="fc-centre"]').exists()).toBe(true);
    // Zooming a centred face names its place in the centred ranking.
    await faces[2].trigger("dblclick");
    await flushPromises();
    const popout = () => document.querySelector('[data-testid="zoom-popout"]');
    expect(popout().querySelector(".zp-cap").textContent.trim()).toBe(
      "Centred · face 3 of 8 · 0.60 to the chosen face · unrated",
    );
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    // Z on the rail still zooms the selected cluster's own centre.
    await wrapper.find('[data-testid="fc-rail"]').trigger("keydown", { key: "z" });
    await flushPromises();
    expect(popout().querySelector(".zp-cap").textContent.trim()).toBe(
      "Cluster 2 · face 1 of 3, most typical · 0.84 to the centre · unrated",
    );
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    await flushPromises();
    wrapper.unmount();
  });

  it("saves the centred faces round the chosen face, and shows them so", async () => {
    // As the server answers: the saved faces, most like the chosen face first.
    let stored = [1, 2, 3];
    let storedCentre = null;
    api.getFaceClusters.mockImplementation(async (_id, _t, centre) => {
      const body = answer(true, centre);
      if (storedCentre != null) {
        body.reference = {
          ...body.reference,
          members: CENTRED_ON_12.filter((m) => stored.includes(m.picture_id)),
          size: stored.length,
        };
        body.reference_centre = storedCentre;
      }
      return { ...body, reference_cluster: stored };
    });
    api.setReferenceCluster.mockImplementation(async (_id, ids, centre) => {
      stored = ids;
      storedCentre = centre;
    });
    const wrapper = mountDialog();
    await flushPromises();
    await centreOn12(wrapper);
    expect(Number(wrapper.find('[data-testid="fc-cut"]').element.value)).toBe(0.45);
    expect(wrapper.find('[data-testid="fc-count"]').text()).toContain("4 of Wren's 8 faces");
    const pick = wrapper.find('[data-testid="fc-save-centred"]');
    expect(pick.text()).toBe("Make these Wren's reference");
    await pick.trigger("click");
    await flushPromises();
    // Face 2 is Cluster 1's: the centred view reaches across clusters. The
    // chosen face goes with them.
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [12, 11, 2, 13], 12);
    // The dialog moves to the reference's row, the chosen face at its centre.
    expect(wrapper.find('[data-testid="fc-uncentre"]').exists()).toBe(false);
    expect(wrapper.find(".fc-title").text()).toContain("Reference");
    expect(row(wrapper, "Reference").attributes("aria-selected")).toBe("true");
    expect(row(wrapper, "Reference").attributes("aria-label")).toBe("Reference, 4 pictures");
    // The automatic clusters are as they were.
    expect(row(wrapper, "Cluster 2").attributes("aria-label")).toMatch(/^Cluster 2, 3 pictures/);
    const faces = wrapper.findAll('[data-testid="fc-face"]');
    expect(faces[0].attributes("aria-label")).toBe("Face 1 of 4 · 1.00 to the centre");
    expect(wrapper.find('[data-testid="fc-count"]').text()).toContain("4 of 4 pictures count");
    const save = () => wrapper.find('[data-testid="fc-save"]');
    expect(save().attributes("disabled")).toBeDefined();
    // Trimmed there, it keeps the face it was picked round.
    await wrapper.find('[data-testid="fc-cut"]').setValue("0.55");
    expect(save().attributes("disabled")).toBeUndefined();
    await save().trigger("click");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [12, 11, 2], 12);
    expect(wrapper.find('[data-testid="fc-count"]').text()).toContain("3 of 3 pictures count");
    wrapper.unmount();
  });

  it("reopens on exactly the saved faces, round the face they were picked round", async () => {
    // Picked round face 12, across both clusters.
    const body = clusters({ reference: true });
    api.getFaceClusters.mockResolvedValue({
      ...body,
      reference_cluster: [2, 11, 12],
      reference: {
        ...body.reference,
        members: [member(12, 1), member(11, 0.8), member(2, 0.6)],
        size: 3,
      },
      reference_centre: 12,
    });
    const wrapper = mountDialog();
    await flushPromises();
    await wrapper.setProps({ open: false });
    await wrapper.setProps({ open: true });
    await flushPromises();
    const faces = () => wrapper.findAll('[data-testid="fc-face"]');
    const out = () => faces().map((f) => f.classes().includes("fc-face--out"));
    const save = () => wrapper.find('[data-testid="fc-save"]');
    expect(faces()[0].attributes("aria-label")).toBe("Face 1 of 3 · 1.00 to the centre");
    expect(out()).toEqual([false, false, false]);
    expect(wrapper.text()).toContain("3 in the reference");
    expect(save().attributes("disabled")).toBeDefined();
    // The clusters it came from are shown as found.
    expect(row(wrapper, "Cluster 1").attributes("aria-label")).toBe("Cluster 1, 4 pictures");
    await wrapper.find('[data-testid="fc-cut"]').setValue("0.7");
    expect(out()).toEqual([false, false, true]);
    await save().trigger("click");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [12, 11], 12);
    wrapper.unmount();
  });

  it("goes back to the cluster by Back, the selected rail row, or strictness", async () => {
    api.getFaceClusters.mockImplementation(async (_id, _t, centre) => answer(true, centre));
    const wrapper = mountDialog();
    await flushPromises();
    await row(wrapper, "Cluster 2").trigger("click");
    await wrapper.find('[data-testid="fc-cut"]').setValue("0.65");
    const count = () => wrapper.find('[data-testid="fc-count"]').text();
    expect(count()).toContain("2 of 3 pictures count");

    const centred = async () => {
      await centreOn12(wrapper);
      await wrapper.find('[data-testid="fc-cut"]').setValue("0.15");
      expect(count()).toContain("7 of Wren's 8");
    };
    await centred();
    await wrapper.find('[data-testid="fc-uncentre"]').trigger("click");
    expect(count()).toContain("2 of 3 pictures count");
    expect(wrapper.find('[data-testid="fc-cut"]').element.value).toBe("0.65");

    await centred();
    await row(wrapper, "Cluster 2").trigger("click");
    expect(count()).toContain("2 of 3 pictures count");
    expect(wrapper.find('[data-testid="fc-cut"]').element.value).toBe("0.65");

    await centred();
    const loose = wrapper
      .find('[data-testid="fc-strictness"]')
      .findAll("button")
      .find((b) => b.text() === "Loose");
    await loose.trigger("click");
    await flushPromises();
    expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.35);
    expect(wrapper.find('[data-testid="fc-uncentre"]').exists()).toBe(false);
    expect(count()).toContain("3 of 3 pictures count"); // a reload: the reference, as saved
    wrapper.unmount();
  });

  it("centres on the focused face with C, and drops an answer a strictness change outran", async () => {
    let release;
    api.getFaceClusters.mockImplementation((_id, _t, centre) =>
      centre == null
        ? Promise.resolve(answer(true, null))
        : new Promise((resolve) => (release = () => resolve(answer(true, centre)))),
    );
    const wrapper = mountDialog();
    await flushPromises();
    await row(wrapper, "Cluster 2").trigger("click");
    const faces = () => wrapper.findAll('[data-testid="fc-face"]');
    expect(faces()[0].attributes("aria-keyshortcuts")).toBe("Z Enter C");
    await faces()[1].trigger("click");
    faces()[1].element.focus();
    await faces()[1].trigger("keydown", { key: "c" });
    expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.45, 12);
    release();
    await flushPromises();
    expect(faces()).toHaveLength(8);
    // Focus was in the field, so it follows the new centre.
    expect(document.activeElement).toBe(faces()[0].element);

    // Back, centre again, and change strictness before the answer lands.
    await wrapper.find('[data-testid="fc-uncentre"]').trigger("click");
    await faces()[1].trigger("click");
    await faces()[1].trigger("keydown", { key: "C" });
    const strict = wrapper
      .find('[data-testid="fc-strictness"]')
      .findAll("button")
      .find((b) => b.text() === "Strict");
    await strict.trigger("click");
    await flushPromises();
    release();
    await flushPromises();
    expect(wrapper.find('[data-testid="fc-uncentre"]').exists()).toBe(false);
    expect(faces()).toHaveLength(3); // the reference, which leads the rail
    wrapper.unmount();
  });

  it("leaves Alt+C on a face alone", async () => {
    api.getFaceClusters.mockImplementation(async (_id, _t, centre) =>
      answer(true, centre),
    );
    const wrapper = mountDialog();
    await flushPromises();
    await wrapper.findAll('[data-testid="fc-row"]')[1].trigger("click");
    await flushPromises();
    const face = () => wrapper.findAll('[data-testid="fc-face"]')[1];
    const asked = api.getFaceClusters.mock.calls.length;
    try {
      await face().trigger("keydown", { key: "c", altKey: true });
      await flushPromises();
      expect(api.getFaceClusters).toHaveBeenCalledTimes(asked);
      await face().trigger("keydown", { key: "c" });
      await flushPromises();
      expect(api.getFaceClusters).toHaveBeenLastCalledWith(
        7,
        0.45,
        expect.any(Number),
      );
    } finally {
      wrapper.unmount();
    }
  });

  describe("seeded from picked pictures", () => {
    it("leads the rail with Your cluster and keeps the clusters' numbers", async () => {
      api.getFaceClusters.mockResolvedValue(seededAnswer());
      const wrapper = mountSeeded();
      await flushPromises();
      expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.45, null, SEEDS);
      const rows = wrapper.findAll('[data-testid="fc-row"]');
      expect(rows).toHaveLength(4);
      expect(rows[0].attributes("aria-label")).toBe(
        "Your cluster, from your 3 picks, 7 pictures",
      );
      expect(rows[0].attributes("aria-selected")).toBe("true");
      expect(rows[1].attributes("aria-label")).toBe("Reference, 3 pictures");
      expect(rows[2].attributes("aria-label")).toBe("Cluster 1, 4 pictures");
      expect(rows[3].attributes("aria-label")).toMatch(/^Cluster 2, 3 pictures/);
      expect(wrapper.find(".fc-title").text()).toBe("Your cluster");
      // The picks lead the field, so the layout puts them at its centre.
      const faces = wrapper.findAll('[data-testid="fc-face"]');
      expect(faces.slice(0, 3).map((f) => f.classes("fc-face--pin"))).toEqual([true, true, true]);
      expect(faces[2].attributes("aria-label")).toBe(
        "Face 3 of 9 · 0.50 to the centre, picked by you",
      );
      expect(wrapper.find('[data-testid="fc-seeds-ignored"]').text()).toContain(
        "1 of the 4 pictures you picked has no face of Wren, so it is left out.",
      );
      // Each pick in the rail's stack zooms itself.
      await wrapper.findAll(".fc-row__stack img")[1].trigger("dblclick");
      await flushPromises();
      expect(document.querySelector(".zp-cap").textContent.trim()).toMatch(/^Your cluster · picked by you · face 2 of/);
      // The picks lead the row, so its first face is a pick, not its centre.
      expect(document.querySelector(".fc-zoomref .fc-lbl").textContent.trim()).toBe(
        "Your first pick",
      );
      document
        .querySelector('[data-testid="zoom-popout"]')
        .dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await flushPromises();
      // Choosing Cluster 1 shows the first automatic cluster, unchanged.
      await rows[2].trigger("click");
      expect(wrapper.find(".fc-title").text()).toContain("Cluster 1");
      expect(wrapper.findAll('[data-testid="fc-face"]')).toHaveLength(4);
      expect(wrapper.find('[data-testid="fc-seeds-ignored"]').exists()).toBe(false);
      wrapper.unmount();
    });

    it("never cuts a pick, even at the slider's top", async () => {
      api.getFaceClusters.mockResolvedValue(seededAnswer());
      const wrapper = mountSeeded();
      await flushPromises();
      const count = () => wrapper.find('[data-testid="fc-count"]').text();
      // It opens at the farthest pick: every face as close counts.
      expect(wrapper.find('[data-testid="fc-cut"]').element.value).toBe("0.5");
      expect(count()).toBe("5 of 7 pictures count · 1 probably Wren");
      await wrapper.find('[data-testid="fc-cut"]').setValue("0.9");
      for (const face of wrapper.findAll(".fc-face--pin")) {
        expect(face.classes("fc-face--out")).toBe(false);
      }
      expect(wrapper.findAll(".fc-face--pin")).toHaveLength(3);
      expect(count()).toBe("3 of 7 pictures count · 0 probably Wren");
      expect(wrapper.find('[data-testid="fc-add-probable"]').attributes("disabled")).toBeDefined();
      wrapper.unmount();
    });

    it("saves the picks and the person's faces above the cut, never a probable face", async () => {
      api.getFaceClusters.mockResolvedValue(seededAnswer());
      const wrapper = mountSeeded();
      await flushPromises();
      expect(wrapper.findAll('[data-testid="fc-probable"]')).toHaveLength(2);
      await wrapper.find('[data-testid="fc-cut"]').setValue("0.4");
      await wrapper.find('[data-testid="fc-save-seeded"]').trigger("click");
      await flushPromises();
      const [, ids] = api.setReferenceCluster.mock.calls[0];
      expect([...ids].sort((a, b) => a - b)).toEqual([1, 2, 3, 4, 11, 12]);
      wrapper.unmount();
    });

    it("adds only the probable faces above the cut, then reloads with the seeds", async () => {
      api.getFaceClusters.mockResolvedValue(seededAnswer());
      api.addCharacterFacesByFaceId.mockResolvedValue({});
      const wrapper = mountSeeded();
      await flushPromises();
      await wrapper.find('[data-testid="fc-cut"]').setValue("0.6");
      const add = wrapper.find('[data-testid="fc-add-probable"]');
      expect(add.text()).toContain("Add 1 to Wren");
      await add.trigger("click");
      await flushPromises();
      expect(api.addCharacterFacesByFaceId).toHaveBeenCalledWith(7, [500]);
      expect(wrapper.emitted("changed")).toHaveLength(1);
      expect(api.getFaceClusters).toHaveBeenCalledTimes(2);
      expect(api.getFaceClusters).toHaveBeenLastCalledWith(7, 0.45, null, SEEDS);
      // The button went with its faces' reload: focus is on the rail, not <body>.
      await flushPromises();
      expect(document.activeElement).toBe(wrapper.find('[data-testid="fc-rail"]').element);
      wrapper.unmount();
    });

    it("keeps the picks pinned when centred, and offers no centre on a probable face", async () => {
      api.getFaceClusters.mockImplementation(async (_id, _t, centre) => {
        const body = seededAnswer();
        // Against face 3, pick 11 falls far under the 0.45 cut.
        body.centred =
          centre == null
            ? null
            : [member(3, 1), member(1, 0.7), member(2, 0.6), member(12, 0.5), member(11, 0.1)];
        return body;
      });
      const wrapper = mountSeeded();
      await flushPromises();
      const faces = () => wrapper.findAll('[data-testid="fc-face"]');
      // Rank 4 is probable face 50: picked, it has nothing to centre on.
      await faces()[4].trigger("click");
      expect(faces()[4].classes("fc-face--prob")).toBe(true);
      expect(wrapper.find('[data-testid="fc-centre"]').exists()).toBe(false);
      await faces()[4].trigger("keydown", { key: "c" });
      expect(api.getFaceClusters).toHaveBeenCalledTimes(1);
      // Centre on face 3 (rank 3, after the three picks).
      await faces()[3].trigger("click");
      await wrapper.find('[data-testid="fc-centre"]').trigger("click");
      await flushPromises();
      const pick11 = faces().find((f) => f.attributes("aria-label").includes("0.10"));
      expect(pick11.classes("fc-face--out")).toBe(false);
      expect(pick11.classes("fc-face--pin")).toBe(true);
      await wrapper.find('[data-testid="fc-save-centred"]').trigger("click");
      await flushPromises();
      const [, ids] = api.setReferenceCluster.mock.calls[0];
      expect([...ids].sort((a, b) => a - b)).toEqual([1, 2, 3, 11, 12]);
      wrapper.unmount();
    });

    it("shows the picks even when no two faces form a cluster", async () => {
      const body = seededAnswer();
      body.clusters = [];
      body.reference = null;
      api.getFaceClusters.mockResolvedValue(body);
      const wrapper = mountSeeded();
      await flushPromises();
      expect(wrapper.find('[data-testid="fc-none"]').exists()).toBe(false);
      const rows = wrapper.findAll('[data-testid="fc-row"]');
      expect(rows).toHaveLength(1);
      expect(wrapper.find(".fc-title").text()).toBe("Your cluster");
      // The rail cannot step past its one row.
      await wrapper.find('[data-testid="fc-rail"]').trigger("keydown", { key: "ArrowDown" });
      expect(rows[0].attributes("aria-selected")).toBe("true");
      wrapper.unmount();
    });

    it("says so when none of the picks has the person's face", async () => {
      const refuse = (detail) =>
        api.getFaceClusters.mockRejectedValue({ response: { status: 422, data: { detail } } });
      refuse("None of these pictures has this person's face.");
      let wrapper = mountSeeded();
      await flushPromises();
      expect(wrapper.find(".fc-notice").text()).toContain(
        "None of the pictures you picked has Wren's face.",
      );
      wrapper.unmount();
      // Any other refusal says its own reason.
      refuse("At most 500 seeds, not 612.");
      wrapper = mountSeeded();
      await flushPromises();
      expect(wrapper.find(".fc-notice").text()).toContain(
        "Couldn't group Wren's faces. At most 500 seeds, not 612.",
      );
      wrapper.unmount();
    });
  });
});
