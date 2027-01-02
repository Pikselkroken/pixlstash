// The lightbox's Recipe section (#1313): what it draws, and where it sends you.

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";

import { useNoticeStore } from "../../stores/useNoticeStore";

// Mocked rather than given a real router: the panel is mounted alone, and a
// real one would have to carry every app route to resolve two names.
const nav = vi.hoisted(() => ({ push: null }));
vi.mock("vue-router", async () => {
  const { vi: vitest } = await import("vitest");
  nav.push = vitest.fn();
  return { useRouter: () => ({ push: nav.push }) };
});

// A real ref: the panel reads `isReadOnly` to tell a share-link reader's
// refusal apart from an unconfigured machine's (#1406).
const isReadOnly = vi.hoisted(() => ({ value: false }));
vi.mock("../../utils/apiClient", () => ({
  API_BASE_URL: "/api/v1",
  isReadOnly,
}));
vi.mock("../../api/pictures", () => ({
  pictureThumbnailUrl: (id) => `/api/v1/pictures/thumbnails/${id}.webp`,
}));
const copyText = vi.hoisted(() => vi.fn(async () => true));
vi.mock("../../utils/clipboard", () => ({ copyText }));
const getPictureWorkflow = vi.hoisted(() => vi.fn());
vi.mock("../../api/comfyui", () => ({ getPictureWorkflow }));
const listSavedRecipes = vi.hoisted(() => vi.fn(async () => []));
vi.mock("../../api/recipes", () => ({ listSavedRecipes }));
const listAdapters = vi.hoisted(() => vi.fn(async () => []));
vi.mock("../../api/modelShelf", () => ({ listAdapters }));
const listWorkflowCards = vi.hoisted(() => vi.fn(async () => ({ cards: [] })));
vi.mock("../../api/workflows", () => ({ listWorkflowCards }));

import {
  foldSection,
  openSection,
  resetFoldSections,
} from "../../composables/useFoldSections";
import LightboxRecipePanel from "./LightboxRecipePanel.vue";

const RECIPE = {
  summary: "API Workflow · 12 nodes",
  isApiFormat: true,
  positive_prompt: "a castle on a hill",
  topologyHash: "f00d",
  modelSlots: [
    {
      name: "realvis.safetensors",
      widget: "ckpt_name",
      strength: null,
      model_id: 3,
      verified: false,
    },
    {
      name: "style.safetensors",
      widget: "lora_sha256",
      strength: 0.8,
      model_id: 7,
      verified: true,
    },
    {
      name: "gone.safetensors",
      widget: "lora_name",
      strength: 0.5,
      model_id: null,
      verified: false,
    },
    // A quant postfix on a model the shelf does not hold: its name is the only
    // source, and the id is served folded (`fp8_e4m3`, never `f8_e4m3`).
    {
      name: "t5xxl_fp8_e4m3fn.safetensors",
      widget: "clip_name",
      strength: null,
      quant: "fp8_e4m3",
      model_id: null,
      verified: false,
    },
  ],
  negativePrompt: "blurry, watermark",
  seedText: "18446744073709551615",
  // One settings reading for the whole app: `extract_recipe_extras`' dict,
  // which the Remix dialog reads too.
  settings: {
    steps: 20,
    cfg: 2,
    sampler_name: "euler",
    scheduler: "sgm_uniform",
    width: 832,
    height: 1216,
  },
  inputs: [
    {
      node_ref: "7",
      position: 0,
      pixel_sha: "a".repeat(64),
      input_picture_id: 42,
    },
    {
      node_ref: "8",
      position: 0,
      pixel_sha: "b".repeat(64),
      input_picture_id: null,
    },
  ],
};

function render(props = {}) {
  return mount(LightboxRecipePanel, {
    props: {
      recipe: RECIPE,
      pictureId: 7,
      // The default is a working machine, so a test that says nothing about
      // the machine is testing the picture, not the setup.
      comfyuiConfigured: true,
      ...props,
    },
    global: {
      stubs: {
        "v-icon": true,
        Tooltip: true,
        // Bound, not merely declared: a stub that swallows `disabled` would
        // make the assertion below pass however the panel behaved.
        AppButton: {
          props: ["disabled"],
          template: '<button :disabled="disabled"><slot/></button>',
        },
        // Stubbed for its PROPS, not its pixels: it is a real Vuetify dialog
        // and this suite mounts no Vuetify. What the panel hands it is the
        // contract worth pinning here.
        SaveRecipeDialog: {
          name: "SaveRecipeDialog",
          props: [
            "workflowId",
            "prompt",
            "negative",
            "loras",
            "seed",
            "sourcePictureId",
          ],
          template: "<div />",
        },
      },
    },
  });
}

/** The Settings grid as `{label: value}`, in the order it is drawn. */
function settingsOf(wrapper) {
  return wrapper
    .findAll(".recipe-kv-item")
    .map((row) => [row.find("dt").text(), row.find("dd").text()]);
}

const negativeOf = (wrapper) =>
  wrapper.find('.recipe-negative').text();

const GRAPH = { 4: { class_type: "CheckpointLoaderSimple" } };

beforeEach(() => {
  // The Save dialog this panel now opens is a Pinia consumer.
  setActivePinia(createPinia());
  nav.push.mockClear();
  copyText.mockClear();
  getPictureWorkflow.mockReset();
  getPictureWorkflow.mockResolvedValue({
    workflow: GRAPH,
    is_api_format: false,
  });
  listSavedRecipes.mockReset();
  listSavedRecipes.mockResolvedValue([]);
  listAdapters.mockReset();
  listAdapters.mockResolvedValue([]);
  listWorkflowCards.mockReset();
  listWorkflowCards.mockResolvedValue({ cards: [] });
  isReadOnly.value = false;
  resetFoldSections();
});

/** Open the workflow box and let its lazy read land. */
async function openGraph(wrapper) {
  const box = wrapper.find(".recipe-json");
  const toggle = box.find(".section-head__chevron");
  if (toggle.attributes("aria-expanded") === "false") await toggle.trigger("click");
  await flushPromises();
  return box;
}

describe("LightboxRecipePanel", () => {
  it("says so, rather than drawing an empty tab, with no recipe", () => {
    const wrapper = mount(LightboxRecipePanel, {
      props: { recipe: null },
      global: { stubs: { "v-icon": true, Tooltip: true, AppButton: true } },
    });
    expect(wrapper.find(".recipe-empty").exists()).toBe(true);
    expect(wrapper.find(".recipe-chip").exists()).toBe(false);
  });

  it("names every model and the strength each LoRA was loaded at", () => {
    // The DERIVED name, the same one the workflow card's chips carry: the
    // lightbox is one click from that card, and two spellings of one model that
    // close together is the drift both are named from one parser to avoid.
    const chips = render().findAll(".recipe-chip");
    expect(chips.map((c) => c.find(".recipe-chip-name").text())).toEqual([
      "realvis",
      "style",
      "gone",
      "t5xxl",
    ]);
    // A checkpoint has no strength, so it prints none rather than a zero.
    expect(chips[0].find(".recipe-chip-strength").exists()).toBe(false);
    expect(chips[1].find(".recipe-chip-strength").text()).toBe("0.80");
  });

  it("shows the precision it stripped off the name, and only where there is one", () => {
    // Without this the last two chips would read `t5xxl` and `gone` with
    // nothing saying the first is an FP8 build - which is the whole of what
    // stripping the postfix costs if the badge is missing.
    const chips = render().findAll(".recipe-chip");
    expect(chips.map((c) => c.find(".recipe-chip-quant").exists())).toEqual([
      false,
      false,
      false,
      true,
    ]);
    expect(chips[3].find(".recipe-chip-quant").text()).toBe("FP8 E4M3");
  });

  it("keeps the raw filename in the hover text", () => {
    // The chip shows a name we made; the file's own string is what a reader
    // pastes into a ComfyUI node, so it must not be the thing that was lost.
    const tooltips = render()
      .findAll(".recipe-chip")
      .map((chip) => chip.find("tooltip-stub").attributes("text"));
    expect(tooltips[3]).toContain("t5xxl_fp8_e4m3fn.safetensors");
  });

  it("ticks only the model the recipe named by its digest", () => {
    // The badge is the feature's whole claim: a ticked chip says "this exact
    // file", an unticked one says "a file called that". Asserted per chip, so
    // inverting the condition cannot leave the suite green.
    const badged = render()
      .findAll(".recipe-chip")
      .map((chip) => chip.find(".recipe-chip-badge").exists());
    expect(badged).toEqual([false, true, false, false]);
  });

  it("copies the prompt from the Prompt heading", async () => {
    const wrapper = render();
    const promptHeading = wrapper
      .find('section[aria-label="Prompt"]');
    await promptHeading.find(".recipe-sec-act").trigger("click");
    expect(copyText).toHaveBeenCalledWith(RECIPE.positive_prompt);
  });

  it("draws a JSON prompt as its fields and still copies the raw text", async () => {
    const json = JSON.stringify({
      summary: { caption: "A reference sheet." },
      items: [{ caption: "Panel 1.", bbox: [1, 2, 3, 4] }],
    });
    const wrapper = render({ recipe: { ...RECIPE, positive_prompt: json } });
    const rows = wrapper
      .findAll(".recipe-prompt-row")
      .map((row) => row.findAll("span").map((span) => span.text()));
    expect(rows).toEqual([
      ["Summary"],
      ["Caption", "A reference sheet."],
      ["Items"],
      ["Caption", "Panel 1."],
      ["Bbox", "1, 2, 3, 4"],
    ]);
    expect(wrapper.text()).not.toContain('{"summary"');
    const promptHeading = wrapper
      .find('section[aria-label="Prompt"]');
    await promptHeading.find(".recipe-sec-act").trigger("click");
    expect(copyText).toHaveBeenCalledWith(json);
  });

  // The prompt is cut at 15 lines and the negative at 10 (CSS, which jsdom
  // does not lay out). What is tested is the toggle: offered only when the
  // text is taller than its box, which jsdom never is unless told.
  it("offers no toggle when nothing is cut", async () => {
    const wrapper = render();
    await flushPromises();
    expect(wrapper.find(".recipe-clamp--prompt").exists()).toBe(true);
    expect(wrapper.find(".recipe-clamp--negative").exists()).toBe(true);
    expect(wrapper.find(".recipe-clamp-toggle").exists()).toBe(false);
  });

  describe("a prompt taller than its lines", () => {
    let spies = [];
    beforeEach(() => {
      spies = [
        vi.spyOn(Element.prototype, "scrollHeight", "get").mockReturnValue(900),
        vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(300),
      ];
    });
    afterEach(() => spies.forEach((spy) => spy.mockRestore()));

    const promptToggle = (wrapper) =>
      wrapper.find(".recipe-clamp--prompt + .recipe-clamp-toggle");
    const negativeToggle = (wrapper) =>
      wrapper.find(".recipe-clamp--negative + .recipe-clamp-toggle");

    it("opens the full prompt in place, and closes it again", async () => {
      const wrapper = render();
      await flushPromises(); // the measure lands as the ref is set
      const clamp = wrapper.find(".recipe-clamp--prompt");
      expect(promptToggle(wrapper).text()).toBe("Show full prompt");
      expect(promptToggle(wrapper).attributes("aria-expanded")).toBe("false");
      expect(promptToggle(wrapper).attributes("aria-controls")).toBe(
        clamp.attributes("id"),
      );
      expect(negativeToggle(wrapper).attributes("aria-controls")).toBe(
        wrapper.find(".recipe-clamp--negative").attributes("id"),
      );
      expect(clamp.attributes("id")).not.toBe(
        wrapper.find(".recipe-clamp--negative").attributes("id"),
      );
      expect(clamp.classes()).not.toContain("recipe-clamp--open");

      await promptToggle(wrapper).trigger("click");
      expect(clamp.classes()).toContain("recipe-clamp--open");
      expect(promptToggle(wrapper).text()).toBe("Show less");
      expect(promptToggle(wrapper).attributes("aria-expanded")).toBe("true");

      await promptToggle(wrapper).trigger("click");
      expect(clamp.classes()).not.toContain("recipe-clamp--open");
    });

    it("gives the negative prompt its own toggle", async () => {
      const wrapper = render();
      await flushPromises(); // the measure lands as the ref is set
      await negativeToggle(wrapper).trigger("click");
      expect(wrapper.find(".recipe-clamp--negative").classes()).toContain(
        "recipe-clamp--open",
      );
      expect(wrapper.find(".recipe-clamp--prompt").classes()).not.toContain(
        "recipe-clamp--open",
      );
    });

    // The panel outlives the picture as the filmstrip walks.
    it("starts the next picture closed", async () => {
      const wrapper = render();
      await flushPromises(); // the measure lands as the ref is set
      await promptToggle(wrapper).trigger("click");
      await negativeToggle(wrapper).trigger("click");
      await wrapper.setProps({
        recipe: { ...RECIPE, positive_prompt: "another prompt" },
      });
      await flushPromises();
      expect(wrapper.find(".recipe-clamp--open").exists()).toBe(false);
      expect(promptToggle(wrapper).text()).toBe("Show full prompt");
    });
  });

  // The v1.12 design drops the raw graph; it is kept because pasting a
  // workflow into ComfyUI and saving the JSON are both real uses of it. It is
  // fetched only when the box is opened: it is the one large thing here, and
  // the recipe read runs on every filmstrip step.
  it("reads the graph only when the box is opened", async () => {
    const wrapper = render();
    expect(getPictureWorkflow).not.toHaveBeenCalled();
    const box = await openGraph(wrapper);
    expect(getPictureWorkflow).toHaveBeenCalledWith(7);
    expect(box.find("textarea").element.value).toBe(
      JSON.stringify(GRAPH, null, 2),
    );
  });

  // A screen reader read the box as a bare "edit text": the field takes the
  // box's own title as its name, so it says which graph it holds.
  it("names the graph box by its title", async () => {
    const box = await openGraph(render());
    expect(box.find("textarea").attributes("aria-label")).toBe("Workflow JSON");
  });

  it("reads the graph on mount when the section was left open", async () => {
    openSection("recipe.json");
    const wrapper = render();
    await flushPromises();
    expect(getPictureWorkflow).toHaveBeenCalledWith(7);
    expect(wrapper.find(".recipe-json textarea").element.value).toBe(
      JSON.stringify(GRAPH, null, 2),
    );
    // And on the next picture, without a press.
    await wrapper.setProps({ pictureId: 8 });
    await flushPromises();
    expect(getPictureWorkflow).toHaveBeenLastCalledWith(8);
  });

  it("folds Settings to the seed when there is nothing else to say", async () => {
    foldSection("recipe.settings");
    const head = (recipe) =>
      render({ recipe }).find('section[aria-label="Settings"] .section-head').text();
    expect(head({ ...RECIPE, settings: {} })).toContain(`Seed ${RECIPE.seedText}`);
    expect(head(RECIPE)).toContain("20 steps · CFG 2 · euler");
  });

  // The panel outlives a filmstrip step, and the Lightbox clears the recipe
  // before the next picture's arrives, so one picture's slow read can land
  // after the step.
  it.each([
    [
      "answers",
      (read) => read.resolve({ workflow: GRAPH, is_api_format: false }),
    ],
    ["fails", (read) => read.reject({ response: { status: 404 } })],
  ])(
    "never shows the previous picture's read when it %s late",
    async (_, settle) => {
      const GRAPH_B = { 9: { class_type: "KSampler" } };
      let firstRead;
      getPictureWorkflow.mockImplementation((id) =>
        id === 7
          ? new Promise((resolve, reject) => {
              firstRead = { resolve, reject };
            })
          : Promise.resolve({ workflow: GRAPH_B, is_api_format: false }),
      );
      const wrapper = render();
      await wrapper.find(".recipe-json .section-head__chevron").trigger("click");
      await wrapper.setProps({ pictureId: 8, recipe: null });
      settle(firstRead);
      await flushPromises();
      await wrapper.setProps({ recipe: { ...RECIPE, positive_prompt: "b" } });

      await openGraph(wrapper);
      expect(getPictureWorkflow).toHaveBeenLastCalledWith(8);
      expect(wrapper.find(".recipe-json textarea").element.value).toBe(
        JSON.stringify(GRAPH_B, null, 2),
      );
    },
  );

  // An API graph is not what the ComfyUI editor opens, so copying one to paste
  // back offers something that cannot work. The Metadata panel this box came
  // from guarded it the same way.
  it("offers Copy for the editor's format only", async () => {
    const editorFormat = await openGraph(render());
    const copy = editorFormat
      .findAll(".recipe-sec-act")
      .find((b) => b.text().includes("Copy"));
    expect(copy).toBeDefined();
    await copy.trigger("click");
    expect(copyText).toHaveBeenCalledWith(JSON.stringify(GRAPH, null, 2));

    getPictureWorkflow.mockResolvedValue({
      workflow: GRAPH,
      is_api_format: true,
    });
    const apiFormat = await openGraph(render());
    expect(
      apiFormat
        .findAll(".recipe-sec-act")
        .some((b) => b.text().includes("Copy")),
    ).toBe(false);
  });

  it("says so when the workflow could not be saved", async () => {
    window.pixlstashDesktop = {
      beginMediaSaveAs: vi.fn(async () => ({ canceled: false, saveId: "s1" })),
      completeMediaSaveAs: vi.fn(async () => {
        throw new Error("Disk full.");
      }),
      cancelMediaSaveAs: vi.fn(),
    };
    try {
      const box = await openGraph(render());
      await box
        .findAll(".recipe-sec-act")
        .find((b) => b.text().includes("Download"))
        .trigger("click");
      await flushPromises();
      expect(window.pixlstashDesktop.beginMediaSaveAs).toHaveBeenCalledWith(
        "comfyui_workflow.json",
      );
      const errors = useNoticeStore().notices.filter(
        (n) => n.level === "error",
      );
      expect(errors.map((n) => n.text)).toEqual(["Disk full."]);
    } finally {
      delete window.pixlstashDesktop;
    }
  });

  it("opens one Save dialog however fast Download is pressed", async () => {
    let answer;
    window.pixlstashDesktop = {
      beginMediaSaveAs: vi.fn(() => new Promise((resolve) => (answer = resolve))),
      completeMediaSaveAs: vi.fn(),
    };
    try {
      const box = await openGraph(render());
      const download = box
        .findAll(".recipe-sec-act")
        .find((b) => b.text().includes("Download"));
      await download.trigger("click");
      await download.trigger("click");
      expect(window.pixlstashDesktop.beginMediaSaveAs).toHaveBeenCalledTimes(1);
      answer({ canceled: true });
      await flushPromises();
      await download.trigger("click");
      expect(window.pixlstashDesktop.beginMediaSaveAs).toHaveBeenCalledTimes(2);
    } finally {
      delete window.pixlstashDesktop;
    }
  });

  it("makes a model on the shelf a link and one that is not inert", () => {
    const chips = render().findAll(".recipe-chip");
    expect(chips[0].element.tagName).toBe("BUTTON");
    expect(chips[2].element.tagName).toBe("SPAN");
  });

  it("opens the model shelf on the model the picture used", async () => {
    await render().findAll(".recipe-chip")[0].trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      name: "models",
      query: { model: "3" },
    });
  });

  it("opens the Workflows view on this picture's workflow", async () => {
    const wrapper = render();
    const open = wrapper
      .findAll(".recipe-sec-act")
      .find((b) => b.text().includes("Open"));
    await open.trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      name: "workflows",
      query: { topology: "f00d" },
    });
  });

  it("opens the workflow by its id, which a topology cannot name alone", async () => {
    // One topology can hold workflows of several base-model families, so a
    // picture the hub has keyed goes to its own workflow, never the topology's.
    const wrapper = render({ recipe: { ...RECIPE, workflowId: "auto:" + "e".repeat(64) } });
    const open = wrapper
      .findAll(".recipe-sec-act")
      .find((b) => b.text().includes("Open"));
    await open.trigger("click");
    expect(nav.push).toHaveBeenCalledWith({
      name: "workflows",
      query: { workflow: "auto:" + "e".repeat(64) },
    });
  });

  it("writes the settings the way the design draws them", () => {
    // Sampler in the design's order, Size built from width and height, and
    // Seed as a row of the same grid. Negative is a section of its own.
    expect(settingsOf(render())).toEqual([
      ["Steps", "20"],
      ["CFG", "2"],
      ["Sampler", "euler"],
      ["Scheduler", "sgm_uniform"],
      ["Size", "832×1216"],
      ["Seed", RECIPE.seedText],
    ]);
    expect(negativeOf(render())).toBe(RECIPE.negativePrompt);
  });

  // The same field carries A1111's own vocabulary for an A1111 picture, so the
  // rows are rendered from whatever keys arrive rather than by branching on the
  // source - which is the point of there being one settings contract.
  it("renders an A1111 picture's settings through the same grid", () => {
    const rows = Object.fromEntries(
      settingsOf(
        render({
          recipe: {
            ...RECIPE,
            source: "a1111",
            settings: {
              steps: 25,
              sampler: "Euler a",
              cfg_scale: 7,
              size: "512x768",
            },
          },
        }),
      ),
    );
    expect(rows).toMatchObject({
      Steps: "25",
      CFG: "7",
      Sampler: "Euler a",
      Size: "512x768",
    });
  });

  it("prints a 64-bit seed exactly, which a JS number cannot hold", () => {
    // 18446744073709551615 parsed as a Number renders 18446744073709552000.
    const seed = settingsOf(render()).find(([label]) => label === "Seed")[1];
    expect(seed).toBe(RECIPE.seedText);
  });

  it("says none for a seed or a negative prompt the recipe does not have", () => {
    const wrapper = render({
      recipe: { ...RECIPE, seedText: null, negativePrompt: null },
    });
    expect(Object.fromEntries(settingsOf(wrapper)).Seed).toBe("none");
    expect(negativeOf(wrapper)).toBe("No negative prompt.");
  });

  it("leaves out a setting the graph never set", () => {
    const labels = settingsOf(
      render({ recipe: { ...RECIPE, settings: [] } }),
    ).map(([label]) => label);
    // Only the one that always speaks, because its absence is itself a fact.
    expect(labels).toEqual(["Seed"]);
  });

  it("shows a thumbnail per run input, and marks one that has left", () => {
    const inputs = render().findAll(".recipe-input");
    expect(inputs).toHaveLength(2);
    expect(inputs[0].find("img").attributes("src")).toBe(
      "/api/v1/pictures/thumbnails/42.webp",
    );
    expect(inputs[1].find("img").exists()).toBe(false);
    expect(inputs[1].classes()).toContain("recipe-input--gone");
  });

  it("falls back to the gone tile when a thumbnail will not load", async () => {
    // Otherwise the browser's broken-image glyph reads as the panel being
    // broken rather than as the picture being unshowable.
    const wrapper = render();
    await wrapper.findAll(".recipe-input")[0].find("img").trigger("error");
    const tile = wrapper.findAll(".recipe-input")[0];
    expect(tile.find("img").exists()).toBe(false);
    expect(tile.classes()).toContain("recipe-input--gone");
  });

  // The design keeps the run button visible and disabled rather than removing
  // it, with the reason as its tooltip - the same shape it gives an A1111
  // picture, whose recipe cannot be replayed either.
  //
  // `aria-disabled` and NOT the native attribute (#1406): a natively-disabled
  // button is out of the tab order, so a keyboard reader could never reach the
  // reason `aria-describedby` points at.
  it("keeps the run button visible but disabled when it cannot run", () => {
    const wrapper = render();
    const button = wrapper.find(".recipe-run");
    expect(button.exists()).toBe(true);
    expect(button.attributes("aria-disabled")).toBe("true");
    expect(button.attributes("disabled")).toBeUndefined();
  });

  it("says why it cannot run, in prose and as the button's description", () => {
    const wrapper = render();
    const reason = wrapper.find(".recipe-run-reason");
    expect(reason.exists()).toBe(true);
    expect(wrapper.find(".recipe-run").attributes("aria-describedby")).toBe(
      reason.attributes("id"),
    );
  });

  // The whole point of the four reasons is that they are NOT interchangeable:
  // each sends the reader somewhere different, and three of them would be a
  // lie in the other two's situations.
  it("blames the machine only when the machine is the problem", () => {
    const wrapper = render({ comfyuiConfigured: false });
    expect(wrapper.find(".recipe-run-reason").text()).toContain(
      "ComfyUI is not connected",
    );
  });

  it("blames the session, not the machine, on a read-only view", () => {
    // A share link CAN read a recipe - the route is picture-scoped - so this
    // is a real reader looking at a real recipe on a machine that may well
    // have ComfyUI running. Telling them it is not connected is false, and
    // sends them to a settings screen they cannot open.
    isReadOnly.value = true;
    try {
      const wrapper = render({ comfyuiConfigured: true });
      const text = wrapper.find(".recipe-run-reason").text();
      expect(text).toContain("read-only");
      expect(text).not.toContain("ComfyUI is not connected");
      expect(wrapper.find(".recipe-run").attributes("aria-disabled")).toBe(
        "true",
      );
    } finally {
      isReadOnly.value = false;
    }
  });

  it("disables the input action for a read-only view, as the menus do", () => {
    // Present but dead, which is what both context-menu copies of this action
    // do (`:disabled="isReadOnly"`). Hiding it here and disabling it there
    // would make one action behave two ways.
    isReadOnly.value = true;
    try {
      const wrapper = render({ comfyuiConfigured: true });
      const button = wrapper
        .findAll("button")
        .find((b) => b.text().includes("Use as input"));
      expect(button).toBeDefined();
      expect(button.attributes("aria-disabled")).toBe("true");
    } finally {
      isReadOnly.value = false;
    }
  });

  it("does not act when the dead input action is clicked anyway", async () => {
    isReadOnly.value = true;
    try {
      const wrapper = render({ comfyuiConfigured: true });
      const button = wrapper
        .findAll("button")
        .find((b) => b.text().includes("Use as input"));
      await button.trigger("click");
      expect(wrapper.emitted("use-as-input")).toBeUndefined();
    } finally {
      isReadOnly.value = false;
    }
  });

  it("describes each button by its own reason when the two differ", () => {
    // A read-only reader looking at an A1111 picture is refused twice, for two
    // different reasons: pointing both buttons at one sentence would describe
    // one of them with the other's problem.
    isReadOnly.value = true;
    try {
      const wrapper = render({
        recipe: { ...RECIPE, source: "a1111", available: false },
        comfyuiConfigured: true,
      });
      const run = wrapper.find(".recipe-run");
      const input = wrapper
        .findAll("button")
        .find((b) => b.text().includes("Use as input"));
      const runDesc = run.attributes("aria-describedby");
      const inputDesc = input.attributes("aria-describedby");
      expect(runDesc).toBeTruthy();
      expect(inputDesc).toBeTruthy();
      expect(inputDesc).not.toBe(runDesc);
      expect(wrapper.find(`#${runDesc}`).text()).toContain("A1111 or Forge");
      expect(wrapper.find(`#${inputDesc}`).text()).toContain("read-only");
    } finally {
      isReadOnly.value = false;
    }
  });

  it("shares one sentence when the two refusals coincide", () => {
    // Read-only, ordinary ComfyUI picture: both buttons are refused for the
    // same reason, and it is printed once.
    isReadOnly.value = true;
    try {
      const wrapper = render({ comfyuiConfigured: true });
      const input = wrapper
        .findAll("button")
        .find((b) => b.text().includes("Use as input"));
      expect(input.attributes("aria-describedby")).toBe(
        wrapper.find(".recipe-run").attributes("aria-describedby"),
      );
      expect(wrapper.findAll(".recipe-run-reason")).toHaveLength(1);
    } finally {
      isReadOnly.value = false;
    }
  });

  it("hides the input action with no ComfyUI to run anything on", () => {
    const wrapper = render({ comfyuiConfigured: false });
    expect(
      wrapper
        .findAll("button")
        .some((b) => b.text().includes("Use as input")),
    ).toBe(false);
  });

  it("asks for a run when it can", async () => {
    const wrapper = render({ canGenerateVariants: true });
    const button = wrapper.find(".recipe-run");
    expect(button.attributes("aria-disabled")).toBeUndefined();
    expect(wrapper.find(".recipe-run-reason").exists()).toBe(false);
    await button.trigger("click");
    expect(wrapper.emitted("run")).toHaveLength(1);
  });

  // An A1111 picture fills the whole tab and still cannot be replayed: there
  // is no graph for ComfyUI to run. The reason has to say that rather than
  // "ComfyUI is not connected", which would send the reader to the settings.
  it("refuses an A1111 picture for its own reason, with ComfyUI connected", async () => {
    const wrapper = render({
      recipe: { ...RECIPE, source: "a1111", available: false, reason: "a1111" },
      canGenerateVariants: true,
    });
    const button = wrapper.find(".recipe-run");
    expect(button.attributes("aria-disabled")).toBe("true");
    expect(wrapper.find(".recipe-run-reason").text()).toContain(
      "A1111 or Forge",
    );
    await button.trigger("click");
    expect(wrapper.emitted("run")).toBeUndefined();
  });

  it("names the graph's own reason when the server gave one", () => {
    const wrapper = render({
      recipe: { ...RECIPE, available: false, reason: "no_seed_input" },
      canGenerateVariants: true,
    });
    expect(wrapper.find(".recipe-run-reason").text()).toContain(
      "no seed to change",
    );
  });

  // ── The editor graph ──────────────────────────────────────────────────
  //
  // A picture that carries ComfyUI's editor graph and not the API one the
  // server ran. PixlStash rebuilds it to run it; a rebuild that could not be
  // exact is refused, and the refusal has to say which node stopped it, or the
  // reader is sent nowhere.

  // Shaped like the server's own `_editor_graph_recipe_payload`, not like
  // RECIPE with two fields changed: that payload carries NO settings, no
  // negative prompt and no model slots, and a fixture that kept them proved
  // the panel *can* render a full recipe rather than what it does here.
  const EDITOR_REFUSAL = {
    ...RECIPE,
    available: false,
    reason: "editor_graph",
    summary: "Editor Workflow · 4 nodes · 3 links",
    settings: {},
    negativePrompt: null,
    modelSlots: [],
    inputs: [],
    conversionProblems: [
      "this ComfyUI has no node class 'SomeCustomPackNode'",
      "KSampler (node 3) carries 5 widget values, and its inputs account for 4",
    ],
  };

  it("explains an editor graph that could not be rebuilt", () => {
    const wrapper = render({
      recipe: EDITOR_REFUSAL,
      canGenerateVariants: true,
    });
    expect(wrapper.find(".recipe-run-reason").text()).toContain(
      "could not rebuild",
    );
    // Not the fallback sentence: an unmapped reason reads "cannot be run
    // again", which would say nothing about what to go and fix.
    expect(wrapper.find(".recipe-run-reason").text()).not.toContain(
      "This picture's recipe cannot be run again",
    );
  });

  // The same picture when ComfyUI was not asked: the owner's ComfyUI was not
  // running, or the session is a share link, whose read never asks it.
  const UNASKED = {
    ...EDITOR_REFUSAL,
    reason: "comfyui_unreachable",
    conversionProblems: ["PixlStash does not know which nodes ComfyUI has"],
  };

  it("asks the owner to start a ComfyUI it could not reach", () => {
    const wrapper = render({ recipe: UNASKED, comfyuiConfigured: true });
    expect(wrapper.find(".recipe-run-reason").text()).toContain(
      "Start ComfyUI",
    );
  });

  it("does not ask a read-only reader to start ComfyUI", () => {
    isReadOnly.value = true;
    try {
      const wrapper = render({ recipe: UNASKED, comfyuiConfigured: true });
      expect(wrapper.text()).not.toContain("Start ComfyUI");
      expect(wrapper.find(".recipe-run-reason").text()).toContain("read-only");
    } finally {
      isReadOnly.value = false;
    }
  });

  it("lists each thing that stopped the rebuild", () => {
    const wrapper = render({
      recipe: EDITOR_REFUSAL,
      canGenerateVariants: true,
    });
    const problems = wrapper
      .findAll(".recipe-run-problems li")
      .map((li) => li.text());
    expect(problems).toEqual(EDITOR_REFUSAL.conversionProblems);
  });

  it("shows the recipe itself even though it cannot be run", () => {
    // The distinction the whole path exists for: this picture WAS made in
    // ComfyUI, so the prompt and the models are there to read.
    const wrapper = render({ recipe: EDITOR_REFUSAL });
    expect(wrapper.find(".recipe-workflow").text()).toBe(
      "Editor Workflow · 4 nodes · 3 links",
    );
    expect(wrapper.find(".recipe-prompt").text()).toBe(RECIPE.positive_prompt);
  });

  it("says the negative prompt was not read, never that there is none", () => {
    // "none" is a claim about the workflow. This workflow was not read, so
    // making it would be telling the reader something PixlStash does not know.
    const wrapper = render({ recipe: EDITOR_REFUSAL });
    expect(negativeOf(wrapper)).toMatch(/^Not read: PixlStash could not rebuild/);
  });

  it("still says none on a graph it DID read", () => {
    // The control: over-reporting "not read" would hide a real fact, which is
    // its own regression.
    const wrapper = render({ recipe: { ...RECIPE, negativePrompt: null } });
    expect(negativeOf(wrapper)).toBe("No negative prompt.");
  });

  it("keeps the seed it did read off a refused editor graph", () => {
    // The seed comes off the editor graph directly, so it is known even when
    // the rebuild failed - blanket "not read" would throw that away.
    const wrapper = render({ recipe: EDITOR_REFUSAL });
    const seed = settingsOf(wrapper).find(([label]) => label === "Seed");
    expect(seed[1]).toBe(RECIPE.seedText);
  });

  it("prints no problem list for every other recipe", () => {
    const wrapper = render({ recipe: RECIPE, canGenerateVariants: true });
    expect(wrapper.find(".recipe-run-problems").exists()).toBe(false);
  });

  it("offers the picture as a workflow's input, whatever Run… says", async () => {
    const wrapper = render({
      recipe: { ...RECIPE, source: "a1111", available: false, reason: "a1111" },
      comfyuiConfigured: true,
    });
    const useAsInput = wrapper
      .findAll("button")
      .find((b) => b.text().includes("Use as input"));
    expect(useAsInput).toBeDefined();
    await useAsInput.trigger("click");
    expect(wrapper.emitted("use-as-input")).toHaveLength(1);
  });

  // ── Saved recipes (v1.12 F6) ──────────────────────────────────────────────
  //
  // The banner and the button answer the same question, so they are asserted
  // together: a picture whose prompt and LoRA file names are a saved recipe's
  // is a picture that recipe already keeps, and offering to keep it again is
  // the bug.

  /** The recipe payload as the lightbox now builds it, with a card behind it. */
  const ON_A_CARD = {
    ...RECIPE,
    workflowId: "c".repeat(64),
    loraNames: ["style.safetensors", "gone.safetensors"],
  };

  it("says nothing about saved recipes for a picture on no card", async () => {
    const wrapper = render();
    await flushPromises();
    expect(listSavedRecipes).not.toHaveBeenCalled();
    expect(wrapper.find(".recipe-match").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("Save as recipe");
  });

  it("offers to keep the look of a picture no recipe matches", async () => {
    listSavedRecipes.mockResolvedValue([
      { id: 1, name: "Something else", prompt: "a different prompt", loras: [] },
    ]);
    const wrapper = render({ recipe: ON_A_CARD });
    await flushPromises();
    expect(listSavedRecipes).toHaveBeenCalledWith(ON_A_CARD.workflowId);
    expect(wrapper.find(".recipe-match").exists()).toBe(false);
    expect(wrapper.text()).toContain("Save as recipe");
    expect(wrapper.text()).not.toContain("Saved");
  });

  it("names the saved recipe this picture matches, and says Saved", async () => {
    listSavedRecipes.mockResolvedValue([
      {
        id: 4,
        name: "Rainy tram platform",
        // The same prompt, and the same LoRA file names in the other order
        // and with a folder in front: the server's own key normalises both.
        prompt: "  a castle on a hill  ",
        loras: [
          { filename: "loras/GONE.safetensors" },
          { filename: "style.safetensors" },
        ],
      },
    ]);
    const wrapper = render({ recipe: ON_A_CARD });
    await flushPromises();

    const banner = wrapper.find(".recipe-match");
    expect(banner.exists()).toBe(true);
    expect(banner.text()).toContain("Matches your saved recipe");
    expect(banner.text()).toContain("Rainy tram platform");

    const saved = wrapper
      .findAll("button")
      .find((button) => button.text().trim() === "Saved");
    expect(saved).toBeTruthy();
  });

  it("does not offer to save from a read-only view", async () => {
    isReadOnly.value = true;
    try {
      const wrapper = render({ recipe: ON_A_CARD });
      await flushPromises();
      expect(wrapper.text()).not.toContain("Save as recipe");
    } finally {
      isReadOnly.value = false;
    }
  });

  it("asks nothing of an owner-only route on a read-only view", async () => {
    isReadOnly.value = true;
    try {
      const wrapper = render({ recipe: ON_A_CARD });
      await flushPromises();
      // Every route under /recipes is OWNER_ONLY, so this is a guaranteed 403
      // — and the filmstrip would fire it on every step.
      expect(listSavedRecipes).not.toHaveBeenCalled();
      expect(wrapper.text()).not.toContain("Save as recipe");
    } finally {
      isReadOnly.value = false;
    }
  });

  it("reads the card's recipes once, not once per filmstrip step", async () => {
    const wrapper = render({ recipe: ON_A_CARD });
    await flushPromises();
    expect(listSavedRecipes).toHaveBeenCalledTimes(1);

    // What stepping actually looks like: `Lightbox` nulls the recipe
    // before each read, so the key goes key → undefined → key.
    await wrapper.setProps({ recipe: null });
    await wrapper.setProps({ recipe: { ...ON_A_CARD } });
    await flushPromises();
    expect(listSavedRecipes).toHaveBeenCalledTimes(1);
  });

  it("matches nothing when the recipe keeps neither prompt nor LoRA", async () => {
    // The key of an empty recipe is also the key of every picture PixlStash
    // has not read the metadata out of, which the server refuses to credit.
    listSavedRecipes.mockResolvedValue([
      { id: 9, name: "Empty", prompt: "", loras: [] },
    ]);
    const wrapper = render({
      recipe: { ...ON_A_CARD, positive_prompt: null, loraNames: [] },
    });
    await flushPromises();
    expect(wrapper.find(".recipe-match").exists()).toBe(false);
    expect(wrapper.text()).toContain("Save as recipe");
  });

  it("keeps the Saved button reachable, and inert, for a keyboard reader", async () => {
    listSavedRecipes.mockResolvedValue([
      { id: 4, name: "Rainy tram platform", prompt: "a castle on a hill", loras: [] },
    ]);
    const wrapper = render({ recipe: { ...ON_A_CARD, loraNames: [] } });
    await flushPromises();
    const saved = wrapper
      .findAll("button")
      .find((button) => button.text().trim() === "Saved");
    expect(saved).toBeTruthy();
    // Never native `disabled`: that takes the button out of the tab order, so
    // the sentence `aria-describedby` points at could never be reached.
    expect(saved.attributes("disabled")).toBeUndefined();
    expect(saved.attributes("aria-disabled")).toBe("true");
    expect(wrapper.text()).toContain("Already kept as");
  });

  it("resolves a LoRA's digest and strength before saving it", async () => {
    // The graph names the file with a folder and a capital; `model_slots`
    // carries the same file already normalized, and only the shelf has the
    // digest that `POST /workflows/run` needs to apply it at all.
    listAdapters.mockResolvedValue([
      { filename: "loras/Style.safetensors", sha256: "deadbeef" },
    ]);
    const wrapper = render({
      recipe: { ...ON_A_CARD, loraNames: ["Styles/Style.SAFETENSORS"] },
    });
    await flushPromises();
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("Save as recipe"))
      .trigger("click");
    await flushPromises();

    const dialog = wrapper.findComponent({ name: "SaveRecipeDialog" });
    expect(dialog.exists()).toBe(true);
    expect(dialog.props("loras")).toEqual([
      {
        filename: "Styles/Style.SAFETENSORS",
        sha256: "deadbeef",
        // 0.8 from the matching `model_slots` row, not the 1 an identity
        // comparison would silently fall back to.
        strength: 0.8,
      },
    ]);
  });

  it("says Saved straight after a save, without another read", async () => {
    const wrapper = render({ recipe: { ...ON_A_CARD, loraNames: [] } });
    await flushPromises();
    expect(wrapper.text()).toContain("Save as recipe");
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("Save as recipe"))
      .trigger("click");
    await flushPromises();
    listSavedRecipes.mockClear();

    // What `SaveRecipeDialog` hands back. The panel folds it into the list it
    // already holds, so the footer answers the gesture that just happened
    // rather than waiting on a round trip.
    wrapper.findComponent({ name: "SaveRecipeDialog" }).vm.$emit("saved", {
      id: 7,
      name: "Just kept",
      prompt: "a castle on a hill",
      loras: [],
    });
    await flushPromises();

    expect(listSavedRecipes).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("Saved");
    expect(wrapper.find(".recipe-match").text()).toContain("Just kept");
  });

  // ── The banner is a way there, not a full stop (#1480) ─────────────

  /** The card's recipes, one of which keeps this picture's look. */
  const MATCHING = [
    { id: 4, name: "Rainy tram platform", prompt: "a castle on a hill", loras: [] },
  ];

  it("opens the Workflows view on the recipe the banner names", async () => {
    listSavedRecipes.mockResolvedValue(MATCHING);
    const wrapper = render({ recipe: { ...ON_A_CARD, loraNames: [] } });
    await flushPromises();

    const link = wrapper.find(".recipe-match-name");
    expect(link.element.tagName).toBe("BUTTON");
    await link.trigger("click");
    // The card by its workflow, as *Open* does, and the rail on the Recipes
    // tab: "Saved" with nowhere to go was the dead end this closes.
    expect(nav.push).toHaveBeenCalledWith({
      name: "workflows",
      query: { workflow: "c".repeat(64), tab: "recipes" },
    });
  });

  it("leaves the name inert when there is no workflow to open", async () => {
    // No workflow id and no topology: nowhere to go, so neither *Open* nor
    // the banner's name is a link.
    listSavedRecipes.mockResolvedValue(MATCHING);
    const wrapper = render({
      recipe: { ...RECIPE, workflowId: null, topologyHash: null, loraNames: [] },
    });
    await flushPromises();

    expect(wrapper.find(".recipe-match-name--linked").exists()).toBe(false);
    const open = wrapper
      .findAll(".recipe-sec-act")
      .find((b) => b.text().includes("Open"));
    expect(open).toBeUndefined();
    // With no workflow there is no list to match against, so no banner at all.
    expect(wrapper.find(".recipe-match").exists()).toBe(false);
    expect(listSavedRecipes).not.toHaveBeenCalled();
  });

  it("replaces a row the dialog replaced, rather than listing it twice", async () => {
    listSavedRecipes.mockResolvedValue([
      { id: 4, name: "Rainy tram platform", prompt: "an older look", loras: [] },
    ]);
    const wrapper = render({ recipe: { ...ON_A_CARD, loraNames: [] } });
    await flushPromises();
    // The old row keeps a different look, so nothing matches yet.
    expect(wrapper.find(".recipe-match").exists()).toBe(false);

    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("Save as recipe"))
      .trigger("click");
    await flushPromises();
    wrapper.findComponent({ name: "SaveRecipeDialog" }).vm.$emit("saved", {
      id: 4,
      name: "Rainy tram platform",
      prompt: "a castle on a hill",
      loras: [],
    });
    await flushPromises();

    // Folded in BY ID. Appended, the stale row would still be in the list and
    // the banner would go on naming a look the row no longer keeps.
    expect(wrapper.find(".recipe-match").text()).toContain("Rainy tram platform");
    expect(wrapper.vm.savedRecipes).toHaveLength(1);
    expect(wrapper.vm.savedRecipes[0].prompt).toBe("a castle on a hill");
  });

  it("saves a LoRA the shelf cannot name, so the recipe matches the picture", async () => {
    // The key is what F6 is for. Dropping the undigested row made the saved
    // recipe never match the picture it came from: no banner, no Saved, and
    // the same look kept again and again.
    listAdapters.mockResolvedValue([]);
    const wrapper = render({
      recipe: { ...ON_A_CARD, loraNames: ["style.safetensors"] },
    });
    await flushPromises();
    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("Save as recipe"))
      .trigger("click");
    await flushPromises();

    const loras = wrapper
      .findComponent({ name: "SaveRecipeDialog" })
      .props("loras");
    expect(loras).toEqual([
      { filename: "style.safetensors", sha256: "", strength: 0.8 },
    ]);
  });

  // ── The workflow's name (the Recipe tab named only "API Workflow") ────────

  describe("the workflow's name", () => {
    const CARD = "auto:" + "a".repeat(64);
    const OTHER = "auto:" + "b".repeat(64);

    it("names the workflow from its card, the file's summary under it", async () => {
      listWorkflowCards.mockResolvedValue({
        cards: [{ id: CARD, name: "Forest Edit" }],
      });
      const wrapper = render({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();

      // Hidden and one-off cards too: a picture's workflow can be either.
      expect(listWorkflowCards).toHaveBeenCalledWith({
        includeHidden: true,
        includeOneOffs: true,
      });
      expect(wrapper.find(".recipe-workflow").text()).toBe("Forest Edit");
      expect(wrapper.find(".recipe-workflow-sub").text()).toBe(RECIPE.summary);
    });

    it("reads the cards once as the filmstrip steps between workflows", async () => {
      listWorkflowCards.mockResolvedValue({
        cards: [
          { id: CARD, name: "Forest Edit" },
          { id: OTHER, name: "Portrait" },
        ],
      });
      const wrapper = render({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();
      await wrapper.setProps({ recipe: { ...RECIPE, workflowId: OTHER } });
      await flushPromises();
      await wrapper.setProps({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();

      expect(listWorkflowCards).toHaveBeenCalledTimes(1);
      expect(wrapper.find(".recipe-workflow").text()).toBe("Forest Edit");
    });

    it("keeps the summary alone for a workflow the cards do not have", async () => {
      listWorkflowCards.mockResolvedValue({ cards: [{ id: OTHER, name: "X" }] });
      const wrapper = render({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();
      expect(wrapper.find(".recipe-workflow").text()).toBe(RECIPE.summary);
      expect(wrapper.find(".recipe-workflow-sub").exists()).toBe(false);
    });

    it("does not read the owner-only cards for a read-only reader", async () => {
      isReadOnly.value = true;
      const wrapper = render({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();
      expect(listWorkflowCards).not.toHaveBeenCalled();
      expect(wrapper.find(".recipe-workflow").text()).toBe(RECIPE.summary);
    });

    it("keeps the summary when the cards cannot be read, and asks again", async () => {
      listWorkflowCards.mockRejectedValueOnce(new Error("down"));
      listWorkflowCards.mockResolvedValue({
        cards: [{ id: CARD, name: "Forest Edit" }],
      });
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      const wrapper = render({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();
      expect(wrapper.find(".recipe-workflow").text()).toBe(RECIPE.summary);
      warn.mockRestore();

      // The filmstrip steps away and back: the failure was not remembered.
      await wrapper.setProps({ recipe: null });
      await wrapper.setProps({ recipe: { ...RECIPE, workflowId: CARD } });
      await flushPromises();
      expect(listWorkflowCards).toHaveBeenCalledTimes(2);
      expect(wrapper.find(".recipe-workflow").text()).toBe("Forest Edit");
    });
  });
});
