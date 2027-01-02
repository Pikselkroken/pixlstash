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
vi.mock("../../api/workflowOperations", () => ({
  listOperationChoices: vi.fn(async () => ({ operations: {} })),
  setOperationChoice: vi.fn(),
}));
vi.mock("../../composables/useComfyuiOpen", async () => {
  const { ref } = await import("vue");
  return {
    openHeldInComfyui: vi.fn(),
    useComfyuiOpen: () => ({ canOpenComfyui: ref(false) }),
  };
});

import OperationWorkflowsPanel from "./OperationWorkflowsPanel.vue";
import { setOperationChoice } from "../../api/workflowOperations";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { useWorkflowOperationsStore } from "../../stores/useWorkflowOperationsStore";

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

describe("OperationWorkflowsPanel's own list", () => {
  const listed = ["a", "b", "c"];

  // Of two rows that trade places Vue moves the one that goes up. So the refused
  // row goes down here, and loses the focus when it comes back up.
  it.each([
    ["saved", 2, "ArrowUp", ["a", "c", "b"], ["a", "c", "b"]],
    ["refused", 0, "ArrowDown", ["b", "a", "c"], listed],
  ])(
    "keeps the focus on the handle of a row whose move is %s",
    async (outcome, index, key, shown, order) => {
      setActivePinia(createPinia());
      const store = useWorkflowsStore();
      store.cards = listed.map((id) => ({ ...sheet(id, id), built_in: false }));
      store.loaded = true;
      const operations = useWorkflowOperationsStore();
      operations.choices = {
        ...operations.choices,
        character_sheet: { listed, off: [], default_id: null },
      };
      let settle;
      setOperationChoice.mockImplementation(
        (id, choice) =>
          new Promise((resolve, reject) => {
            settle = () =>
              outcome === "saved"
                ? resolve({ operations: { [id]: choice } })
                : reject(new Error("refused"));
          }),
      );
      const wrapper = mount(OperationWorkflowsPanel, {
        props: { operation: "character_sheet" },
        attachTo: document.body,
        global: {
          stubs: { Tooltip: true, "v-icon": true, "v-checkbox-btn": true },
        },
      });
      await flushPromises();
      const handles = () => wrapper.findAll("button.owp-handle");
      const names = () =>
        handles().map(
          (handle) => handle.attributes("aria-label").split(/[ :]/)[1],
        );
      const handle = handles()[index].element;
      handle.focus();

      await handles()[index].trigger("keydown", { key, altKey: true });
      await flushPromises();
      expect(names()).toEqual(shown);
      expect(document.activeElement).toBe(handle);
      settle();
      await flushPromises();
      expect(names()).toEqual(order);
      expect(document.activeElement).toBe(handle);
      wrapper.unmount();
    },
  );
});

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
