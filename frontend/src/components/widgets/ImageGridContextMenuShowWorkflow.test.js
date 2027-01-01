// "Show all from this workflow" in the context menu (#4067).
//
// The entry reads the right-clicked picture's workflow when the menu opens and
// hands `{id, name}` to the Workflow tab's own arrival (`showPictures`). What
// matters is that it never offers a filter it cannot make: with no workflow,
// or while the read is out, it is greyed with the reason.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { setActivePinia, createPinia } from "pinia";
import { mount, flushPromises } from "@vue/test-utils";

vi.mock("../../utils/apiClient", async () => {
  const { ref } = await import("vue");
  return {
    API_BASE_URL: "/api/v1",
    apiClient: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
    isReadOnly: ref(false),
    onSessionReset: () => () => {},
    sessionContext: ref(null),
  };
});
vi.mock("../../api/comfyui", () => ({ getPictureRecipe: vi.fn() }));
vi.mock("../../api/workflows", () => ({ getWorkflowCard: vi.fn() }));

const routerPush = vi.fn();
vi.mock("vue-router", () => ({ useRouter: () => ({ push: routerPush }) }));

import { getPictureRecipe } from "../../api/comfyui";
import { getWorkflowCard } from "../../api/workflows";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { useFilterStore } from "../../stores/useFilterStore";
import { useWorkflowPictures } from "../../composables/useWorkflowPictures";
import ImageGridContextMenu from "./ImageGridContextMenu.vue";

const TooltipStub = {
  name: "Tooltip",
  props: ["text", "activator"],
  template: '<span class="tip" :data-text="text"><slot name="activator" :props="{}" /></span>',
};

function mountMenu(props = {}) {
  return mount(ImageGridContextMenu, {
    props: {
      scrapheapPicturesId: "SCRAPHEAP",
      backendUrl: "http://x",
      visible: true,
      selectedCharacter: "ALL",
      selectedImageIds: [42],
      contextImage: { id: 42, format: "png", faces: [] },
      ...props,
    },
    global: {
      stubs: {
        Tooltip: TooltipStub,
        "v-icon": true,
        teleport: true,
        AddToEntityControl: true,
        OpenWithMenu: true,
        EditStackMenu: true,
      },
    },
  });
}

/** The entry, opening the grid menu's Find & compare group to reach it. */
async function entry(wrapper) {
  const find = wrapper.find('[data-group="find"]');
  if (find.exists()) {
    await find.trigger("mouseenter");
  }
  return wrapper.find('[data-testid="show-workflow-pictures"]');
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.mocked(getPictureRecipe).mockReset();
  vi.mocked(getWorkflowCard).mockReset();
  routerPush.mockReset();
});

describe("Show all from this workflow", () => {
  it("emits the picture's workflow id and its card name", async () => {
    getPictureRecipe.mockResolvedValue({ summary: {}, workflow_id: "wf-7" });
    getWorkflowCard.mockResolvedValue({ card: { id: "wf-7", name: "Portraits" } });
    const wrapper = mountMenu();
    await flushPromises();

    expect(getPictureRecipe).toHaveBeenCalledWith(42, expect.objectContaining({ preflight: false }));
    const button = await entry(wrapper);
    expect(button.attributes("disabled")).toBeUndefined();
    expect(button.find(".tip").attributes("data-text")).toBe(
      "Show every picture made by the same workflow",
    );

    await button.trigger("click");
    await flushPromises();
    expect(wrapper.emitted("close")).toBeTruthy();
    expect(wrapper.emitted("show-workflow-pictures")).toEqual([
      [{ id: "wf-7", name: "Portraits" }],
    ]);
  });

  it("takes the name from the loaded workflow cards without a read", async () => {
    getPictureRecipe.mockResolvedValue({ workflow_id: "wf-7" });
    useWorkflowsStore().cards = [{ id: "wf-7", name: "Cached name" }];
    const wrapper = mountMenu();
    await flushPromises();

    await (await entry(wrapper)).trigger("click");
    await flushPromises();
    expect(getWorkflowCard).not.toHaveBeenCalled();
    expect(wrapper.emitted("show-workflow-pictures")).toEqual([
      [{ id: "wf-7", name: "Cached name" }],
    ]);
  });

  it("falls back to the id when the card's name cannot be read", async () => {
    getPictureRecipe.mockResolvedValue({ workflow_id: "wf-7" });
    getWorkflowCard.mockRejectedValue(new Error("gone"));
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const wrapper = mountMenu();
    await flushPromises();

    await (await entry(wrapper)).trigger("click");
    await flushPromises();
    expect(wrapper.emitted("show-workflow-pictures")).toEqual([
      [{ id: "wf-7", name: "wf-7" }],
    ]);
  });

  it.each([
    ["a null workflow_id", { summary: {}, workflow_id: null }],
    ["no workflow_id at all", { summary: {} }],
    ["no recipe (not generated)", { reason: "no_prompt_chunk", workflow_id: "wf-7" }],
  ])("is greyed for %s and filters nothing", async (_, body) => {
    getPictureRecipe.mockResolvedValue(body);
    const wrapper = mountMenu();
    await flushPromises();

    const button = await entry(wrapper);
    expect(button.attributes("disabled")).toBeDefined();
    expect(button.find(".tip").attributes("data-text")).toBe(
      "This picture has no workflow recorded",
    );
    await button.trigger("click");
    await flushPromises();
    expect(wrapper.emitted("show-workflow-pictures")).toBeUndefined();
  });

  it("is greyed while the read is out, and when it fails", async () => {
    let fail;
    getPictureRecipe.mockReturnValue(new Promise((_, reject) => (fail = reject)));
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const wrapper = mountMenu();
    await flushPromises();

    let button = await entry(wrapper);
    expect(button.attributes("disabled")).toBeDefined();
    expect(button.find(".tip").attributes("data-text")).toBe(
      "Looking up this picture's workflow…",
    );

    fail(new Error("server down"));
    await flushPromises();
    button = await entry(wrapper);
    expect(button.attributes("disabled")).toBeDefined();
    expect(button.find(".tip").attributes("data-text")).toBe(
      "Could not read this picture's workflow",
    );
  });

  it("is not offered over a selection of several pictures, and reads nothing", async () => {
    const wrapper = mountMenu({ selectedImageIds: [42, 43] });
    await flushPromises();

    expect((await entry(wrapper)).exists()).toBe(false);
    expect(getPictureRecipe).not.toHaveBeenCalled();
  });

  it("does not let a slow read for the last picture stand for this one", async () => {
    let first;
    getPictureRecipe
      .mockReturnValueOnce(new Promise((resolve) => (first = resolve)))
      .mockResolvedValueOnce({ workflow_id: null });
    const wrapper = mountMenu();
    await flushPromises();
    await wrapper.setProps({ contextImage: { id: 43, format: "png", faces: [] } });
    await flushPromises();

    first({ workflow_id: "wf-7" });
    await flushPromises();
    expect((await entry(wrapper)).attributes("disabled")).toBeDefined();
  });

  it("is offered in the lightbox menu too", async () => {
    getPictureRecipe.mockResolvedValue({ workflow_id: "wf-7" });
    getWorkflowCard.mockResolvedValue({ card: { id: "wf-7", name: "Portraits" } });
    const wrapper = mountMenu({
      lightboxMode: true,
      contextImage: { id: 42, format: "png", faces: [], copyAvailable: true },
    });
    await flushPromises();

    const button = await entry(wrapper);
    expect(button.text()).toContain("Show all from this workflow");
    await button.trigger("click");
    await flushPromises();
    expect(wrapper.emitted("show-workflow-pictures")).toEqual([
      [{ id: "wf-7", name: "Portraits" }],
    ]);
  });
});

// The payload the menu emits is what ImageGrid hands to `showPictures`: it
// must land as the Workflow chip the strip can remove.
describe("the emitted workflow, handed to showPictures", () => {
  it("filters the grid to that workflow and goes to All Pictures", () => {
    const { showPictures } = useWorkflowPictures();
    showPictures({ id: "wf-7", name: "Portraits" });
    expect(useFilterStore().workflowFilter).toEqual([
      { id: "wf-7", name: "Portraits" },
    ]);
    expect(routerPush).toHaveBeenCalledWith("/");
  });
});
