// An operation's page lists only PixlStash's own workflows that fit: one a
// check finds does not fit is not shown, since the dialog would not offer it.

import { describe, it, expect, vi, beforeEach } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";

const SIZED = new Set(["sized"]);

vi.mock("../../api/workflows", () => ({
  duplicateWorkflow: vi.fn(),
  inpaintCopyWorkflow: vi.fn(),
  outpaintCopyWorkflow: vi.fn(),
  faceDetailerCopyWorkflow: vi.fn(),
  sheetCopyWorkflow: vi.fn(),
  deleteWorkflow: vi.fn(),
  getWorkflowCard: vi.fn(async (id) => ({
    card: {
      defaults: SIZED.has(id) ? [{ input_name: "width" }, { input_name: "height" }] : [],
    },
  })),
  preflightWorkflowRun: vi.fn(async () => ({ groups: [] })),
}));
vi.mock("../../composables/useComfyuiOpen", async () => {
  const { ref } = await import("vue");
  return {
    openHeldInComfyui: vi.fn(),
    useComfyuiOpen: () => ({ canOpenComfyui: ref(false) }),
  };
});

import OperationWorkflowsPanel from "./OperationWorkflowsPanel.vue";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";

const sheet = (id, name) => ({
  id,
  name,
  built_in: true,
  type: "txt2img",
  reference_inputs: 0,
  sheet_layout: "grid",
});

async function builtInRows(cards) {
  setActivePinia(createPinia());
  const store = useWorkflowsStore();
  store.cards = cards;
  store.loaded = true;
  const wrapper = mount(OperationWorkflowsPanel, {
    props: { operation: "character_sheet" },
    global: { stubs: { Tooltip: true, "v-icon": true, "v-checkbox-btn": true } },
  });
  await flushPromises();
  const box = wrapper.find(".owp-body > ul.owp-box:nth-child(2)");
  return {
    names: box.exists() ? box.findAll(".owp-name").map((n) => n.text()) : [],
    empty: wrapper.find(".owp-empty").text(),
  };
}

describe("OperationWorkflowsPanel's PixlStash section", () => {
  beforeEach(() => window.localStorage.clear());

  it("hides a built-in its check found does not fit", async () => {
    const { names } = await builtInRows([
      sheet("sized", "Sheet with a size"),
      sheet("sizeless", "Sheet with no size"),
    ]);
    expect(names).toEqual(["Sheet with a size"]);
  });

  it("says none fits when every built-in was hidden", async () => {
    const { names, empty } = await builtInRows([sheet("sizeless", "No size")]);
    expect(names).toEqual([]);
    expect(empty).toBe("None of PixlStash's own fits here yet.");
  });
});

describe("OperationWorkflowsPanel's other workflows", () => {
  beforeEach(() => window.localStorage.clear());

  it("finds each word of the Workflows search on its own, in any order", async () => {
    setActivePinia(createPinia());
    const store = useWorkflowsStore();
    store.cards = [
      { ...sheet("mine", "Portrait sheet, mine"), built_in: false },
      { ...sheet("theirs", "Landscape sheet"), built_in: false },
    ];
    store.loaded = true;
    store.setFilters({ name: "mine portrait" });
    const wrapper = mount(OperationWorkflowsPanel, {
      props: { operation: "character_sheet" },
      global: { stubs: { Tooltip: true, "v-icon": true, "v-checkbox-btn": true } },
    });
    await flushPromises();
    expect(wrapper.findAll(".owp-name").map((n) => n.text())).toEqual([
      "Portrait sheet, mine",
    ]);
  });
});
