// The one place a pre-flight code becomes a sentence (`runReasons.js`). Its
// other branches are covered through the popups that draw them; this file
// holds the ones whose wording carries a contract of its own.

import { describe, it, expect } from "vitest";

import {
  BLOCKS_BATCH,
  FIX_INSTALL_PACK,
  FIX_UPDATE_PIXLSTASH_PACK,
  LORAS_BYPASSED,
  LORAS_SKIPPED,
  PICTURE_INPUT_UNFILLED,
  PIXLSTASH_PACK_INSTALL,
  bypassNotice,
  readReason,
  reasonsBlock,
  repairNotices,
  unplacedNotice,
} from "./runReasons";

describe("picture_input_unfilled (#1457)", () => {
  const reason = {
    code: PICTURE_INPUT_UNFILLED,
    inputs: [
      { slot_label: "9f".repeat(32), input_name: "image", title: "Reference" },
    ],
  };

  it("names the input by its title, never by the slot label hash", () => {
    const read = readReason(reason);
    expect(read.text).toContain("Reference");
    expect(read.text).not.toContain("9f9f");
    expect(read.blocking).toBe(true);
  });

  it("still reads when an older server sent no title", () => {
    const read = readReason({
      code: PICTURE_INPUT_UNFILLED,
      inputs: [{ slot_label: "9f".repeat(32), input_name: "image" }],
    });
    expect(read.text).toContain("one of its picture inputs");
    expect(read.text).not.toContain("9f9f");
  });

  it("blocks, as every refusal does", () => {
    expect(reasonsBlock([reason])).toBe(true);
  });

  it("is not read as the retired fixed_input_deleted", () => {
    // A client pinned to the old code falls back to the generic sentence; the
    // old one's "Set it again on the workflow's own tab" pointed nowhere.
    expect(readReason({ code: "fixed_input_deleted" }).text).toBe(
      "This workflow cannot be run just now.",
    );
  });
});

describe("pixlstash_nodes (#1521)", () => {
  it("names each refused node and why", () => {
    const read = readReason({
      code: "pixlstash_nodes",
      nodes: [
        { node_id: "10", title: "Holiday", why: "not_in_library", kind: "project", id: 9 },
        { node_id: "12", title: "Subject", why: "picks_its_own_picture" },
      ],
    });
    expect(read.text).toContain("Holiday names a project this library does not have");
    expect(read.text).toContain("Subject would pick its own pictures");
    expect(read.blocking).toBe(true);
  });

  it("keeps the old sentence for a server that names no nodes", () => {
    expect(readReason({ code: "pixlstash_nodes" }).text).toBe(
      "This graph calls back into PixlStash, so PixlStash will not run it.",
    );
  });
});

describe("pack_outdated offers the update", () => {
  const files = [{ file: "sd_xl_base_1.0.safetensors", folder: "checkpoints" }];

  it("offers to update the nodes where PixlStash can, and blocks the batch", () => {
    const read = readReason({ code: "pack_outdated", models: files, can_update: true });
    expect(read.text).toBe(
      "ComfyUI's PixlStash nodes are too old to load this model from your shelf.",
    );
    expect(read.fix).toBe(FIX_UPDATE_PIXLSTASH_PACK);
    expect(read.files).toEqual(files);
    expect(read.blocking).toBe(true);
    expect(BLOCKS_BATCH).toContain("pack_outdated");
  });

  it("says what to do where PixlStash cannot", () => {
    const read = readReason({ code: "pack_outdated", models: files });
    expect(read.text).toBe(
      "ComfyUI's PixlStash nodes are too old to load this model from your " +
        "shelf. Update ComfyUI-PixlStash, then restart ComfyUI.",
    );
    expect(read.fix).toBe(null);
  });
});

describe("models_downloading refuses until the download lands", () => {
  it("says it is on its way, marks each file, and blocks the batch", () => {
    const files = [{ file: "flux1-dev.safetensors", folder: "checkpoints", percent: 40 }];
    const read = readReason({ code: "models_downloading", models: files });
    expect(read.text).toBe(
      "A model it needs is still downloading. Run it once it has finished: " +
        "the Tasks list in the title bar shows how far.",
    );
    expect(read.files).toEqual([{ ...files[0], downloading: true }]);
    expect(read.blocking).toBe(true);
    expect(BLOCKS_BATCH).toContain("models_downloading");
  });

  it("counts a file folded into missing_models as downloading, not missing", () => {
    const read = readReason({
      code: "missing_models",
      models: [
        { file: "a.safetensors" },
        { file: "b.safetensors", downloading: true },
      ],
    });
    expect(read.text).toBe("1 model is missing. 1 model is still downloading.");
    expect(
      readReason({ code: "missing_models", models: [{ file: "a.safetensors" }] })
        .text,
    ).toBe("1 model is missing.");
  });

  it("says a missing model is in neither PixlStash nor ComfyUI unless shelved", () => {
    const read = readReason({
      code: "missing_models",
      models: [
        { file: "gone.safetensors" },
        { file: "shelved.safetensors", on_shelf: true },
        { file: "coming.safetensors", downloading: true },
      ],
    });
    expect(read.files.map((file) => file.reason)).toEqual([
      "not in PixlStash or in ComfyUI",
      "on your model shelf, but this ComfyUI cannot load it from there",
      undefined,
    ]);
  });
});

describe("missing_nodes names our own pack", () => {
  it("says a PixlStash node comes from the pack, and how to install it", () => {
    const read = readReason({
      code: "missing_nodes",
      nodes: [{ name: "PixlStashCheckpointLoader" }],
    });
    expect(read.text).toBe(
      "PixlStashCheckpointLoader comes from the ComfyUI-PixlStash node pack, " +
        "which this ComfyUI does not have. " +
        PIXLSTASH_PACK_INSTALL,
    );
    expect(read.text).toContain("github.com/Pikselkroken/ComfyUI-PixlStash");
  });

  it("says both sentences for a mixed list", () => {
    const read = readReason({
      code: "missing_nodes",
      nodes: [{ name: "rgthreeSeed" }, { name: "PixlStashAdapterLoader" }],
    });
    expect(read.text).toBe(
      "This ComfyUI does not have the node rgthreeSeed. " +
        "PixlStashAdapterLoader comes from the ComfyUI-PixlStash node pack, " +
        "which this ComfyUI does not have. " +
        PIXLSTASH_PACK_INSTALL,
    );
  });

  it("leaves a third-party node's sentence as it was", () => {
    const read = readReason({
      code: "missing_nodes",
      nodes: [{ name: "rgthreeSeed" }, { name: "KSamplerAdvanced" }],
    });
    expect(read.text).toBe(
      "This ComfyUI does not have the nodes rgthreeSeed, KSamplerAdvanced.",
    );
    expect(read.text).not.toContain("PixlStash");
  });
});

describe("missing_nodes offers a pack PixlStash knows (#2054)", () => {
  const packs = [
    {
      id: "comfyui-inpaint-cropandstitch",
      name: "ComfyUI-Inpaint-CropAndStitch",
      version: "3.0.11",
      nodes: ["InpaintCropImproved", "InpaintStitchImproved"],
    },
  ];

  it("names the pack and offers to install it", () => {
    const read = readReason({
      code: "missing_nodes",
      nodes: ["InpaintCropImproved", "InpaintStitchImproved"],
      packs,
    });
    expect(read.text).toBe(
      "This ComfyUI does not have the nodes InpaintCropImproved, " +
        "InpaintStitchImproved, from ComfyUI-Inpaint-CropAndStitch.",
    );
    expect(read.fix).toBe(FIX_INSTALL_PACK);
    expect(read.blocking).toBe(true);
  });

  it("offers nothing without a pack", () => {
    const read = readReason({
      code: "missing_nodes",
      nodes: ["InpaintCropImproved"],
    });
    expect(read.text).toBe(
      "This ComfyUI does not have the node InpaintCropImproved.",
    );
    expect(read.fix).toBe(null);
  });
});

describe("loras_unplaced names its workflow by id (#1623)", () => {
  it("carries the group's workflow_id for Edit LoRAs…", () => {
    const [notice] = unplacedNotice({
      workflow_id: "auto:" + "c".repeat(64),
      unplaced_loras: [{ filename: "a.safetensors" }],
    });
    expect(notice.workflowId).toBe("auto:" + "c".repeat(64));
    expect(notice).not.toHaveProperty("workflowKey");
  });
});

describe("loras_fetched", () => {
  it("names the files the digest loader fetches, and is not a refusal", () => {
    const read = readReason({
      code: "loras_fetched",
      loaders: [{ file: "loras/example-subject.safetensors" }],
    });
    expect(read.text).toBe(
      "example-subject.safetensors is not in this ComfyUI, so it loads through the ComfyUI-PixlStash LoRA loader, which fetches it by hash.",
    );
    expect(read.blocking).toBe(false);
  });

  it("still reads as a sentence when no file is named", () => {
    const read = readReason({ code: "loras_fetched", loaders: [{}] });
    expect(read.text).toMatch(/^A LoRA this ComfyUI does not have loads through/);
  });
});

describe("ui_format", () => {
  it("includes the detail when provided", () => {
    const read = readReason({
      code: "ui_format",
      detail:
        "TextGenerate (node 30:16) has 0.7 where its 'use_default_template' input takes a BOOLEAN, so its widget values do not line up with the node this ComfyUI has.",
    });
    expect(read.text).toContain(
      "PixlStash could not turn this ComfyUI workflow into one it can run:",
    );
    expect(read.text).toContain("TextGenerate (node 30:16)");
    expect(read.text).toContain(
      "Open it in ComfyUI from here and PixlStash converts it there.",
    );
    expect(read.blocking).toBe(true);
  });

  it("still reads when no detail is provided", () => {
    const read = readReason({ code: "ui_format" });
    expect(read.text).toBe(
      "PixlStash could not turn this ComfyUI workflow into one it can run. Open it in ComfyUI from here and PixlStash converts it there.",
    );
    expect(read.blocking).toBe(true);
  });
});

describe("unwired_inputs", () => {
  it("names each input once, by the node's title or else its class", () => {
    const read = readReason({
      code: "unwired_inputs",
      inputs: [
        { node_id: "91", class_type: "CLIPTextEncode", title: "", field: "clip" },
        { node_id: "65", class_type: "CLIPTextEncode", title: "", field: "clip" },
        { node_id: "3", class_type: "KSampler", title: "Main pass", field: "model" },
      ],
    });
    expect(read.text).toContain(
      "Nothing is connected to clip on CLIPTextEncode, model on Main pass,",
    );
    expect(read.blocking).toBe(true);
  });
});

describe("a model the run could not use (#1620)", () => {
  const flag = (extra) => ({
    code: "model_not_applied",
    address: "core:1/ckpt_name",
    was: "sdxl/Workflow_v4.safetensors",
    now: "sdxl/Recipe_v3.safetensors",
    reason: "not_on_comfyui",
    ...extra,
  });
  const notices = (...flags) =>
    repairNotices({ flags }).map((notice) => readReason(notice));

  it("names the model asked for and the one that runs, and is not a refusal", () => {
    const [read, ...rest] = notices(flag());
    expect(rest).toEqual([]);
    expect(read.text).toBe(
      "ComfyUI does not have Recipe_v3.safetensors, so the run uses Workflow_v4.safetensors instead. The result will look different.",
    );
    expect(read.blocking).toBe(false);
  });

  it.each([
    [
      "several_on_comfyui",
      {},
      "ComfyUI has Recipe_v3.safetensors in more than one folder, so the run uses Workflow_v4.safetensors instead.",
    ],
    [
      "no_loader",
      { was: null },
      "This workflow has no loader for Recipe_v3.safetensors, so the run goes ahead without it.",
    ],
    [
      "not_on_shelf",
      { was: null, now: "a".repeat(64) },
      "A model chosen for this run is no longer on your model shelf, so the run uses the workflow's own instead.",
    ],
  ])("says why: %s", (reason, extra, sentence) => {
    const [read] = notices(flag({ reason, ...extra }));
    expect(read.text).toBe(`${sentence} The result will look different.`);
  });

  it("says one file in two loaders once, and two files in one notice", () => {
    const other = flag({ now: "Refiner_v1.safetensors", was: "Old_refiner.safetensors" });
    const reads = notices(flag(), flag({ address: "core:2/ckpt_name" }), other);
    expect(reads.map((read) => read.text)).toEqual([
      "ComfyUI does not have Recipe_v3.safetensors, so the run uses Workflow_v4.safetensors instead. ComfyUI does not have Refiner_v1.safetensors, so the run uses Old_refiner.safetensors instead. The result will look different.",
    ]);
  });

  it("warns about a model of another family, which does run", () => {
    const [read] = notices(
      flag({
        code: "family_mismatch",
        reason: undefined,
        was_base_model: "SDXL 1.0",
        now_base_model: "Flux.1 D",
      }),
    );
    expect(read.text).toBe(
      "Recipe_v3.safetensors is made for Flux.1 D, but it replaces Workflow_v4.safetensors, made for SDXL 1.0. The run may fail or look wrong.",
    );
    expect(read.blocking).toBe(false);
  });

  it("leaves the flags the popup's own fields answer alone", () => {
    expect(
      repairNotices({ flags: [{ code: "prompt_not_applied", side: "negative" }] }),
    ).toEqual([]);
  });
});

describe("bypassNotice", () => {
  it("does not call a loader the default recipe leaves out a missing file", () => {
    const notices = bypassNotice({
      bypassed_loras: [
        { file: "gone.safetensors", requested: false },
        { file: "off.safetensors", requested: false, recipe: true },
        { file: "removed.safetensors", requested: true },
      ],
    });
    expect(notices).toEqual([
      { code: LORAS_BYPASSED, models: [{ file: "gone.safetensors", requested: false }] },
      { code: LORAS_SKIPPED, models: [{ file: "removed.safetensors", requested: true }] },
    ]);
  });
});
