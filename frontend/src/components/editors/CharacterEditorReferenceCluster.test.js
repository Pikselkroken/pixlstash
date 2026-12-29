// Edit person: the reference is picked from a drop-down in the Reference
// Images header: a whole cluster, any picture set (linked), or automatic.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});

const api = vi.hoisted(() => ({
  createCharacter: vi.fn(),
  patchCharacter: vi.fn(),
  getReferencePictures: vi.fn(async () => ({ reference_picture_ids: [] })),
  getFaceClusters: vi.fn(),
  setReferenceCluster: vi.fn(async () => ({ picture_ids: [] })),
  setReferenceSet: vi.fn(async () => ({ set_id: null })),
}));
const sets = vi.hoisted(() => ({
  listPictureSets: vi.fn(async () => [
    { id: 40, name: "Training Set #2", picture_count: 25 },
    // Never offered: the hidden reference set and the cluster's own set.
    { id: 41, name: "reference_pictures", reference_character: { id: 7 } },
    { id: 42, name: "Wren reference", parent_character_id: 7 },
  ]),
}));
vi.mock("../../api/pictureSets", () => sets);
vi.mock("../../api/characters", () => api);
vi.mock("../../api/pictures", () => ({
  listPicturesByIds: vi.fn(async () => []),
  pictureThumbnailUrl: (id) => `/thumb/${id}.webp`,
}));
vi.mock("../../api/modelShelf", () => ({ listAdapters: vi.fn(async () => []) }));

import CharacterEditor from "./CharacterEditor.vue";

const cluster = (ids, extra = {}) => ({
  members: ids.map((picture_id) => ({ picture_id, centrality: 0.8, score: null })),
  size: ids.length,
  cohesion: 0.6,
  reference_share: 0,
  is_reference: false,
  similarity_to_reference: 0.5,
  from_sheets: false,
  ...extra,
});

beforeEach(() => {
  vi.clearAllMocks();
  setActivePinia(createPinia());
});

describe("CharacterEditor reference cluster", () => {
  it("sets a whole cluster, or none, from the drop-down", async () => {
    api.getFaceClusters.mockResolvedValue({
      faces: 7,
      reference_cluster: [1, 2, 3],
      clusters: [cluster([1, 2, 3], { is_reference: true }), cluster([4, 5, 6])],
      unclustered: [],
    });
    const wrapper = mount(CharacterEditor, {
      props: { open: true, character: { id: 7, name: "Wren", project_ids: [] } },
      global: { stubs: { teleport: true } },
      attachTo: document.body,
    });
    await flushPromises();
    expect(api.getFaceClusters).toHaveBeenCalledWith(7, 0.45);
    const select = wrapper.find('[data-testid="editor-reference-cluster"] select');
    // The picked cluster is listed as itself, not as the automatic cluster
    // that holds most of it.
    expect(select.element.value).toBe("picked");
    // At the top of the Clusters group, above the automatic ones.
    const clusters = select.find('optgroup[label="Clusters"]');
    expect(clusters.findAll("option").map((o) => o.element.value)).toEqual([
      "picked",
      "c0",
      "c1",
    ]);
    expect(clusters.find('option[value="picked"]').text()).toBe(
      "Reference cluster · 3 pictures",
    );
    await select.setValue("c1");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, [4, 5, 6]);
    await select.setValue("auto");
    await flushPromises();
    expect(api.setReferenceCluster).toHaveBeenLastCalledWith(7, []);
    wrapper.unmount();
  });

  it("lists a cluster picked into a set as the reference cluster, not a set", async () => {
    // Set 42 holds the picked cluster but was made before the server kept
    // its id: the rows still say the reference is the cluster.
    api.getFaceClusters.mockResolvedValue({
      faces: 7,
      reference_cluster: [1, 2, 3],
      reference_set_id: 42,
      reference_cluster_set_id: null,
      reference_is_cluster: true,
      clusters: [cluster([1, 2, 3, 4])],
      unclustered: [],
    });
    const wrapper = mount(CharacterEditor, {
      props: { open: true, character: { id: 7, name: "Wren", project_ids: [] } },
      global: { stubs: { teleport: true } },
      attachTo: document.body,
    });
    await flushPromises();
    const select = wrapper.find('[data-testid="editor-reference-cluster"] select');
    expect(select.element.value).toBe("picked");
    const sets = select.find('optgroup[label="Sets"]');
    expect(sets.findAll("option").map((o) => o.element.value)).toEqual(["s40"]);
    wrapper.unmount();
  });

  it("links any set, and shows the linked one as picked", async () => {
    api.getFaceClusters.mockResolvedValue({
      faces: 7,
      reference_cluster: null,
      reference_set_id: null,
      reference_cluster_set_id: 42,
      clusters: [cluster([1, 2, 3])],
      unclustered: [],
    });
    const wrapper = mount(CharacterEditor, {
      props: { open: true, character: { id: 7, name: "Wren", project_ids: [] } },
      global: { stubs: { teleport: true } },
      attachTo: document.body,
    });
    await flushPromises();
    const select = wrapper.find('[data-testid="editor-reference-cluster"] select');
    const offered = select.findAll("option").map((o) => o.element.value);
    expect(offered).toContain("s40");
    expect(offered).not.toContain("s41");
    expect(offered).not.toContain("s42");
    api.getFaceClusters.mockResolvedValue({
      faces: 7,
      reference_cluster: [1, 2],
      reference_set_id: 40,
      reference_cluster_set_id: 42,
      clusters: [cluster([1, 2, 3], { is_reference: true })],
      unclustered: [],
    });
    await select.setValue("s40");
    await flushPromises();
    expect(api.setReferenceSet).toHaveBeenLastCalledWith(7, 40);
    expect(api.setReferenceCluster).not.toHaveBeenCalled();
    // Linked to the set, even though cluster 1 holds most of it.
    expect(select.element.value).toBe("s40");
    wrapper.unmount();
  });
});
