// An operation's page turning a workflow that does not fit into one that does:
// Convert on a named copy, Clone & edit where the change fails, and neither on
// a row that needs none.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { ref } from "vue";

vi.mock("vuetify/components", async () => {
  const { vuetifyComponentStubs } = await import("../../testing/vuetifyStubs");
  return vuetifyComponentStubs();
});
const push = vi.fn();
vi.mock("vue-router", () => ({ useRouter: () => ({ push }) }));

const api = vi.hoisted(() => ({
  preflightWorkflowRun: vi.fn(),
  getWorkflowCard: vi.fn(),
  duplicateWorkflow: vi.fn(),
  deleteWorkflow: vi.fn(),
  inpaintCopyWorkflow: vi.fn(),
  outpaintCopyWorkflow: vi.fn(),
  faceDetailerCopyWorkflow: vi.fn(),
  sheetCopyWorkflow: vi.fn(),
}));
vi.mock("../../api/workflows", () => api);
const operationsApi = vi.hoisted(() => ({
  listOperationChoices: vi.fn(),
  setOperationChoice: vi.fn(),
}));
vi.mock("../../api/workflowOperations", () => operationsApi);
const openHeldInComfyui = vi.hoisted(() => vi.fn());
vi.mock("../../composables/useComfyuiOpen", () => ({
  openHeldInComfyui,
  useComfyuiOpen: () => ({ canOpenComfyui: ref(true) }),
}));

import OperationWorkflowsPanel from "./OperationWorkflowsPanel.vue";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";

const FITS = { groups: [{ reasons: [] }] };
const reasons = (...list) => ({ groups: [{ reasons: list }] });
const refusal = (status, detail) =>
  Object.assign(new Error(String(status)), { response: { status, data: { detail } } });

const CARDS = [
  { id: "garden", name: "Garden repaint", type: "inpaint" },
  { id: "lake", name: "Lakeside refined", type: "img2img" },
  { id: "draft", name: "From a template", type: "img2img", draft: true },
];

async function page(operation, cards = CARDS) {
  const store = useWorkflowsStore();
  store.cards = cards;
  store.loaded = true;
  store.invalidate = vi.fn();
  const wrapper = mount(OperationWorkflowsPanel, {
    props: { operation },
    global: {
      stubs: {
        Tooltip: true,
        AppDialog: {
          props: { open: Boolean, title: String },
          emits: ["close", "accept"],
          template:
            '<form v-if="open" class="ask" :data-title="title"><slot /><slot name="footer" /></form>',
        },
      },
    },
  });
  await flushPromises();
  return wrapper;
}

const row = (wrapper, name) =>
  wrapper.findAll(".owp-row").find((el) => el.find(".owp-name").text() === name);
const action = (wrapper, name) =>
  row(wrapper, name).find('[data-testid="operation-action"]');
const label = (button) => button.find(".app-btn__label").text();
const said = () => useNoticeStore().notices.at(-1);

/** Press a row's button, type *name* when given, and accept. */
async function press(wrapper, rowName, name) {
  await action(wrapper, rowName).trigger("click");
  const field = wrapper.find(".ask input");
  const suggested = field.element.value;
  if (name !== undefined) await field.setValue(name);
  await wrapper.find('[data-testid="operation-accept"]').trigger("click");
  await flushPromises();
  return suggested;
}

beforeEach(() => {
  setActivePinia(createPinia());
  localStorage.clear();
  vi.resetAllMocks();
  api.preflightWorkflowRun.mockResolvedValue(FITS);
  operationsApi.setOperationChoice.mockImplementation(async (id, choice) => ({
    operations: { [id]: choice },
  }));
});

describe("OperationWorkflowsPanel, Convert", () => {
  it("is on what does not fit, whatever it is, and not on what fits, lacks a model or is a draft", async () => {
    api.preflightWorkflowRun.mockImplementation(async ({ workflow_id }) =>
      workflow_id === "lacks" ? reasons({ code: "missing_models", models: [] }) : FITS,
    );
    const wrapper = await page("outpaint", [
      ...CARDS,
      { id: "clip", name: "Rain loop", type: "video" },
      { id: "wide", name: "Wide postcard", type: "outpaint" },
      { id: "lacks", name: "No model yet", type: "outpaint" },
    ]);
    for (const name of ["Garden repaint", "Lakeside refined", "Rain loop"]) {
      expect(label(action(wrapper, name)), name).toBe("Convert");
    }
    for (const name of ["Wide postcard", "No model yet", "From a template"]) {
      expect(action(wrapper, name).exists(), name).toBe(false);
    }
  });

  it("names the copy after the old one and the operation, with a number when that is taken", async () => {
    api.outpaintCopyWorkflow.mockResolvedValue({ name: "Mine", workflow_id: "new" });
    api.getWorkflowCard.mockResolvedValue({ card: { id: "new", type: "outpaint" } });
    const wrapper = await page("outpaint", [
      ...CARDS,
      { id: "t", name: "Garden repaint (outpaint)", type: "outpaint" },
    ]);
    expect(await press(wrapper, "Garden repaint", " Mine ")).toBe(
      "Garden repaint (outpaint) 2",
    );
    expect(api.outpaintCopyWorkflow).toHaveBeenCalledWith("garden", "Mine");
  });

  it("puts a copy that fits on the menu, after what is listed", async () => {
    api.outpaintCopyWorkflow.mockResolvedValue({ name: "Mine", workflow_id: "new" });
    api.getWorkflowCard.mockResolvedValue({ card: { id: "new", type: "outpaint" } });
    const wrapper = await page("outpaint");
    await press(wrapper, "Garden repaint");
    expect(operationsApi.setOperationChoice).toHaveBeenCalledWith(
      "outpaint",
      expect.objectContaining({ listed: ["new"] }),
    );
    expect(said()).toMatchObject({
      level: "success",
      text: "Converted as Mine. It is in the Outpaint menu now.",
    });
    expect(api.deleteWorkflow).not.toHaveBeenCalled();
  });

  it("does not say the copy is in the menu when the menu could not be saved", async () => {
    api.outpaintCopyWorkflow.mockResolvedValue({ name: "Mine", workflow_id: "new" });
    api.getWorkflowCard.mockResolvedValue({ card: { id: "new", type: "outpaint" } });
    operationsApi.setOperationChoice.mockRejectedValue(refusal(500, "The disk is full."));
    const wrapper = await page("outpaint");
    await press(wrapper, "Garden repaint");
    const texts = useNoticeStore().notices.map((notice) => notice.text);
    expect(texts).toContain("The disk is full.");
    expect(texts).toContain("Converted as Mine. Tick it to list it in the Outpaint menu.");
  });

  it("counts a copy that only lacks a model as a success", async () => {
    api.outpaintCopyWorkflow.mockResolvedValue({ name: "Mine", workflow_id: "new" });
    api.getWorkflowCard.mockResolvedValue({ card: { id: "new", type: "outpaint" } });
    const wrapper = await page("outpaint");
    api.preflightWorkflowRun.mockResolvedValue(reasons({ code: "missing_models" }));
    await press(wrapper, "Garden repaint");
    expect(said().level).toBe("success");
    expect(api.deleteWorkflow).not.toHaveBeenCalled();
  });

  it("says why a change failed, and turns into Clone & edit with the name that was typed", async () => {
    api.inpaintCopyWorkflow.mockRejectedValue(refusal(422, "It samples in 2 passes."));
    const wrapper = await page("inpaint");
    await press(wrapper, "Lakeside refined", "Lake, masked");
    expect(said()).toMatchObject({
      level: "error",
      text:
        "Could not convert Lakeside refined. It samples in 2 passes. " +
        "Use Clone & edit to change a copy in ComfyUI.",
    });
    expect(operationsApi.setOperationChoice).not.toHaveBeenCalled();
    expect(label(action(wrapper, "Lakeside refined"))).toBe("Clone & edit");
    // The name is offered again, and goes to the clone with the operation.
    expect(await press(wrapper, "Lakeside refined")).toBe("Lake, masked");
    const [copy, , linkOf] = openHeldInComfyui.mock.calls[0];
    copy();
    expect(api.duplicateWorkflow).toHaveBeenCalledWith("lake", undefined, {
      name: "Lake, masked",
      operation: "inpaint",
    });
    expect(linkOf({ workflow_id: "manual:x" })).toEqual({
      pixlstash_workflow: "manual:x",
      pixlstash_guide: "inpaint",
      pixlstash_guide_why: "It samples in 2 passes.",
    });
  });

  it("cuts a long reason to what the desktop app lets through", async () => {
    api.inpaintCopyWorkflow.mockRejectedValue(refusal(422, "w".repeat(500)));
    const wrapper = await page("inpaint");
    await press(wrapper, "Lakeside refined");
    await press(wrapper, "Lakeside refined");
    const linkOf = openHeldInComfyui.mock.calls[0][2];
    expect(linkOf({ workflow_id: "manual:x" }).pixlstash_guide_why).toBe("w".repeat(200));
  });

  it("stays Clone & edit over a reload, until the workflow changes", async () => {
    api.inpaintCopyWorkflow.mockRejectedValue(refusal(422, "No."));
    const first = await page("inpaint");
    await press(first, "Lakeside refined");
    first.unmount();
    const again = await page("inpaint");
    expect(label(action(again, "Lakeside refined"))).toBe("Clone & edit");
    again.unmount();
    const changed = CARDS.map((c) => (c.id === "lake" ? { ...c, version: 2 } : c));
    const after = await page("inpaint", changed);
    expect(label(action(after, "Lakeside refined"))).toBe("Convert");
  });

  it("takes away a copy that still does not fit", async () => {
    api.sheetCopyWorkflow.mockResolvedValue({ name: "Mine", workflow_id: "new" });
    api.getWorkflowCard.mockResolvedValue({
      card: { id: "new", type: "img2img", reference_inputs: 1 },
    });
    const wrapper = await page("character_sheet");
    await press(wrapper, "Lakeside refined");
    expect(api.deleteWorkflow).toHaveBeenCalledWith("new");
    expect(said().text).toContain("Model can't keep the person");
    expect(label(action(wrapper, "Lakeside refined"))).toBe("Clone & edit");
  });

  it("keeps Convert when the server could not be asked", async () => {
    api.inpaintCopyWorkflow.mockRejectedValue(refusal(500, "The disk is full."));
    const wrapper = await page("inpaint");
    await press(wrapper, "Lakeside refined");
    expect(said()).toMatchObject({ level: "error", text: "The disk is full." });
    expect(label(action(wrapper, "Lakeside refined"))).toBe("Convert");
  });

  it("starts on Clone & edit where there is no converter, with no failure to report", async () => {
    const wrapper = await page("img2img", [
      { id: "rain", name: "Rain loop", type: "video" },
    ]);
    expect(label(action(wrapper, "Rain loop"))).toBe("Clone & edit");
    await press(wrapper, "Rain loop");
    const linkOf = openHeldInComfyui.mock.calls[0][2];
    expect(linkOf({ workflow_id: "manual:x" })).toEqual({
      pixlstash_workflow: "manual:x",
      pixlstash_guide: "img2img",
    });
  });

  it("converts to a face detailer, which counts once its card says it is one", async () => {
    api.faceDetailerCopyWorkflow.mockResolvedValue({ name: "Mine", workflow_id: "new" });
    api.getWorkflowCard.mockResolvedValue({ card: { id: "new", type: "detailer" } });
    const wrapper = await page("face_detailer");
    await press(wrapper, "Lakeside refined", "Mine");
    expect(api.faceDetailerCopyWorkflow).toHaveBeenCalledWith("lake", "Mine");
    expect(said().text).toBe("Converted as Mine. It is in the Face detailer menu now.");
  });

  it("does not accept an empty or an over-long name", async () => {
    const wrapper = await page("outpaint");
    for (const name of ["  ", "x".repeat(201)]) {
      await press(wrapper, "Garden repaint", name);
    }
    expect(api.outpaintCopyWorkflow).not.toHaveBeenCalled();
  });

  it("links to the operation's own guide entry", async () => {
    const wrapper = await page("object_sheet");
    const button = wrapper.find('[data-testid="operation-guide"]');
    expect(label(button)).toBe("Object sheet guide");
    await button.trigger("click");
    expect(push).toHaveBeenCalledWith({
      path: "/guide/build-workflows",
      query: { view: "docs", task: "item-sheet-workflow" },
    });
  });
});
