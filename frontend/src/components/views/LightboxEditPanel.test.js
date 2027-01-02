// The lightbox Edit tab's body (#1381): which workflows it lists, what Run
// sends, and that the lightbox stays on the original afterwards.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enableAutoUnmount, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { markRaw, reactive, ref } from "vue";

const listWorkflowCards = vi.fn();
const runWorkflowCard = vi.fn();
const preflightWorkflowRun = vi.fn();
vi.mock("../../api/workflows", () => ({
  listWorkflowCards: (...a) => listWorkflowCards(...a),
  preflightWorkflowRun: (...a) => preflightWorkflowRun(...a),
  runWorkflowCard: (...a) => runWorkflowCard(...a),
}));
// The Inpaint and Outpaint menus as the owner ticked them on their pages:
// every inpaint and outpaint workflow these tests use, unless a test says.
const TICKED = ["i2", "fill", "fill2", "out", "out2"];
// The Image to Image menu likewise: every img2img workflow these tests use.
const TICKED_I2I = ["i2i", "p", ...Array.from({ length: 12 }, (_, i) => `e${i}`)];
const listOperationChoices = vi.fn();
vi.mock("../../api/workflowOperations", () => ({
  listOperationChoices: (...a) => listOperationChoices(...a),
}));
function tick(inpaint, outpaint = inpaint, img2img = TICKED_I2I) {
  listOperationChoices.mockResolvedValue({
    operations: {
      img2img: { listed: img2img, off: [], default_id: null },
      inpaint: { listed: inpaint, off: [], default_id: null },
      outpaint: { listed: outpaint, off: [], default_id: null },
    },
  });
}
vi.mock("../../api/pictures", () => ({
  getPictureMetadata: vi.fn(async () => ({ stack_id: null })),
  pictureThumbnailUrl: (id) => `/thumb/${id}`,
}));
vi.mock("../../api/stacks", () => ({
  listStackPictures: vi.fn(async () => []),
}));
vi.mock("../../api/comfyui", () => ({
  getNodePack: vi.fn(),
  installNodePack: vi.fn(),
}));
const push = vi.fn();
vi.mock("vue-router", () => ({ useRouter: () => ({ push }) }));
vi.mock("../../utils/apiClient", () => ({
  onSessionReset: () => () => {},
}));

import { resetFoldSections } from "../../composables/useFoldSections";
import LightboxEditPanel from "./LightboxEditPanel.vue";
import { useRunDialogStore } from "../../stores/useRunDialogStore";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useTasksStore } from "../../stores/useTasksStore";

enableAutoUnmount(afterEach);

// The gear beside Run: More settings.
const MORE = '[data-testid="edit-more-settings"]';

const CARDS = [
  { id: "t2i", name: "Portrait", type: "txt2img", type_label: "Text to Image" },
  { id: "up", name: "4x", type: "upscale", type_label: "Upscale" },
  { id: "out", name: "Widen", type: "outpaint", type_label: "Outpaint" },
  { id: "i2i", name: "Relight", type: "img2img", type_label: "Image to Image" },
];

// Enough edit cards that the picker offers its find field.
const MANY = Array.from({ length: 12 }, (_, i) => ({
  id: `e${i}`,
  name: i === 7 ? "Stormy sky" : `Edit ${i}`,
  type: "img2img",
  type_label: "Image to Image",
}));

const checkedRow = (wrapper) =>
  wrapper.find("[role=menuitemradio][aria-checked=true]").text();

const flush = () => new Promise((r) => setTimeout(r, 0));

async function mountPanel({ slots, ...extra } = {}) {
  const wrapper = mount(LightboxEditPanel, {
    props: { pictureId: 7, active: true, ...extra },
    slots,
    global: {
      stubs: {
        // `emits`, or the native click falls through as a second one.
        AppButton: {
          emits: ["click"],
          template: "<button class='run' @click=\"$emit('click')\"><slot /></button>",
        },
        "v-icon": true,
        // Draws a slot-form tip's control (the notice's Install button) and
        // nothing of the tip itself.
        Tooltip: { template: "<slot name='activator' :props='{}' />" },
        ModelDownloadButton: {
          props: ["file"],
          template: "<i class='dl'>{{ file }}</i>",
        },
        // Renders the field and the menu side by side, so the rows can be
        // read and clicked without Vuetify's overlay.
        "v-menu": {
          template:
            "<div><slot name='activator' :props='{}' /><slot /></div>",
        },
      },
    },
  });
  await flush();
  await flush();
  return wrapper;
}

beforeEach(async () => {
  setActivePinia(createPinia());
  // The Show it tests reprogram these; every test starts from "no stack".
  const pictures = await import("../../api/pictures");
  const stacks = await import("../../api/stacks");
  pictures.getPictureMetadata.mockReset().mockResolvedValue({ stack_id: null });
  stacks.listStackPictures.mockReset().mockResolvedValue([]);
  window.localStorage.clear();
  push.mockReset();
  listWorkflowCards.mockReset().mockResolvedValue({ cards: CARDS });
  tick(TICKED);
  preflightWorkflowRun.mockReset().mockResolvedValue({ ok: true, groups: [] });
  runWorkflowCard
    .mockReset()
    .mockResolvedValue({ prompts: [{ prompt_id: "p1" }], groups: [] });
});

describe("the Edit tab", () => {
  it("is drafting only while the box has focus and differs from the last run", async () => {
    const wrapper = await mountPanel();
    const box = wrapper.find(".edit-textarea");
    document.body.append(wrapper.element);
    box.element.focus();
    expect(wrapper.vm.isDrafting()).toBe(false);
    await box.setValue("make it night");
    expect(wrapper.vm.isDrafting()).toBe(true);
    // Run with Ctrl+Enter: the box keeps focus, but nothing new is in it.
    await wrapper.vm.submit();
    await flush();
    expect(runWorkflowCard).toHaveBeenCalledOnce();
    expect(wrapper.vm.isDrafting()).toBe(false);
    await box.setValue("make it night, with rain");
    expect(wrapper.vm.isDrafting()).toBe(true);
    box.element.blur();
    expect(wrapper.vm.isDrafting()).toBe(false);
  });

  describe("a card dropped for nodes a known pack provides (#2054)", () => {
    const CROP = {
      id: "comfyui-inpaint-cropandstitch",
      name: "ComfyUI-Inpaint-CropAndStitch",
      version: "3.0.11",
      nodes: ["InpaintCropImproved", "InpaintStitchImproved"],
    };
    const needsPack = {
      code: "missing_nodes",
      nodes: ["InpaintCropImproved", "InpaintStitchImproved"],
      packs: [CROP],
    };

    function refuse(byCard) {
      preflightWorkflowRun.mockImplementation(async ({ target }) => ({
        groups: [{ reasons: byCard[target] || [] }],
      }));
    }

    it("stays out of the picker, and the tab offers the pack once", async () => {
      refuse({ i2i: [needsPack], out: [needsPack] });
      listWorkflowCards.mockResolvedValue({
        cards: [...CARDS, { id: "i2", name: "Fill", type: "inpaint", type_label: "Inpaint" }],
      });
      const wrapper = await mountPanel();
      const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
      expect(rows).toEqual(["Fill, Inpaint"]);
      const offers = wrapper
        .findAll("button")
        .filter((b) => b.text() === "Install ComfyUI-Inpaint-CropAndStitch…");
      expect(offers).toHaveLength(1);
    });

    it("is offered in the empty state too, and Retry reads the cards again", async () => {
      refuse({ i2i: [needsPack], out: [needsPack] });
      const wrapper = await mountPanel();
      expect(wrapper.find("[role=menu]").exists()).toBe(false);
      const notice = wrapper.findComponent({ name: "RunReasonNotice" });
      expect(notice.exists()).toBe(true);
      expect(wrapper.text()).toContain("from ComfyUI-Inpaint-CropAndStitch");
      expect(listWorkflowCards).toHaveBeenCalledTimes(1);
      refuse({});
      preflightWorkflowRun.mockClear();
      notice.vm.$emit("retry");
      await flush();
      await flush();
      expect(listWorkflowCards).toHaveBeenCalledTimes(2);
      // Asked afresh, or the minute-old node list still lacks the pack's nodes.
      expect(preflightWorkflowRun).toHaveBeenCalledWith(
        { picture_ids: [7], target: "i2i" },
        { cached: false },
      );
      const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
      expect(rows).toEqual(["Widen, Outpaint", "Relight, Image to Image"]);
      expect(wrapper.findComponent({ name: "RunReasonNotice" }).exists()).toBe(false);
    });

    it("keeps a card chosen by hand through Retry, with a selection up", async () => {
      const PACKED = { id: "p", name: "Packed", type: "img2img", type_label: "Image to Image" };
      refuse({ p: [needsPack] });
      listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT, PACKED] });
      const paint = fakePaint();
      const wrapper = await mountPanel({ paint });
      const widen = wrapper
        .findAll("[role=menuitemradio]")
        .find((row) => row.text().includes("Widen"));
      await widen.trigger("click");
      paint.hasSelection.value = true;
      await flush();
      refuse({});
      wrapper.findComponent({ name: "RunReasonNotice" }).vm.$emit("retry");
      await flush();
      await flush();
      expect(listWorkflowCards).toHaveBeenCalledTimes(2);
      expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
    });

    it("is offered when a re-check after a download turns one up", async () => {
      let after = false;
      preflightWorkflowRun.mockImplementation(async ({ target }) => ({
        groups: [
          {
            reasons:
              target === "out"
                ? []
                : after
                  ? [needsPack]
                  : [{ code: "missing_models", models: [{ file: "a.safetensors" }] }],
          },
        ],
      }));
      const wrapper = await mountPanel();
      expect(wrapper.text()).not.toContain("CropAndStitch");
      after = true;
      useTasksStore().downloadsLanded += 1;
      await flush();
      await flush();
      const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
      expect(rows).toEqual(["Widen, Outpaint"]);
      const offers = wrapper
        .findAll("button")
        .filter((b) => b.text() === "Install ComfyUI-Inpaint-CropAndStitch…");
      expect(offers).toHaveLength(1);
    });

    it("is not offered when the card also fails for something else", async () => {
      refuse({
        i2i: [needsPack, { code: "no_save_node" }],
        out: [{ ...needsPack, nodes: [...needsPack.nodes, "SomeOtherNode"] }],
      });
      const wrapper = await mountPanel();
      expect(wrapper.findComponent({ name: "RunReasonNotice" }).exists()).toBe(false);
      expect(wrapper.text()).not.toContain("CropAndStitch");
      expect(wrapper.text()).toContain("None of your edit workflows can run");
    });
  });

  it("opens the chosen workflow in the Workflows view", async () => {
    const wrapper = await mountPanel();
    const out = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Widen"));
    await out.trigger("click");
    await wrapper.find(".edit-sec-act").trigger("click");
    expect(push).toHaveBeenCalledWith({
      name: "workflows",
      query: { workflow: "out" },
    });
  });

  it("lists only the edit card types, an Image to Image card first", async () => {
    const wrapper = await mountPanel();
    const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(rows).toEqual(["Widen, Outpaint", "Relight, Image to Image"]);
    // The grid's default list: stack covers, one-offs left out.
    expect(listWorkflowCards).toHaveBeenCalledWith();
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
  });

  it("offers a find field only once the list is long enough to scroll", async () => {
    expect((await mountPanel()).find("input[aria-label='Find a workflow']").exists())
      .toBe(false);
    listWorkflowCards.mockResolvedValue({ cards: MANY });
    const wrapper = await mountPanel();
    const find = wrapper.find("input[aria-label='Find a workflow']");
    // Enter with nothing typed keeps the card in use, not the first row.
    await wrapper.findAll("[role=menuitemradio]")[5].trigger("click");
    await find.trigger("keydown", { key: "Enter" });
    expect(checkedRow(wrapper)).toBe("Edit 5, Image to Image");
    await find.setValue("STORMY");
    const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(rows).toEqual(["Stormy sky, Image to Image"]);
    // Enter takes the one it found.
    await find.trigger("keydown", { key: "Enter" });
    expect(checkedRow(wrapper)).toBe("Stormy sky, Image to Image");
    await find.setValue("nothing like it");
    expect(wrapper.findAll("[role=menuitemradio]")).toHaveLength(0);
    expect(wrapper.find("[role=menu]").text()).not.toContain("No workflow matches.");
    expect(wrapper.find("[role=status]").text()).toBe("No workflow matches.");
  });

  it("leaves the keys of a composition to the input method", async () => {
    listWorkflowCards.mockResolvedValue({ cards: MANY });
    const wrapper = await mountPanel();
    const find = wrapper.find("input[aria-label='Find a workflow']");
    await find.setValue("STORMY");
    // The Enter that commits a composition is the input method's.
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await find.trigger("keydown", { key: "Enter", ...init });
    }
    expect(
      wrapper.find("[role=menuitemradio][aria-checked=true]").exists(),
    ).toBe(false);
    // So is the arrow that moves through its candidates.
    const focus = vi.spyOn(wrapper.find(".ctx-item").element, "focus");
    for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
      await find.trigger("keydown", { key: "ArrowDown", ...init });
    }
    expect(focus).not.toHaveBeenCalled();
    await find.trigger("keydown", { key: "ArrowDown" });
    expect(focus).toHaveBeenCalledOnce();
  });

  it("says why when there is nothing to run the picture through", async () => {
    listWorkflowCards.mockResolvedValue({ cards: CARDS.slice(0, 2) });
    const wrapper = await mountPanel();
    expect(wrapper.find("[role=menu]").exists()).toBe(false);
    expect(wrapper.text()).toContain("Open Workflows");
  });

  it("leaves out an edit card the pre-flight says cannot run", async () => {
    // A missing model alongside another reason: a download would not fix it.
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "i2i"
              ? [
                  { code: "missing_models", models: [{ file: "a.safetensors" }] },
                  { code: "missing_nodes", nodes: ["Foo"] },
                ]
              : [],
        },
      ],
    }));
    const wrapper = await mountPanel();
    const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(rows).toEqual(["Widen, Outpaint"]);
    // Asked the way the run asks: this picture, that card.
    // From the last minute's node list: a fresh read per card was slow.
    expect(preflightWorkflowRun).toHaveBeenCalledWith(
      { picture_ids: [7], target: "i2i" },
      { cached: true },
    );
  });

  it("lists a card missing only models, flagged, with Run held", async () => {
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "out"
              ? [
                  {
                    code: "missing_models",
                    models: [
                      { file: "fill.safetensors", folder: "unet", downloadable: true },
                      { file: "mine.safetensors", folder: "vae" },
                    ],
                  },
                ]
              : [],
        },
      ],
    }));
    const wrapper = await mountPanel();
    const rows = wrapper.findAll("[role=menuitemradio]");
    expect(rows.map((row) => row.text())).toEqual([
      "Widen, 2 models missing, Outpaint",
      "Relight, Image to Image",
    ]);
    // Not the default while a runnable card is there.
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(wrapper.find(".edit-missing-notice").exists()).toBe(false);

    await rows[0].trigger("click");
    const notice = wrapper.find(".edit-missing-notice");
    expect(notice.text()).toContain("2 models are missing.");
    // A download only where the server can fetch the file.
    expect(notice.findAll(".dl").map((dl) => dl.text())).toEqual([
      "fill.safetensors",
    ]);
    expect(wrapper.find("button.run").attributes("disabled")).toBeDefined();
    // Nor through Ctrl+Enter, which calls submit directly.
    await wrapper.vm.submit();
    expect(runWorkflowCard).not.toHaveBeenCalled();
  });

  it("asks again when a download lands, and turns Run on", async () => {
    let present = false;
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "i2i" && !present
              ? [{ code: "missing_models", models: [{ file: "a.safetensors" }] }]
              : [],
        },
      ],
    }));
    listWorkflowCards.mockResolvedValue({ cards: [CARDS[3]] });
    const wrapper = await mountPanel();
    // The only card, so chosen though it cannot run yet.
    expect(checkedRow(wrapper)).toContain("1 model missing");
    expect(wrapper.find("button.run").attributes("disabled")).toBeDefined();

    present = true;
    preflightWorkflowRun.mockClear();
    useTasksStore().downloadsLanded += 1;
    await flush();
    await flush();
    // Asked afresh: the minute-old node list would not have the new model.
    expect(preflightWorkflowRun).toHaveBeenCalledWith(
      { picture_ids: [7], target: "i2i" },
      { cached: false },
    );
    expect(wrapper.find(".edit-missing-notice").exists()).toBe(false);
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(wrapper.find("button.run").attributes("disabled")).toBeUndefined();
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard).toHaveBeenCalled();
  });

  it("keeps a re-check that failed, and drops one that found another reason", async () => {
    let after = null;
    preflightWorkflowRun.mockImplementation(async ({ target }) => {
      if (after && target !== "out") return after(target);
      return {
        groups: [
          {
            reasons:
              target === "out"
                ? []
                : [{ code: "missing_models", models: [{ file: "a.safetensors" }] }],
          },
        ],
      };
    });
    listWorkflowCards.mockResolvedValue({
      cards: [CARDS[2], CARDS[3], { ...CARDS[3], id: "i2b", name: "Recolor" }],
    });
    const wrapper = await mountPanel();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");

    after = async (target) => {
      if (target === "i2i") throw new Error("offline");
      return { groups: [{ reasons: [{ code: "missing_nodes", nodes: ["Foo"] }] }] };
    };
    useTasksStore().downloadsLanded += 1;
    await flush();
    await flush();
    const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(rows).toEqual([
      "Widen, Outpaint",
      "Relight, 1 model missing, Image to Image",
    ]);
    await wrapper.findAll("[role=menuitemradio]")[1].trigger("click");
    expect(wrapper.find("button.run").attributes("disabled")).toBeDefined();
  });

  it("falls back to another card when the chosen one is dropped", async () => {
    let after = false;
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "out"
              ? []
              : after
                ? [{ code: "missing_nodes", nodes: ["Foo"] }]
                : [{ code: "missing_models", models: [{ file: "a.safetensors" }] }],
        },
      ],
    }));
    const wrapper = await mountPanel();
    await wrapper.findAll("[role=menuitemradio]")[1].trigger("click");
    expect(checkedRow(wrapper)).toContain("Relight");
    after = true;
    useTasksStore().downloadsLanded += 1;
    await flush();
    await flush();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
  });

  it("asks again when a download lands while the list is being read", async () => {
    let calls = 0;
    preflightWorkflowRun.mockImplementation(async () => {
      calls += 1;
      if (calls > 1) return { groups: [{ reasons: [] }] };
      // The answer predates the download that lands before it arrives.
      useTasksStore().downloadsLanded += 1;
      return {
        groups: [
          { reasons: [{ code: "missing_models", models: [{ file: "a.safetensors" }] }] },
        ],
      };
    });
    listWorkflowCards.mockResolvedValue({ cards: [CARDS[3]] });
    const wrapper = await mountPanel();
    await flush();
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(wrapper.find("button.run").attributes("disabled")).toBeUndefined();
  });

  it("does not default to a remembered card that is missing models", async () => {
    window.localStorage.setItem("pixlstash:editTabWorkflow:", "out");
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "out"
              ? [{ code: "missing_models", models: [{ file: "a.safetensors" }] }]
              : [],
        },
      ],
    }));
    const wrapper = await mountPanel();
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
  });

  it("sends a card missing only a picture straight to the Run popup", async () => {
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "i2i"
              ? [{ code: "picture_input_unfilled", inputs: [] }]
              : [],
        },
      ],
    }));
    window.localStorage.setItem("pixlstash:editTabWorkflow:", "i2i");
    const wrapper = await mountPanel();
    const rows = wrapper.findAll("[role=menuitemradio]");
    expect(rows.map((row) => row.text())).toEqual([
      "Widen, Outpaint",
      "Relight…, Image to Image",
    ]);
    // Never the tab's own card, even when it was the last one used.
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
    await wrapper.find("textarea").setValue("warmer light");
    // The tab's own stack choice goes with it, explicit false included.
    await wrapper.find("input[type=checkbox]").setValue(false);
    await rows[1].trigger("click");
    await flush();
    expect(runWorkflowCard).not.toHaveBeenCalled();
    // As an edit of this picture: the popup reads none of its recipe.
    expect(wrapper.emitted("more-options")).toEqual([
      [
        {
          pictureId: 7,
          workflowId: "i2i",
          prompt: "warmer light",
          edit: true,
          stack: false,
        },
      ],
    ]);
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
    // More settings… still opens the tab's own card, not the click event.
    const moreOptions = wrapper.find(MORE);
    await moreOptions.trigger("click");
    expect(wrapper.emitted("more-options").at(-1)[0]).toEqual(
      expect.objectContaining({ workflowId: "out", edit: false }),
    );
  });

  it("follows a run the Run popup started for it, as one of its own", async () => {
    const wrapper = await mountPanel();
    useRunDialogStore().editRun = {
      prompts: [{ prompt_id: "p9" }],
      pictureId: 7,
      workflowName: "Relight with reference",
      instruction: "warmer light",
      stack: true,
    };
    await flush();
    await flush();
    expect(wrapper.text()).toContain("Running");
    expect(wrapper.emitted("running")?.at(-1)).toEqual([true]);
    // Taken off the store once followed.
    expect(useRunDialogStore().editRun).toBe(null);
  });

  it("keeps every card when ComfyUI cannot be asked, or the check fails", async () => {
    preflightWorkflowRun.mockImplementation(async ({ target }) => {
      if (target === "out") throw new Error("offline");
      return { groups: [{ reasons: [{ code: "comfyui_unreachable" }] }] };
    });
    const wrapper = await mountPanel();
    expect(wrapper.findAll("[role=menuitemradio]")).toHaveLength(2);
  });

  it("says the edit cards cannot run when every one was left out", async () => {
    preflightWorkflowRun.mockResolvedValue({
      groups: [{ reasons: [{ code: "missing_nodes", nodes: ["Foo"] }] }],
    });
    const wrapper = await mountPanel();
    expect(wrapper.find("[role=menu]").exists()).toBe(false);
    expect(wrapper.text()).toContain("can run as they stand");
  });

  it("runs the picture through the chosen card with the instruction", async () => {
    const wrapper = await mountPanel();
    const started = vi.spyOn(useRunDialogStore(), "started");
    await wrapper.find("textarea").setValue("  warmer light ");
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard).toHaveBeenCalledWith(
      expect.objectContaining({
        picture_ids: [7],
        target: "i2i",
        prompt: "warmer light",
        stack: true,
        // The workflow, which is what the Tasks tab calls the run.
        label: "Relight",
      }),
    );
    // No source picture: that is what would make the grid step the lightbox
    // to the output, and this design stays on the original.
    expect(started).toHaveBeenCalledWith([{ prompt_id: "p1" }], []);
    expect(wrapper.text()).toContain("Running");
  });

  it("files the output into the set in view, as the Run popup does", async () => {
    const wrapper = await mountPanel();
    useRunDialogStore().context = { set_id: 4 };
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0].destination).toEqual({
      set_id: 4,
      project_id: null,
      character_id: null,
    });
  });

  it("leaves the workflow's own prompt alone when the box is empty", async () => {
    const wrapper = await mountPanel();
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0].prompt).toBeNull();
  });

  it("remembers the card it ran, and defaults to it next time", async () => {
    const first = await mountPanel();
    await first.findAll("[role=menuitemradio]")[0].trigger("click");
    await first.find("button.run").trigger("click");
    await flush();
    first.unmount();
    const second = await mountPanel();
    expect(checkedRow(second)).toBe("Widen, Outpaint");
  });

  it("re-reads the last card once the library list arrives", async () => {
    window.localStorage.setItem("pixlstash:editTabWorkflow:lib-1", "out");
    const wrapper = await mountPanel();
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    useLibrariesStore().libraries = [{ uuid: "lib-1", is_active: true }];
    await flush();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
  });

  it("hands More settings the instruction trimmed, blank as empty", async () => {
    const wrapper = await mountPanel();
    const moreOptions = wrapper.find(MORE);
    await wrapper.find("textarea").setValue("   ");
    await moreOptions.trigger("click");
    await wrapper.find("textarea").setValue("  warmer light ");
    await moreOptions.trigger("click");
    expect(wrapper.emitted("more-options").map(([p]) => p.prompt)).toEqual([
      "",
      "warmer light",
    ]);
  });

  it("keeps a card picked by hand when the library list arrives late", async () => {
    window.localStorage.setItem("pixlstash:editTabWorkflow:lib-1", "i2i");
    const wrapper = await mountPanel();
    await wrapper.findAll("[role=menuitemradio]")[0].trigger("click");
    useLibrariesStore().libraries = [{ uuid: "lib-1", is_active: true }];
    await flush();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
  });

  it("offers Show it only once the result has reached the stack", async () => {
    const pictures = await import("../../api/pictures");
    const stacks = await import("../../api/stacks");
    pictures.getPictureMetadata.mockResolvedValue({ stack_id: 3 });
    stacks.listStackPictures.mockResolvedValue([{ id: 7 }]);
    const wrapper = await mountPanel();
    const showIt = () =>
      wrapper.findAll("button").find((b) => b.text() === "Show it");
    vi.useFakeTimers();
    try {
      await wrapper.find("button.run").trigger("click");
      await vi.advanceTimersByTimeAsync(0);
      await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
      await vi.advanceTimersByTimeAsync(0);
      // Imported a moment after ComfyUI finishes: no link to a missing picture.
      expect(showIt()).toBeUndefined();
      expect(wrapper.text()).toContain("Adding it to the stack");
      stacks.listStackPictures.mockResolvedValue([
        { id: 7 },
        { id: 99, created_at: "2026-01-01T00:00:00Z" },
      ]);
      await vi.advanceTimersByTimeAsync(1500);
      await showIt().trigger("click");
      expect(wrapper.emitted("show-picture")).toEqual([[99, 7]]);
    } finally {
      vi.useRealTimers();
    }
  });

  // Every edit's result leads its stack, so there is no cover to make.
  it("says the result is the cover of its stack once it lands", async () => {
    const pictures = await import("../../api/pictures");
    const stacks = await import("../../api/stacks");
    pictures.getPictureMetadata.mockResolvedValue({ stack_id: 3 });
    stacks.listStackPictures.mockResolvedValue([{ id: 7, stack_id: 3 }]);
    const wrapper = await mountPanel();
    vi.useFakeTimers();
    try {
      await wrapper.find("button.run").trigger("click");
      await vi.advanceTimersByTimeAsync(0);
      await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
      await vi.advanceTimersByTimeAsync(0);
      expect(wrapper.text()).not.toContain("now the cover of its stack");
      stacks.listStackPictures.mockResolvedValue([
        { id: 99, stack_id: 3, created_at: "2026-01-01T00:00:00Z" },
        { id: 7, stack_id: 3 },
      ]);
      await vi.advanceTimersByTimeAsync(1500);
      expect(wrapper.text()).toContain("now the cover of its stack");
      expect(wrapper.text()).not.toContain("Adding it to the stack");
      expect(
        wrapper.findAll("button").find((b) => b.text() === "Make cover"),
      ).toBeUndefined();
    } finally {
      vi.useRealTimers();
    }
  });

  it("tells the popup's result by the stack the popup read before queuing", async () => {
    const stacks = await import("../../api/stacks");
    const pictures = await import("../../api/pictures");
    pictures.getPictureMetadata.mockResolvedValue({ stack_id: 3 });
    // The output is already in by the time the tab hears of the run.
    stacks.listStackPictures.mockResolvedValue([
      { id: 7 },
      { id: 99, created_at: "2026-01-01T00:00:00Z" },
    ]);
    const wrapper = await mountPanel();
    useRunDialogStore().editRun = {
      prompts: [{ prompt_id: "p9" }],
      pictureId: 7,
      workflowName: "Relight with reference",
      instruction: "",
      stack: true,
      beforeIds: new Set(["7"]),
    };
    await flush();
    await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
    await flush();
    await flush();
    const showIt = wrapper.findAll("button").find((b) => b.text() === "Show it");
    await showIt.trigger("click");
    expect(wrapper.emitted("show-picture")).toEqual([[99, 7]]);
  });

  it("points at no result when the popup could not read the stack first", async () => {
    const stacks = await import("../../api/stacks");
    const pictures = await import("../../api/pictures");
    pictures.getPictureMetadata.mockResolvedValue({ stack_id: 3 });
    // An older member: with the before-run stack unknown it could pass for
    // the result, so nothing is offered.
    stacks.listStackPictures.mockResolvedValue([
      { id: 7 },
      { id: 50, created_at: "2025-01-01T00:00:00Z" },
    ]);
    const wrapper = await mountPanel();
    useRunDialogStore().editRun = {
      prompts: [{ prompt_id: "p9" }],
      pictureId: 7,
      workflowName: "Relight with reference",
      instruction: "",
      stack: true,
      beforeIds: null,
    };
    await flush();
    await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
    await flush();
    await flush();
    expect(wrapper.findAll("button").some((b) => b.text() === "Show it")).toBe(false);
    expect(wrapper.text()).toContain("It has not reached the stack yet");
  });

  it("says so, with no link, when the result never reaches the stack", async () => {
    const pictures = await import("../../api/pictures");
    pictures.getPictureMetadata.mockResolvedValue({ stack_id: 3 });
    const wrapper = await mountPanel();
    vi.useFakeTimers();
    try {
      await wrapper.find("button.run").trigger("click");
      await vi.advanceTimersByTimeAsync(0);
      await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
      await vi.advanceTimersByTimeAsync(60000);
      expect(wrapper.text()).toContain("It has not reached the stack yet");
      expect(wrapper.text()).not.toContain("Show it");
    } finally {
      vi.useRealTimers();
    }
  });

  it("says why nothing was queued", async () => {
    runWorkflowCard.mockResolvedValue({
      prompts: [],
      groups: [{ reasons: [{ code: "picture_input_unfilled", inputs: [] }] }],
    });
    const wrapper = await mountPanel();
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(wrapper.text()).toContain("Nothing was queued");
    expect(wrapper.text()).not.toContain("Running");
  });

  it("tells the lightbox while its run is going", async () => {
    const wrapper = await mountPanel();
    await wrapper.find("button.run").trigger("click");
    await flush();
    await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
    expect(wrapper.emitted("running")).toEqual([[true], [false]]);
  });

  it("claims the runner's complete tail, but not a later run's", async () => {
    const wrapper = await mountPanel();
    await wrapper.find("button.run").trigger("click");
    await flush();
    await wrapper.setProps({
      comfyuiProgress: { visible: true, status: "completed" },
    });
    // "ComfyUI complete" is this run's, and Last edit already says it.
    expect(wrapper.emitted("running")).toEqual([[true]]);
    await wrapper.setProps({
      comfyuiProgress: { visible: false, status: "idle" },
    });
    expect(wrapper.emitted("running")).toEqual([[true], [false]]);
    // A run from the grid's menus: the lightbox bar is its to show.
    await wrapper.setProps({
      comfyuiProgress: { visible: true, status: "running" },
    });
    expect(wrapper.emitted("running")).toEqual([[true], [false]]);
  });

  it("keeps the run on the picture it was for", async () => {
    const wrapper = await mountPanel();
    await wrapper.find("textarea").setValue("golden hour");
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(wrapper.text()).toContain("Running");
    await wrapper.setProps({ pictureId: 8 });
    // Another picture: its own form, and the lightbox's bar back for the run.
    expect(wrapper.text()).not.toContain("Running");
    expect(wrapper.emitted("running")).toEqual([[true], [false]]);
    await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
    expect(wrapper.text()).not.toContain("Last edit");
    await wrapper.setProps({ pictureId: 7 });
    expect(wrapper.text()).toContain("Last edit");
    expect(wrapper.text()).toContain("“golden hour”");
  });

  it("marks the run finished when ComfyUI completes", async () => {
    const wrapper = await mountPanel();
    await wrapper.find("textarea").setValue("golden hour");
    await wrapper.find("button.run").trigger("click");
    await flush();
    await wrapper.setProps({ comfyuiProgress: { status: "completed" } });
    expect(wrapper.text()).toContain("Last edit");
    expect(wrapper.text()).toContain("“golden hour”");
  });
});

// The lightbox's Paint selection, as `usePaintSelection` hands it over. Raw,
// as the lightbox's own is: mount() makes its props reactive, which would
// unwrap the refs inside.
function fakePaint(steps = []) {
  const stepsRef = ref(steps);
  return markRaw({
    tool: ref(null),
    hasSelection: ref(steps.length > 0),
    selection: ref({ version: 1, steps, refine: { grow: 0, feather: 0, fill_holes: 0 } }),
    steps: stepsRef,
    showMask: ref(false),
    maskError: ref(""),
    refine: reactive({ grow: 0, feather: 0, fill_holes: 0 }),
    toggleMask: vi.fn(),
    setRefine: vi.fn(),
    clear: vi.fn(),
    brushSize: ref(24),
    setTool: vi.fn(),
    setBrushSize: vi.fn(),
    stepBrushSize: vi.fn(),
    invert: vi.fn(),
    undo: vi.fn(),
    extending: ref(false),
    hasExtension: ref(false),
    extension: reactive({ left: 0, top: 0, right: 0, bottom: 0, feather: 40 }),
    extend: ref(null),
    extendCap: ref({ width: 2000, height: 1000 }),
    extendedSize: ref({ width: 2000, height: 1000 }),
    setExtension: vi.fn(),
    setExtendFeather: vi.fn(),
  });
}

const RECT = { tool: "rect", mode: "new", box: [0, 0, 0.5, 1] };
const INPAINT = { id: "fill", name: "Fill", type: "inpaint", type_label: "Inpaint" };

describe("the Edit tab's Inpaint and Outpaint workflows", () => {
  it("lists only the ticked ones, and ends with a row that opens their page", async () => {
    const other = { id: "fill2", name: "Patch", type: "inpaint", type_label: "Inpaint" };
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT, other] });
    tick(["fill2"], []);
    const wrapper = await mountPanel();
    const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(rows).toEqual(["Relight, Image to Image", "Patch, Inpaint"]);
    // With no selection the row is about the Image to Image menu.
    expect(wrapper.find(".edit-choose").text()).toContain(
      "Choose Image to Image workflows",
    );
    await wrapper.find(".edit-choose").trigger("click");
    expect(push).toHaveBeenCalledWith({
      name: "workflows",
      query: { operation: "img2img" },
    });
  });

  it("neither lists nor pre-flights an Image to Image workflow left unticked", async () => {
    // Pre-flighting every img2img workflow in the library is what made the
    // tab take many seconds to appear.
    const spare = { id: "spare", name: "Experiment", type: "img2img", type_label: "Image to Image" };
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, spare] });
    tick([], [], ["i2i"]);
    const wrapper = await mountPanel();
    const rows = wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(rows).toEqual(["Relight, Image to Image"]);
    const targets = preflightWorkflowRun.mock.calls.map(([body]) => body.target);
    expect(targets).toEqual(["i2i"]);
  });
});

describe("the Edit tab with the Paint tools", () => {
  it("wears Esc on Clear only while no tool is in hand", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const paint = fakePaint([RECT]);
    const wrapper = await mountPanel({ paint });
    const clear = () => wrapper.find(".edit-sec-act--clear");
    expect(clear().find("kbd").exists()).toBe(true);
    expect(clear().attributes("aria-keyshortcuts")).toBe("Escape");
    // A held tool takes the first Escape: Clear must not promise it.
    paint.tool.value = "brush";
    await flush();
    expect(clear().find("kbd").exists()).toBe(false);
    expect(clear().attributes("aria-keyshortcuts")).toBeUndefined();
  });

  it("sends the selection with the run, on an inpaint workflow", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    // An Image to Image card first, as without a selection.
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    paint.hasSelection.value = true;
    paint.selection.value = { ...paint.selection.value, steps: [RECT] };
    await flush();
    // The first selection moves the tab onto a workflow that reads a mask.
    expect(checkedRow(wrapper)).toBe("Fill, Inpaint");
    expect(wrapper.text()).toContain("Refine selection");
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard).toHaveBeenCalledWith(
      expect.objectContaining({
        picture_ids: [7],
        target: "fill",
        selection: expect.objectContaining({ steps: [RECT] }),
      }),
    );
  });

  it("lists only Inpaint cards for a selection and goes back after", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    const rows = () => wrapper.findAll("[role=menuitemradio]").map((row) => row.text());
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(rows()[0]).toBe("Widen, Outpaint");
    // One label, "Prompt", in every mode; the placeholder and the tips say what to write.
    expect(wrapper.find('section[aria-label="Prompt"] .section-head__label').text()).toBe("Prompt");
    expect(wrapper.find("textarea").attributes("placeholder")).toBe("Make the sky stormy");
    paint.hasSelection.value = true;
    await flush();
    expect(checkedRow(wrapper)).toBe("Fill, Inpaint");
    expect(rows()).toEqual(["Fill, Inpaint"]);
    // The prompt box asks for what goes in the selection, and says how.
    expect(wrapper.find('section[aria-label="Prompt"] .section-head__label').text()).toBe("Prompt");
    expect(wrapper.find("textarea").attributes("placeholder")).toContain("scarf");
    paint.hasSelection.value = false;
    await flush();
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(rows()[0]).toBe("Widen, Outpaint");
    expect(rows()).toHaveLength(3);
  });

  it("lists every edit card for a selection when none reads a mask", async () => {
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    paint.hasSelection.value = true;
    await flush();
    expect(wrapper.findAll("[role=menuitemradio]")).toHaveLength(2);
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(wrapper.text()).toContain("do not use a mask");
  });

  it("keeps a card chosen by hand when a selection is drawn", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    const widen = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Widen"));
    await widen.trigger("click");
    paint.hasSelection.value = true;
    await flush();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
    // Listed beside the Inpaint cards; the other kinds are not.
    expect(wrapper.findAll("[role=menuitemradio]").map((row) => row.text())).toEqual([
      "Widen, Outpaint",
      "Fill, Inpaint",
    ]);
    // It stays, and says the selection would not narrow it.
    expect(wrapper.text()).toContain("do not use a mask");
    paint.hasSelection.value = false;
    await flush();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
  });

  it("keeps a card chosen while there is a selection, and the last one run on one", async () => {
    const other = { id: "fill2", name: "Patch", type: "inpaint", type_label: "Inpaint" };
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT, other] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    paint.hasSelection.value = true;
    await flush();
    expect(checkedRow(wrapper)).toBe("Fill, Inpaint");
    const patch = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Patch"));
    await patch.trigger("click");
    await wrapper.find("button.run").trigger("click");
    await flush();
    // Chosen by hand: clearing the selection leaves it be.
    paint.hasSelection.value = false;
    await flush();
    expect(checkedRow(wrapper)).toBe("Patch, Inpaint");
    const relight = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Relight"));
    await relight.trigger("click");
    paint.hasSelection.value = true;
    await flush();
    // A card chosen by hand outlasts the next selection.
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
  });

  it("moves a fresh tab onto the inpaint workflow last run on a selection", async () => {
    const other = { id: "fill2", name: "Patch", type: "inpaint", type_label: "Inpaint" };
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT, other] });
    window.localStorage.setItem("pixlstash:editTabMaskedWorkflow:", "fill2");
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    paint.hasSelection.value = true;
    await flush();
    expect(checkedRow(wrapper)).toBe("Patch, Inpaint");
  });

  it("starts on an Inpaint card when the selection was drawn before the tab loaded", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const wrapper = await mountPanel({ paint: fakePaint([RECT]) });
    expect(checkedRow(wrapper)).toBe("Fill, Inpaint");
  });

  it("keeps a card chosen with a selection up when the library list arrives late", async () => {
    const other = { id: "fill2", name: "Patch", type: "inpaint", type_label: "Inpaint" };
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT, other] });
    const wrapper = await mountPanel({ paint: fakePaint([RECT]) });
    expect(checkedRow(wrapper)).toBe("Fill, Inpaint");
    const patch = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Patch"));
    await patch.trigger("click");
    useLibrariesStore().libraries = [{ uuid: "lib-1", is_active: true }];
    await flush();
    expect(checkedRow(wrapper)).toBe("Patch, Inpaint");
  });

  it("shows how to write the prompt on request", async () => {
    const wrapper = await mountPanel();
    const toggle = wrapper
      .findAll("button")
      .find((b) => b.text() === "How to write it");
    const help = wrapper.find(".edit-help");
    expect(toggle.attributes("aria-controls")).toBe(help.attributes("id"));
    // `v-show`: not attached to a document, so read the style it sets.
    expect(help.element.style.display).toBe("none");
    await toggle.trigger("click");
    expect(toggle.attributes("aria-expanded")).toBe("true");
    expect(help.element.style.display).toBe("");
    expect(help.text()).toContain("make the sky stormy");
  });

  it("moves onto an inpaint card a download would fix", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "fill"
              ? [{ code: "missing_models", models: [{ file: "a.safetensors" }] }]
              : [],
        },
      ],
    }));
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    paint.hasSelection.value = true;
    paint.selection.value = { ...paint.selection.value, steps: [RECT] };
    await flush();
    expect(checkedRow(wrapper)).toContain("Fill");
    expect(wrapper.find(".edit-missing-notice").exists()).toBe(true);
  });

  it("warns, and does not send a mask, where the workflow has none", async () => {
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0]).not.toHaveProperty("selection");
    expect(wrapper.text()).not.toContain("do not use a mask");
    paint.hasSelection.value = true;
    paint.selection.value = { ...paint.selection.value, steps: [RECT] };
    await flush();
    // No inpaint card to move to: it stays, and says what the run would do.
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(wrapper.text()).toContain("do not use a mask");
  });

  it("keeps Run edit off while the crop tool is in hand", async () => {
    // Crop finishes on its own button over the picture; a live primary Run
    // here is the button the owner would press instead.
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    expect(wrapper.find("button.run").attributes("disabled")).toBeUndefined();
    paint.tool.value = "crop";
    await flush();
    expect(wrapper.find("button.run").attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("Cropping.");
    // Nor through Ctrl+Enter, which calls submit directly.
    await wrapper.vm.submit();
    expect(runWorkflowCard).not.toHaveBeenCalled();
    // Nor through the Run popup.
    const more = wrapper.find(MORE);
    expect(more.attributes("disabled")).toBeDefined();
    paint.tool.value = "rect";
    await flush();
    expect(wrapper.find("button.run").attributes("disabled")).toBeUndefined();
  });

  it("ends on Run and the gear, with Stack with the original above them", async () => {
    const wrapper = await mountPanel({ paint: fakePaint([RECT]) });
    const rows = wrapper.get(".edit-foot").element.children;
    const last = rows[rows.length - 1];
    expect([...last.querySelectorAll("button")].map((b) => b.textContent.trim())).toEqual([
      "Run edit",
      "",
    ]);
    expect(last.querySelector(MORE).getAttribute("tooltip")).toContain("More settings");
    expect(rows[rows.length - 2].textContent).toContain("Stack with the original");
    expect(rows[rows.length - 2].textContent).toContain("Undo stroke");
  });

  it("puts Detail face… in Run's place while faces are picked", async () => {
    const wrapper = await mountPanel({ paint: fakePaint() });
    const confirm = () => wrapper.find('.edit-run-row [data-testid="face-pick-confirm"]');
    expect(confirm().exists()).toBe(false);
    await wrapper.setProps({
      facePicking: true,
      facePickReason: "Click a face on the picture.",
    });
    expect(wrapper.text()).not.toContain("Run edit");
    expect(confirm().text()).toBe("Detail face…");
    expect(confirm().attributes("aria-disabled")).toBe("true");
    expect(confirm().attributes("tooltip")).toBe("Click a face on the picture.");
    expect(wrapper.find(MORE).attributes("disabled")).toBeDefined();
    await wrapper.setProps({ facePickCount: 2, facePickReason: "" });
    expect(confirm().text()).toBe("Detail 2 faces…");
    expect(confirm().attributes("aria-disabled")).toBeUndefined();
    await confirm().trigger("click");
    expect(wrapper.emitted("detail-faces")).toHaveLength(1);
    expect(runWorkflowCard).not.toHaveBeenCalled();
    await wrapper.setProps({ facePicking: false });
    expect(wrapper.find("button.run").text()).toBe("Run edit");
  });

  it.each([
    ["no edit workflow is listed", {}],
    ["there is no ComfyUI", { comfyuiConfigured: false }],
  ])("still has Detail face… to finish the pick when %s", async (_, extra) => {
    listWorkflowCards.mockResolvedValue({ cards: [] });
    const wrapper = await mountPanel({ paint: fakePaint(), ...extra });
    expect(wrapper.find(".edit-foot").exists()).toBe(false);
    await wrapper.setProps({ facePicking: true, facePickCount: 1 });
    await wrapper.get('[data-testid="face-pick-confirm"]').trigger("click");
    expect(wrapper.emitted("detail-faces")).toHaveLength(1);
  });

  it("opens no Run popup from the picker's fill-in cards while cropping", async () => {
    preflightWorkflowRun.mockImplementation(async ({ target }) => ({
      groups: [
        {
          reasons:
            target === "i2i"
              ? [{ code: "picture_input_unfilled", inputs: [] }]
              : [],
        },
      ],
    }));
    const paint = fakePaint();
    paint.tool.value = "crop";
    const wrapper = await mountPanel({ paint });
    const fillIn = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text() === "Relight…, Image to Image");
    await fillIn.trigger("click");
    await flush();
    expect(wrapper.emitted("more-options")).toBeUndefined();
  });

  it("runs on every picture Edit… named, unless a hand selection holds it", async () => {
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint, applyToIds: [7, 8, 9] });
    expect(wrapper.find("button.run").text()).toBe("Run on 3 pictures");
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0].picture_ids).toEqual([7, 8, 9]);
    runWorkflowCard.mockClear();
    paint.hasSelection.value = true;
    paint.selection.value = { ...paint.selection.value, steps: [RECT] };
    await flush();
    expect(wrapper.find("button.run").text()).toBe("Run edit");
    expect(wrapper.text()).toContain("A hand selection stays on the picture");
    // The track says where the run goes: this picture, not the greyed-out all.
    expect(wrapper.find('[aria-label="Apply to"] [role=radio][aria-checked=true]').text()).toBe("This picture");
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0].picture_ids).toEqual([7]);
  });

  it("hands the selection to the Run popup through More settings…", async () => {
    const wrapper = await mountPanel({ paint: fakePaint([RECT]) });
    const more = wrapper.find(MORE);
    await more.trigger("click");
    expect(wrapper.emitted("more-options")[0][0].selection).toMatchObject({
      steps: [RECT],
    });
  });
});

describe("the Edit tab with Extend", () => {
  const rows = (wrapper) =>
    wrapper.findAll("[role=menuitemradio]").map((row) => row.text());

  function extendBy(paint, right) {
    paint.extension.right = right;
    paint.hasExtension.value = right > 0;
    paint.extend.value = right > 0 ? { ...paint.extension } : null;
    paint.extendedSize.value = { width: 2000 + right, height: 1000 };
  }

  it("moves onto an outpaint card, lists only those, and goes back", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [CARDS[3], CARDS[2]] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(rows(wrapper)[0]).toBe("Relight, Image to Image");
    paint.tool.value = "extend";
    paint.extending.value = true;
    await flush();
    expect(checkedRow(wrapper)).toBe("Widen, Outpaint");
    expect(rows(wrapper)).toEqual(["Widen, Outpaint"]);
    // The prompt asks for the new area, and says how for an edit model.
    expect(wrapper.find("textarea").attributes("placeholder")).toBe(
      "The rest of the room, same light",
    );
    expect(wrapper.find(".edit-help").text()).toContain("Describe what surrounds the picture");
    paint.tool.value = null;
    paint.extending.value = false;
    await flush();
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(rows(wrapper)).toHaveLength(2);
    expect(wrapper.find(".edit-extend").exists()).toBe(false);
  });

  it("holds Run on an outpaint card until an edge is dragged out", async () => {
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    paint.extending.value = true;
    await flush();
    const run = () => wrapper.find("button.run");
    // aria-disabled, so a keyboard reader can reach Run and hear why.
    expect(run().attributes("aria-disabled")).toBe("true");
    expect(run().attributes("disabled")).toBeUndefined();
    // The Extend note says why; the foot does not say it again.
    const why = () => wrapper.findAll(`#${run().attributes("aria-describedby")}`);
    expect(why()).toHaveLength(1);
    expect(why()[0].text()).toContain("Drag an edge of the picture out, or type a side.");
    expect(wrapper.find(".edit-foot .edit-note").exists()).toBe(false);
    // Ctrl+Enter reaches `submit` past the button: held there too.
    await wrapper.vm.submit();
    expect(runWorkflowCard).not.toHaveBeenCalled();
    extendBy(paint, 128);
    await flush();
    expect(run().attributes("aria-disabled")).toBeUndefined();
    expect(run().attributes("aria-describedby")).toBeUndefined();
    expect(wrapper.text()).toContain("Becomes 2128 × 1000.");
    // The card chosen by hand with Extend not in hand: no edge to drag yet.
    extendBy(paint, 0);
    paint.extending.value = false;
    await flush();
    const widen = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Widen"));
    await widen.trigger("click");
    expect(run().attributes("aria-disabled")).toBe("true");
    expect(why()).toHaveLength(1);
    expect(why()[0].text()).toContain("Outpaint workflows need Extend.");
  });

  it("sends the extension with the run, and the next one starts on that card", async () => {
    const other = { id: "out2", name: "Roomier", type: "outpaint", type_label: "Outpaint" };
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, other] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    paint.extending.value = true;
    extendBy(paint, 128);
    await flush();
    const roomier = wrapper
      .findAll("[role=menuitemradio]")
      .find((row) => row.text().includes("Roomier"));
    await roomier.trigger("click");
    await wrapper.find("button.run").trigger("click");
    await flush();
    const body = runWorkflowCard.mock.calls[0][0];
    expect(body).toMatchObject({
      picture_ids: [7],
      target: "out2",
      extend: { left: 0, top: 0, right: 128, bottom: 0, feather: 40 },
    });
    expect(body).not.toHaveProperty("selection");
    expect(window.localStorage.getItem("pixlstash:editTabExtendWorkflow:")).toBe("out2");
  });

  it("warns on a card that does not extend, and sends no extension without one", async () => {
    // No outpaint card: every edit card stays listed, and the note says why.
    listWorkflowCards.mockResolvedValue({ cards: [CARDS[3]] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0]).not.toHaveProperty("extend");
    paint.extending.value = true;
    extendBy(paint, 64);
    await flush();
    expect(rows(wrapper)).toEqual(["Relight, Image to Image"]);
    expect(checkedRow(wrapper)).toBe("Relight, Image to Image");
    expect(wrapper.text()).toContain("Image to Image workflows do not extend pictures");
    expect(wrapper.text()).toContain("Convert to Outpainting");
  });

  it("holds Apply to on this picture while there is an extension", async () => {
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint, applyToIds: [7, 8, 9] });
    paint.extending.value = true;
    extendBy(paint, 64);
    await flush();
    expect(wrapper.find("button.run").text()).toBe("Run edit");
    expect(wrapper.text()).toContain("An extension stays on the picture");
    await wrapper.find("button.run").trigger("click");
    await flush();
    expect(runWorkflowCard.mock.calls[0][0].picture_ids).toEqual([7]);
  });

  it("puts each side's field on its side, and a typed one shows what was kept", async () => {
    const paint = fakePaint();
    paint.setExtension.mockImplementation((side) => {
      paint.extension[side] = 1000;
    });
    const wrapper = await mountPanel({ paint });
    paint.extending.value = true;
    await flush();
    const sides = wrapper
      .findAll(".edit-extend-side")
      .map((el) => [el.classes().find((c) => c.startsWith("edit-extend-side--")), el.find(".edit-extend-cap").text()]);
    expect(sides).toEqual([
      ["edit-extend-side--top", "Top"],
      ["edit-extend-side--left", "Left"],
      ["edit-extend-side--right", "Right"],
      ["edit-extend-side--bottom", "Bottom"],
    ]);
    const left = wrapper.find(".edit-extend-side--left input");
    left.element.value = "5000";
    await left.trigger("change");
    expect(paint.setExtension).toHaveBeenCalledWith("left", "5000");
    expect(left.element.value).toBe("1000");
    await wrapper.find(".edit-slider input").setValue("12");
    expect(paint.setExtendFeather).toHaveBeenCalledWith("12");
  });
});

describe("the Edit tab holds the tools (lightbox design C)", () => {
  it("heads the tab with the mark tools, eight across, crop left out", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const wrapper = await mountPanel({ paint: fakePaint() });
    const keys = wrapper
      .findAll(".paint-toolbox-grid .paint-tool-key")
      .map((key) => key.text());
    expect(keys).toEqual(["W", "R", "O", "L", "B", "E", "X", "I"]);
  });

  it("offers a size only with a brush or eraser in hand, stepped by − and +", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const paint = fakePaint();
    const wrapper = await mountPanel({ paint });
    paint.tool.value = "rect";
    await flush();
    expect(wrapper.find(".paint-size").exists()).toBe(false);
    paint.tool.value = "brush";
    await flush();
    expect(wrapper.find(".paint-size-value").text()).toBe("24 px");
    await wrapper.find('[aria-label="Larger brush (+)"]').trigger("click");
    await wrapper.find('[aria-label="Smaller brush (−)"]').trigger("click");
    expect(paint.stepBrushSize.mock.calls).toEqual([[1], [-1]]);
  });

  it("takes back a selection step from the footer", async () => {
    listWorkflowCards.mockResolvedValue({ cards: [...CARDS, INPAINT] });
    const paint = fakePaint([RECT]);
    const wrapper = await mountPanel({ paint });
    await wrapper.find(".edit-undo").trigger("click");
    expect(paint.undo).toHaveBeenCalledTimes(1);
  });

  it("folds the Prompt from its label, as every other head", async () => {
    resetFoldSections();
    listWorkflowCards.mockResolvedValue({ cards: CARDS });
    const wrapper = await mountPanel({ paint: fakePaint() });
    const section = wrapper.find('section[aria-label="Prompt"]');
    const label = section.find(".section-head__label > span");
    // Named by the head, with no <label> to take the click elsewhere.
    expect(section.find("textarea").attributes("aria-labelledby")).toBe(
      label.attributes("id"),
    );
    expect(section.find("label").exists()).toBe(false);
    const expanded = () =>
      section.find(".section-head__chevron").attributes("aria-expanded");
    const inert = () => section.find(".fold-section__clip").attributes("inert");
    expect([expanded(), inert()]).toEqual(["true", undefined]);
    await label.trigger("click");
    expect(expanded()).toBe("false");
    expect(inert()).toBeDefined();
    await label.trigger("click");
    expect([expanded(), inert()]).toEqual(["true", undefined]);
    // The Guide rings these by their markers.
    for (const id of ["mark-where", "quick-changes"]) {
      expect(wrapper.find(`[data-guide="edit-picture.${id}"]`).exists()).toBe(true);
    }
  });

  it("gives the Quick changes a section of their own", async () => {
    listWorkflowCards.mockResolvedValue({ cards: CARDS });
    const wrapper = mount(LightboxEditPanel, {
      props: { pictureId: 7, active: true },
      slots: { "quick-changes": "<p class='quick'>Rotate left</p>" },
      global: { stubs: { AppButton: true, "v-icon": true, Tooltip: true } },
    });
    await flush();
    await flush();
    expect(wrapper.find('section[aria-label="Quick changes"] .quick').exists()).toBe(true);
  });

  it("without ComfyUI holds only the Quick changes and reads no workflows", async () => {
    listWorkflowCards.mockClear();
    const wrapper = mount(LightboxEditPanel, {
      props: { pictureId: 7, active: true, comfyuiConfigured: false },
      slots: { "quick-changes": "<p class='quick'>Rotate left</p>" },
      global: { stubs: { AppButton: true, "v-icon": true, Tooltip: true } },
    });
    await flush();
    expect(listWorkflowCards).not.toHaveBeenCalled();
    expect(wrapper.find(".quick").exists()).toBe(true);
    expect(wrapper.text()).not.toContain("Run edit");
  });
});

// What the scope gets: Change is the workflow and the prompt (with Detail face among its quick changes); Skin is
// the pane the Lightbox fills.
describe("the Edit tab's What and Scope", () => {
  const SKIN = '<div class="pane-skin">Skin pane</div>';

  it("Change is the default: the workflow's Run edit button and the scope of the whole picture", async () => {
    const wrapper = await mountPanel({ paint: fakePaint() });
    expect(wrapper.get('[data-testid="edit-what"] [aria-checked=true]').text()).toBe("Change");
    expect(wrapper.get('[data-testid="edit-scope-value"]').text()).toBe("Whole picture");
    expect(wrapper.find("button.run").exists()).toBe(true);
  });

  it("the What is Change or Skin, and picking Skin asks the Lightbox for it through update:what", async () => {
    const wrapper = await mountPanel({ paint: fakePaint() });
    const radios = wrapper.findAll('[data-testid="edit-what"] [role=radio]');
    expect(radios.map((r) => r.text())).toEqual(["Change", "Skin"]);
    await radios[1].trigger("click");
    expect(wrapper.emitted("update:what")[0]).toEqual(["skin"]);
  });

  it("Skin shows only the Skin pane", async () => {
    const wrapper = await mountPanel({ paint: fakePaint(), what: "skin", slots: { skin: SKIN } });
    expect(wrapper.find(".pane-skin").exists()).toBe(true);
    expect(wrapper.find("button.run").exists()).toBe(false);
  });

  // The tools and the What track stay where they are: switching the What changes nothing above the track.
  it("switching between Change and Skin leaves everything above the What track in place", async () => {
    const above = (wrapper) => wrapper.html().split('data-testid="edit-what"')[0];
    const wrapper = await mountPanel({ paint: fakePaint([RECT]), what: "change", slots: { skin: SKIN } });
    const onChange = above(wrapper);
    await wrapper.setProps({ what: "skin" });
    expect(above(wrapper)).toBe(onChange);
  });

  // Without ComfyUI the What track is still there: Change never shows Skin, and Skin never shows Change.
  it("without ComfyUI, Change shows no Skin, and Skin shows no Change", async () => {
    const QUICK = '<div class="pane-quick">Quick changes</div>';
    const wrapper = await mountPanel({
      paint: fakePaint(),
      comfyuiConfigured: false,
      what: "change",
      slots: { "quick-changes": QUICK, skin: SKIN },
    });
    expect(wrapper.find(".pane-quick").exists()).toBe(true);
    expect(wrapper.find(".pane-skin").exists()).toBe(false);

    await wrapper.setProps({ what: "skin" });
    expect(wrapper.find(".pane-skin").exists()).toBe(true);
    expect(wrapper.find(".pane-quick").exists()).toBe(false);
  });

  // Body freckles are drawn in the selection and need no ComfyUI.
  it.each([
    ["ComfyUI", false],
    ["an edit workflow", true],
  ])("without %s, Skin has the mark tools, Clear and Undo stroke, but no Extend", async (_, comfyuiConfigured) => {
    listWorkflowCards.mockResolvedValue({ cards: [] });
    const paint = fakePaint([RECT]);
    const wrapper = await mountPanel({
      paint,
      comfyuiConfigured,
      what: "skin",
      slots: { skin: SKIN },
    });
    await wrapper.get('[aria-label="Brush (B)"]').trigger("click");
    expect(paint.setTool).toHaveBeenCalledWith("brush");
    expect(wrapper.find('[aria-label="Extend (X)"]').exists()).toBe(false);
    await wrapper.get(".edit-sec-act--clear").trigger("click");
    expect(paint.clear).toHaveBeenCalled();
    await wrapper.get(".edit-undo").trigger("click");
    expect(paint.undo).toHaveBeenCalled();
    // Nothing to run, so no Run; the lightbox asks this for the tools' keys.
    expect(wrapper.text()).not.toContain("Run edit");
    expect(wrapper.vm.$.exposed.nothingToRun()).toBe(true);
    // Change has no toolbox to put the brush down with.
    await wrapper.setProps({ what: "change" });
    expect(paint.setTool).toHaveBeenLastCalledWith(null);
  });

  it("with a selection the scope counts its areas, and Undo stroke stays in every What", async () => {
    const wrapper = await mountPanel({ paint: fakePaint([RECT, RECT]), what: "skin", slots: { skin: SKIN } });
    expect(wrapper.get('[data-testid="edit-scope-value"]').text()).toBe("Selection · 2 areas");
    expect(wrapper.findAll("button").some((b) => b.text().includes("Undo stroke"))).toBe(true);
  });
});
